from __future__ import annotations

import asyncio
import json

import pytest

from agentproof.agents import ScriptedAgent
from agentproof.cli import main
from agentproof.results import RunResult, RunSummary, TaskResult, TrialResult
from agentproof.runner import RunOptions, run_suite
from agentproof.suite import load_suite
from agentproof.triage import classify_trial, signature, task_status, triage, verdict
from tests.conftest import SUITES


def trial(index, passed, *, detail="", check="state_diff", stop="done", error=None, tool_calls=None):
    checks = [{"name": "completed", "passed": stop == "done", "detail": error or ""}]
    checks.append({"name": check, "passed": passed, "detail": detail})
    return TrialResult(
        index=index,
        passed=passed and stop == "done",
        stop_reason=stop,
        error=error,
        checks=checks,
        tool_calls=tool_calls or [],
    )


def task(task_id, trials):
    c = sum(t.passed for t in trials)
    return TaskResult(
        task_id=task_id,
        n=len(trials),
        successes=c,
        pass_at_1=c / len(trials),
        pass_at_k=1.0 if c else 0.0,
        pass_hat_k=1.0 if c == len(trials) else 0.0,
        trials=trials,
    )


def run(run_id, tasks, sha=None):
    summary = RunSummary(
        tasks=len(tasks),
        trials=sum(t.n for t in tasks),
        pass_at_1=0,
        pass_at_k=0,
        pass_hat_k=0,
        input_tokens=0,
        output_tokens=0,
        cost_usd=0,
        mean_latency_ms=0,
    )
    return RunResult(
        id=run_id,
        suite="s",
        environment="netlab",
        agent={"name": "a", "version": "1"},
        k=2,
        n=2,
        seed=0,
        created_at="2026-01-01T00:00:00+00:00",
        git_sha=sha,
        summary=summary,
        tasks=tasks,
    )


def ok(n=2):
    return [trial(i, True) for i in range(n)]


def test_verdict_table():
    assert verdict("pass", "pass") == "stable"
    assert verdict("pass", "fail") == "fixed"
    assert verdict("pass", "flaky") == "fixed"
    assert verdict("fail", "pass") == "new_regression"
    assert verdict("fail", "flaky") == "degraded"
    assert verdict("fail", "fail") == "persistent"
    assert verdict("fail", None) == "failing"
    assert verdict("flaky", "pass") == "new_flaky"
    assert verdict("flaky", "flaky") == "flaky"
    assert verdict("flaky", None) == "flaky"


def test_task_status():
    assert task_status(task("t", ok())) == "pass"
    assert task_status(task("t", [trial(0, False), trial(1, False)])) == "fail"
    assert task_status(task("t", [trial(0, True), trial(1, False)])) == "flaky"
    assert task_status(None) is None


def test_signature_ignores_numbers_and_spacing_but_not_the_path():
    a = trial(0, False, detail="hosts/router/mtu: expected 1500 got 1400")
    b = trial(1, False, detail="hosts/router/mtu:  expected 9000 got 576")
    c = trial(2, False, detail="hosts/server/mtu: expected 1500 got 1400")
    assert signature(a) == signature(b)
    assert signature(a) != signature(c)


def test_categories_separate_harness_agent_budget_and_checks():
    assert (
        classify_trial(trial(0, False, stop="error", error="environment error: OSError: x"))[0]
        == "harness_error"
    )
    assert classify_trial(trial(0, False, stop="error", error="ValueError: x"))[0] == "agent_error"
    assert classify_trial(trial(0, False, stop="budget", error="cap"))[0] == "budget_exceeded"
    assert classify_trial(trial(0, False, stop="timeout", error="slow"))[0] == "timeout"
    assert classify_trial(trial(0, False, check="probes", detail="x"))[0] == "fix_not_effective"
    assert classify_trial(trial(0, False, check="required_calls", detail="x"))[0] == "missing_required_call"
    assert classify_trial(trial(0, False, check="answer_contains", detail="x"))[0] == "wrong_answer"


def test_single_run_flaky_and_failing_tasks_and_one_cluster():
    bad = "hosts/router/mtu: wrong"
    head = run(
        "head",
        [
            task("stable", ok()),
            task("flaky", [trial(0, True), trial(1, False, detail=bad)]),
            task("broken", [trial(0, False, detail=bad), trial(1, False, detail=bad)]),
        ],
    )
    report = triage([head])
    verdicts = {t.task_id: t.verdict for t in report.tasks}
    assert verdicts == {"stable": "stable", "flaky": "flaky", "broken": "failing"}
    assert len(report.clusters) == 1
    cluster = report.clusters[0]
    assert cluster.trials == 3 and set(cluster.tasks) == {"flaky", "broken"} and cluster.new_in_head
    assert [t.task_id for t in report.tasks][0] == "broken"  # worst first


def test_history_marks_regressions_fixes_and_first_seen_commit():
    bad = "hosts/server/up: wrong"
    r1 = run(
        "r1",
        [
            task("a", ok()),
            task("b", ok()),
            task("c", [trial(0, False, detail="old"), trial(1, False, detail="old")]),
        ],
        sha="aaa111222",
    )
    r2 = run(
        "r2",
        [task("a", ok()), task("b", [trial(0, False, detail=bad), trial(1, True)]), task("c", ok())],
        sha="bbb333444",
    )
    r3 = run(
        "r3",
        [
            task("a", [trial(0, False, detail=bad), trial(1, False, detail=bad)]),
            task("b", [trial(0, False, detail=bad), trial(1, False, detail=bad)]),
            task("c", ok()),
        ],
        sha="ccc555666",
    )
    report = triage([r1, r2, r3])
    verdicts = {t.task_id: t.verdict for t in report.tasks}
    assert verdicts == {"a": "new_regression", "b": "degraded", "c": "stable"}
    assert report.base.id == "r2" and report.history == 3
    assert [t.task_id for t in report.regressions] == ["a", "b"]
    (cluster,) = report.clusters
    assert not cluster.new_in_head
    assert (cluster.first_seen_run, cluster.first_seen_sha) == ("r2", "bbb333444")
    fixed = triage([r1, r2, r3, run("r4", [task("a", ok()), task("b", ok()), task("c", ok())])])
    assert {t.task_id: t.verdict for t in fixed.tasks} == {"a": "fixed", "b": "fixed", "c": "stable"}
    assert fixed.clusters == []


def test_tool_error_is_attached_as_context():
    calls = [
        {"tool": "set_mtu", "ok": False, "error_kind": "domain", "error": "mtu must be between 576 and 9216"}
    ]
    report = triage([run("r", [task("t", [trial(0, False, detail="x", tool_calls=calls), trial(1, True)])])])
    assert report.clusters[0].last_tool_error == "set_mtu -> domain: mtu must be between 576 and 9216"


def test_mixed_suites_and_empty_input_are_rejected():
    other = run("o", [task("a", ok())])
    other.suite = "different"
    with pytest.raises(ValueError, match="different suites"):
        triage([run("r", [task("a", ok())]), other])
    with pytest.raises(ValueError, match="at least one"):
        triage([])


def test_markdown_and_json_render():
    report = triage([run("r", [task("t", [trial(0, False, detail="a|b"), trial(1, True)])])])
    md = report.markdown()
    assert "Failure clusters" in md and "a\\|b" in md and "`t`" in md
    assert json.loads(json.dumps(report.to_dict()))["clusters"][0]["trials"] == 1
    assert "no failures" in triage([run("r", [task("t", ok())])]).markdown()


def test_real_netlab_runs_cluster_faults_and_cli_exit_codes(tmp_path):
    suite = load_suite(SUITES / "netlab.yaml")

    def go(agent):
        return asyncio.run(run_suite(suite, agent, RunOptions(n=6, k=4, seed=2)))

    good, bad = (
        go(ScriptedAgent()),
        go(ScriptedAgent(seed=2, fault_rate=0.5, fault_modes=("skip_step", "wrong_args", "bad_answer"))),
    )
    report = triage([good, bad])
    assert report.regressions and report.clusters
    assert sum(c.trials for c in report.clusters) == sum(
        not t.passed for task_ in bad.tasks for t in task_.trials
    )
    assert all(c.new_in_head for c in report.clusters)

    paths = {}
    for name, result in (("good", good), ("bad", bad)):
        paths[name] = tmp_path / f"{name}.json"
        result.save(paths[name])
    md, js = tmp_path / "t.md", tmp_path / "t.json"
    assert (
        main(["triage", str(paths["good"]), str(paths["bad"]), "--markdown", str(md), "--json", str(js)]) == 0
    )
    assert "Failure clusters" in md.read_text() and json.loads(js.read_text())["head"] == bad.id
    assert main(["triage", str(paths["good"]), str(paths["bad"]), "--fail-on-regression"]) == 1
    assert main(["triage", str(paths["good"]), "--fail-on-regression"]) == 0


def test_gate_report_embeds_triage_only_when_head_has_failures(tmp_path):
    from agentproof.gate import compare

    ok_run = run("b", [task("t", ok())])
    bad_run = run("h", [task("t", [trial(0, False, detail="boom"), trial(1, False, detail="boom")])])
    assert "Failure triage" in compare(ok_run, bad_run).markdown()
    assert "Failure triage" not in compare(ok_run, ok_run).markdown()
