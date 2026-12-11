"""M-17 / P1-15: the per-tool call ceiling and the cost ceiling are enforced,
and a run's cost is recorded -- as NULL when the model's price is unknown."""

from decimal import Decimal

from campusai_llm.base import Completion, ToolCall, Usage
from pydantic import BaseModel

from app.core.budget import BudgetState, Price, RunBudget
from app.core.database import SessionLocal
from app.models.run import RunStatus
from app.repositories.run_repository import UNSCOPED, RunRepository
from app.tools.base import ToolResult
from app.tools.registry import ToolRegistry


class EchoArgs(BaseModel):
    text: str


def _registry(calls: list[str]) -> ToolRegistry:
    r = ToolRegistry()

    @r.register(description="Echo the given text back.", idempotent=False)
    def echo(args: EchoArgs) -> ToolResult:
        calls.append(args.text)
        return ToolResult.success(args.text, count=1)

    return r


class Scripted:
    name, model = "fake", "fake-1"

    def __init__(self, script):
        self.script = list(script)

    def complete(self, messages, tools=None, temperature=0.0):
        return self.script.pop(0)


def _call(text: str) -> Completion:
    return Completion(tool_calls=[ToolCall(name="echo", arguments={"text": text})],
                      usage=Usage(prompt_tokens=1000, completion_tokens=100))


def _answer(text: str) -> Completion:
    return Completion(text=text, usage=Usage(prompt_tokens=1000, completion_tokens=100))


def _run(goal: str):
    db = SessionLocal()
    run = RunRepository(db, identity=UNSCOPED).create(goal, identity="test")
    db.commit()
    return db, run


# --- per-tool ceiling ------------------------------------------------------------

def test_a_tool_past_its_call_limit_is_refused_not_executed():
    from app.agent.loop import execute_run

    calls: list[str] = []
    provider = Scripted([_call("a"), _call("b"), _call("c"),
                         _answer("Done after three echo attempts, two of which ran.")])
    db, run = _run("per-tool ceiling")
    result = execute_run(db, run, provider, _registry(calls),
                         RunBudget(max_steps=10, max_wall_clock_seconds=30, max_calls_per_tool=2),
                         label="Fake")
    observations = [s for s in result.trace if s["kind"] == "observation"]
    db.close()

    assert calls == ["a", "b"]                       # the third never ran
    assert observations[2]["error"] and "limit" in observations[2]["error"]
    assert result.status == RunStatus.COMPLETED      # refused, not crashed


def test_no_ceiling_when_unset():
    b = RunBudget()
    for _ in range(50):
        assert b.tool_call_allowed("web_search")
        b.record_tool_call("web_search")


# --- cost ---------------------------------------------------------------------------

def test_cost_is_unknown_without_a_price():
    b = RunBudget(max_cost_usd=Decimal("0.0001"))
    b.add_tokens(10_000_000, 10_000_000)
    assert b.cost_usd is None
    # An unknown price never trips the money ceiling (the token one still can).
    assert b.check() is BudgetState.OK


def test_cost_is_computed_and_enforced_with_a_price():
    b = RunBudget(max_cost_usd=Decimal("0.01"),
                  price=Price(Decimal("1.00"), Decimal("4.00")))
    b.add_tokens(2_000, 500)          # 0.002 + 0.002
    assert b.cost_usd == Decimal("0.004")
    assert b.check() is BudgetState.OK
    b.add_tokens(4_000, 1_000)        # total 0.012
    assert b.check() is BudgetState.COST_EXHAUSTED
    assert "cost limit" in b.describe(BudgetState.COST_EXHAUSTED)


def _finished_cost(price: Price | None) -> Decimal | None:
    from app.agent.loop import execute_run

    db, run = _run("cost recording")
    execute_run(db, run, Scripted([_answer("An answer long enough to count as one. " * 3)]),
                ToolRegistry(), RunBudget(max_steps=3, max_wall_clock_seconds=30, price=price),
                label="Fake")
    run_id = run.id
    db.close()
    db = SessionLocal()
    cost = RunRepository(db, identity=UNSCOPED).get(run_id).cost_usd
    db.close()
    return cost


def test_finished_run_records_its_cost():
    # 1,000 in + 100 out at $1 / $4 per Mtok = 0.001 + 0.0004
    assert _finished_cost(Price(Decimal("1"), Decimal("4"))) == Decimal("0.001400")


def test_finished_run_records_null_not_zero_when_price_is_unknown():
    assert _finished_cost(None) is None


# --- where prices come from ------------------------------------------------------------

def test_catalogue_models_without_pricing_are_unknown_not_free():
    from app.llm.manager import catalogue, price_for

    for provider, entry in catalogue().items():
        for model in entry.get("models", []):
            if "pricing" not in model:
                assert price_for(provider, model["id"]) is None


def test_catalogue_pricing_is_read_when_present(monkeypatch):
    import app.llm.manager as m

    fake = {"p": {"models": [{"id": "x", "pricing": {"input_per_mtok": 0.5,
                                                     "output_per_mtok": 1.5}}]}}
    import campusai_llm.catalogue as lib

    monkeypatch.setattr(lib, "catalogue", lambda: fake)
    assert m.price_for("p", "x") == Price(Decimal("0.5"), Decimal("1.5"))
    assert m.price_for("p", "y") is None
    assert m.price_for("unknown-provider", "x") is None


def test_hosted_price_settings_override_the_catalogue(monkeypatch):
    from app.core.config import get_settings
    from app.llm.manager import _hosted_price

    s = get_settings()
    monkeypatch.setattr(s, "hosted_price_input_per_mtok", Decimal("0.1"))
    monkeypatch.setattr(s, "hosted_price_output_per_mtok", Decimal("0.4"))
    assert _hosted_price(s, "any") == Price(Decimal("0.1"), Decimal("0.4"))
    monkeypatch.setattr(s, "hosted_price_output_per_mtok", None)
    assert _hosted_price(s, "unlisted-model") is None   # half a price is no price
