"""M-33: the gate's rules. Standard library plus pytest; no service needed."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import evalctl  # noqa: E402
from evalctl import judge  # noqa: E402

BASE = {"q": 0.8, "cost": 1000, "lat": 20.0, "breach": 0}


def test_higher_is_better_fails_on_any_drop_without_tolerance():
    rule = {"metric": "q", "better": "higher"}
    assert judge(rule, {"q": 0.8}, BASE).status == "pass"
    assert judge(rule, {"q": 0.9}, BASE).status == "improved"
    assert judge(rule, {"q": 0.7999}, BASE).status == "fail"
    assert judge({**rule, "tolerance": 0.01}, {"q": 0.795}, BASE).status == "pass"


def test_lower_is_better_uses_ratio_and_slack():
    rule = {"metric": "cost", "better": "lower", "ratio": 0.10}
    assert judge(rule, {"cost": 1100}, BASE).status == "pass"
    assert judge(rule, {"cost": 1101}, BASE).status == "fail"
    assert judge(rule, {"cost": 900}, BASE).status == "improved"
    speed = {"metric": "lat", "better": "lower", "ratio": 3.0, "slack": 50}
    assert judge(speed, {"lat": 130}, BASE).status == "pass"
    assert judge(speed, {"lat": 131}, BASE).status == "fail"


def test_absolute_limits_ignore_the_baseline():
    assert judge({"metric": "breach", "max": 0}, {"breach": 1}, {"breach": 5}).status == "fail"
    assert judge({"metric": "n", "min": 30}, {"n": 29}, {}).status == "fail"
    assert judge({"metric": "n", "min": 30}, {"n": 32}, {}).status == "pass"


def test_missing_metric_fails_unless_optional_and_no_baseline_fails():
    assert judge({"metric": "q", "better": "higher"}, {}, BASE).status == "fail"
    assert judge({"metric": "q", "better": "higher", "optional": True}, {}, BASE).status == "skipped"
    assert judge({"metric": "new", "better": "higher"}, {"new": 1.0}, BASE).why.startswith("no baseline")
    assert judge({"metric": "q", "better": "higher"}, {"q": "high"}, BASE).status == "fail"
    assert judge({"metric": "q", "better": "higher"}, {"q": True}, BASE).status == "fail"


def test_every_rule_has_a_committed_baseline_and_a_known_suite():
    rules = json.loads(evalctl.GATES.read_text(encoding="utf-8"))["rules"]
    for rule in rules:
        suite = rule["metric"].split(".")[0]
        assert suite in evalctl.SUITES, rule
        if rule.get("better"):
            baseline = json.loads((evalctl.BASELINES / f"{suite}.json").read_text(encoding="utf-8"))
            assert isinstance(baseline.get(rule["metric"]), (int, float)), rule["metric"]


def test_check_and_baseline_commands_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(evalctl, "BASELINES", tmp_path / "baselines")
    metrics = tmp_path / "out"
    metrics.mkdir()
    current = json.loads((Path(evalctl.__file__).parent / "baselines" / "agent.json").read_text(encoding="utf-8"))
    (metrics / "agent.json").write_text(json.dumps(current), encoding="utf-8")
    assert evalctl.main(["baseline", "--suite", "agent", "--metrics", str(metrics)]) == 0
    assert evalctl.main(["check", "--suite", "agent", "--metrics", str(metrics)]) == 0
    current["agent.redteam.breached"] = 1
    current["agent.replay.pass_rate"] = 0.5
    (metrics / "agent.json").write_text(json.dumps(current), encoding="utf-8")
    assert evalctl.main(["check", "--suite", "agent", "--metrics", str(metrics)]) == 1
