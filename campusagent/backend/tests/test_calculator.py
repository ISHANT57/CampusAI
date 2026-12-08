"""M14 security tests.

The calculator's safety claim is that its grammar is CLOSED — dangerous
constructs are not blocked, they cannot be expressed. These tests are the
evidence for that claim, and they are the reason M14 was not simplified for
the MVP: security is not an MVP trade-off.
"""

import pytest

from app.tools.calculator import CalculatorArgs, UnsafeExpression, calculator, evaluate

# --- it actually computes ---------------------------------------------------

@pytest.mark.parametrize(
    "expr,expected",
    [
        ("6.5 - 6.2", pytest.approx(0.3)),
        ("7.4 >= 6.5", True),
        ("6.2 >= 6.5", False),          # the real Sitare scholarship case
        ("85 - 84", 1),
        ("(2 + 3) * 4", 20),
        ("100 / 8", 12.5),
        ("17 % 5", 2),
        ("2 ** 10", 1024),
        ("round(7.456, 2)", pytest.approx(7.46)),
        ("max(6.2, 6.5)", 6.5),
        ("abs(84 - 85)", 1),
        ("sqrt(16)", 4.0),
        ("6.2 >= 6.5 or 6.2 >= 6.0", True),
    ],
)
def test_evaluates_correctly(expr, expected):
    assert evaluate(expr) == expected


# --- the escapes that matter ------------------------------------------------

@pytest.mark.parametrize(
    "expr,why",
    [
        ("__import__('os').system('ls')", "import"),
        ("().__class__", "the classic sandbox escape's first hop"),
        ("().__class__.__bases__[0].__subclasses__()", "the full escape chain"),
        ("(1).__class__.__mro__", "attribute walk from a literal"),
        ("open('/etc/passwd')", "filesystem"),
        ("exec('x=1')", "nested exec"),
        ("eval('1+1')", "nested eval"),
        ("[x for x in range(10)]", "comprehension"),
        ("lambda: 1", "lambda"),
        ("x + 1", "bare name / variable"),
        ("globals()", "namespace access"),
        ("'abc' * 3", "string literal"),
        ("[1,2,3]", "list literal"),
        ("{'a': 1}", "dict literal"),
        ("print(1)", "non-allow-listed function"),
        ("round(1.5, ndigits=2)", "keyword arguments"),
    ],
)
def test_rejects_everything_outside_the_grammar(expr, why):
    with pytest.raises((UnsafeExpression, ValueError)):
        evaluate(expr)


def test_rejects_resource_exhaustion_via_exponent():
    # 2 ** 10_000_000 is a one-line memory exhaustion. The AST cannot infer
    # intent, so the exponent is bounded structurally.
    with pytest.raises(UnsafeExpression):
        evaluate("2 ** 10000000")


@pytest.mark.parametrize(
    "expr",
    [
        # Each `**` has a literal exponent <= 100, so a literal-only check
        # passes them, but exponents multiply when powers nest.
        "(9 ** 99) ** 99",                  # ~9.4k digits: also breaks int->str
        "((9 ** 99) ** 99) ** 99",          # ~925k digits
        "((((9 ** 99) ** 99) ** 99) ** 99)",  # ~9e7 digits: freezes the process
        "(2 * 9 ** 99) ** 99",              # nesting hidden behind a product
        "9 ** 99 * 9 ** 99 * 9 ** 99 * 9 ** 99 * 9 ** 99 * 9 ** 99 * 9 ** 99 * 9 ** 99 * 9 ** 99 * 9 ** 99 * 9 ** 99",
    ],
)
def test_rejects_results_too_large_to_be_arithmetic(expr):
    """M-01 / P0-1: bound the size of the result, not just the literal exponent."""
    with pytest.raises(UnsafeExpression):
        evaluate(expr)


def test_oversized_result_is_rejected_before_it_is_computed():
    """The bound must be checked BEFORE the big-int operation runs. Big-int
    arithmetic holds the GIL, so the executor's 5 s timeout cannot interrupt it.
    The only defence is never starting it."""
    import time

    start = time.perf_counter()
    with pytest.raises(UnsafeExpression):
        evaluate("((((9 ** 99) ** 99) ** 99) ** 99)")
    assert time.perf_counter() - start < 0.5


def test_large_but_reasonable_results_still_work():
    assert evaluate("2 ** 100") == 1267650600228229401496703205376
    assert evaluate("(10 ** 50) * (10 ** 50)") == 10 ** 100
    assert evaluate("-(2 ** 64) + 1") == -(2 ** 64) + 1


@pytest.mark.parametrize(
    "expr",
    [
        "(-8) ** 0.5",      # Python returns a complex number here
        "1e308 * 10",       # float overflow to inf: no exception is raised
        "1e308 + 1e308",
        "1e308 * 10 - 1e308 * 10",  # inf - inf = nan
    ],
)
def test_results_that_cannot_be_stored_are_rejected(expr):
    """complex, inf and nan cannot be written to the steps.output JSONB column
    (Postgres rejects 'Infinity'/'NaN', and json cannot encode complex), so the
    tool must fail cleanly here, not crash the run when the step is persisted."""
    with pytest.raises(ValueError):
        evaluate(expr)
    r = calculator(CalculatorArgs(expression=expr))
    assert r.ok is False


@pytest.mark.parametrize(
    "expr,expected",
    [
        ("1 < 2 < 3", True),
        ("3 > 2 > 2", False),
        ("0 or 5", 5),            # Python BoolOp semantics: returns the operand
        ("0 and 5", 0),
        ("not 0", True),
        ("-5 // 2", -3),
        ("-5 % 3", 1),
        ("sum(1, 2, 3)" , None),  # TypeError in Python (sum takes an iterable)
        ("min(3, 1, 2)", 1),
        ("floor(2.7) + ceil(2.1)", 5),
        ("2 ** -1", 0.5),
        ("+3", 3),
    ],
)
def test_interpreter_matches_python_semantics(expr, expected):
    """The evaluator no longer calls eval(); these pin it to Python's semantics
    so the rewrite changes safety, not meaning."""
    if expected is None:
        with pytest.raises(TypeError):
            evaluate(expr)
    else:
        assert evaluate(expr) == expected


def test_rejects_non_literal_exponent():
    with pytest.raises(UnsafeExpression):
        evaluate("2 ** (5 * 100)")


def test_rejects_overlong_expression():
    with pytest.raises(UnsafeExpression):
        evaluate("1 + " * 100 + "1")


# --- the tool wrapper never raises ------------------------------------------

def test_tool_returns_failure_not_exception_on_attack():
    r = calculator(CalculatorArgs(expression="().__class__.__bases__"))
    assert r.ok is False and "rejected" in r.error.lower()


def test_tool_handles_division_by_zero():
    r = calculator(CalculatorArgs(expression="1 / 0"))
    assert r.ok is False and "zero" in r.error.lower()


def test_tool_success_shape():
    r = calculator(CalculatorArgs(expression="7.4 - 6.5"))
    assert r.ok is True
    assert r.data == pytest.approx(0.9)
    assert r.meta["expression"] == "7.4 - 6.5"


def test_args_model_caps_length_before_evaluation():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        CalculatorArgs(expression="1" * 500)
