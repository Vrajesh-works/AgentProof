from __future__ import annotations

import asyncio
import json

import pytest

from agentproof.agents import ScriptedAgent
from agentproof.cli import main
from agentproof.coverage import build_coverage
from agentproof.runner import RunOptions, run_suite
from agentproof.suite import SuiteError, load_suite, parse_suite
from tests.conftest import SUITES


def tiny(**overrides):
    data = {
        "suite": "tiny",
        "environment": {"type": "netlab"},
        "requirements": {
            "R-1": {"title": "first", "priority": "P0"},
            "R-2": {"title": "second", "priority": "P1"},
            "R-3": {"title": "third", "priority": "P2"},
        },
        "tasks": [
            {
                "id": "a",
                "instruction": "x",
                "covers": ["R-1", "R-2"],
                "expected": {"state_diff": {}},
            },
            {"id": "b", "instruction": "x", "covers": ["R-2"], "expected": {"state_diff": {}}},
            {"id": "orphan", "instruction": "x", "expected": {"state_diff": {}}},
        ],
    }
    data.update(overrides)
    return parse_suite(data)


def test_unknown_or_duplicate_requirement_is_a_validation_error():
    bad = tiny()
    data = bad.model_dump()
    data["tasks"][0]["covers"] = ["R-9"]
    with pytest.raises(SuiteError, match="unknown requirement"):
        parse_suite(data)
    data["tasks"][0]["covers"] = ["R-1", "R-1"]
    with pytest.raises(SuiteError, match="twice"):
        parse_suite(data)


def test_matrix_without_a_run_shows_gaps_and_orphans():
    report = build_coverage(tiny())
    assert [r.id for r in report.rows] == ["R-1", "R-2", "R-3"]
    assert report.covered == 2 and report.coverage == pytest.approx(2 / 3)
    assert [r.id for r in report.uncovered()] == ["R-3"]
    assert [r.id for r in report.uncovered("P0")] == []
    assert report.orphan_tasks == ["orphan"]
    assert {r.id: r.status for r in report.rows} == {"R-1": "not_run", "R-2": "not_run", "R-3": "uncovered"}
    md = report.markdown()
    assert "Gaps: R-3 (P2)" in md and "`orphan`" in md


def test_requirement_takes_the_status_of_its_weakest_task():
    suite = tiny()
    run = asyncio.run(run_suite(suite, ScriptedAgent(), RunOptions(k=2, tasks=["a", "b"])))
    assert {r.id: r.status for r in build_coverage(suite, run).rows}["R-2"] == "pass"
    run.task("b").successes = 1  # flaky
    run.task("a").successes = 0  # failing
    rows = {r.id: r for r in build_coverage(suite, run).rows}
    assert rows["R-1"].status == "fail" and rows["R-2"].status == "fail"
    run.task("a").successes = run.task("a").n
    assert {r.id: r.status for r in build_coverage(suite, run).rows}["R-2"] == "flaky"


def test_run_of_another_suite_is_rejected():
    run = asyncio.run(run_suite(load_suite(SUITES / "airline.yaml"), ScriptedAgent(), RunOptions(k=1)))
    with pytest.raises(ValueError, match="not 'tiny'"):
        build_coverage(tiny(), run)


def test_shipped_netlab_suite_traces_every_task_and_p0_is_covered():
    suite = load_suite(SUITES / "netlab.yaml")
    report = build_coverage(suite)
    assert report.orphan_tasks == []
    assert report.uncovered("P0") == [] and report.uncovered("P1") == []
    assert [r.id for r in report.uncovered()] == ["NET-010"]  # a known, documented gap
    depth = {r.id: len(r.tasks) for r in report.rows}
    assert depth["NET-001"] >= 3 and depth["NET-004"] >= 2 and depth["NET-005"] >= 2


def test_cli_exit_codes_and_outputs(tmp_path, capsys):
    suite = str(SUITES / "netlab.yaml")
    out, js = tmp_path / "m.md", tmp_path / "m.json"
    assert (
        main(["coverage", suite, "--markdown", str(out), "--json", str(js), "--require-priority", "P0"]) == 0
    )
    assert "NET-010" in out.read_text()
    assert json.loads(js.read_text())["covered"] == 10 - 1
    assert main(["coverage", suite, "--require-priority", "P2"]) == 1
    assert main(["coverage", suite, "--min-coverage", "0.95"]) == 1
    assert main(["coverage", suite, "--min-coverage", "0.9"]) == 0
    assert main(["coverage", str(SUITES / "retail.yaml")]) == 1  # no requirements declared
    capsys.readouterr()

    res = tmp_path / "r.json"
    bad = asyncio.run(
        run_suite(
            load_suite(suite),
            ScriptedAgent(task_fault_rates={"server-link-down": 1.0}, fault_modes=("skip_step",)),
            RunOptions(k=1),
        )
    )
    bad.save(res)
    assert main(["coverage", suite, "--results", str(res), "--fail-on-failing"]) == 1
    assert "NET-002" in capsys.readouterr().out
