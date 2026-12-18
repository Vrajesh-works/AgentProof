from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from agentproof.agents import ScriptedAgent
from agentproof.api import create_app
from agentproof.cli import main
from agentproof.db import Database
from agentproof.runner import RunOptions, run_suite
from agentproof.staticsite import export_static
from agentproof.suite import load_suite
from tests.conftest import SUITES


@pytest.fixture(scope="module")
def populated(tmp_path_factory):
    db = Database(f"sqlite:///{tmp_path_factory.mktemp('db') / 'x.db'}")
    suite = load_suite(SUITES / "netlab.yaml")
    flaky = ScriptedAgent(seed=2, fault_rate=0.5, fault_modes=("skip_step", "wrong_args", "bad_answer"))
    ids = []
    for agent in (ScriptedAgent(), flaky):
        run = asyncio.run(
            run_suite(suite, agent, RunOptions(k=2, tasks=["server-link-down", "mtu-blackhole"]))
        )
        db.save_run(run)
        ids.append(run.id)
    other = asyncio.run(run_suite(load_suite(SUITES / "airline.yaml"), ScriptedAgent(), RunOptions(k=1)))
    db.save_run(other)
    return db, ids, other.id


def read(path):
    return json.loads(path.read_text())


def test_export_mirrors_every_api_response(populated, tmp_path):
    db, (base, head), other = populated
    counts = export_static(db, tmp_path)
    assert counts == {"runs": 3, "trials": 2 * 2 * 2 + 5, "diffs": 2}  # one suite pair both ways
    data = tmp_path / "data"
    with TestClient(create_app(db, seed_demo=False)) as client:
        assert read(data / "runs.json") == client.get("/api/runs").json()
        for run_id in (base, head, other):
            assert read(data / "runs" / f"{run_id}.json") == client.get(f"/api/runs/{run_id}").json()
        trial = client.get(f"/api/runs/{head}/tasks/mtu-blackhole/trials/1").json()
        assert read(data / "trials" / head / "mtu-blackhole" / "1.json") == trial
        assert trial["spans"]  # the waterfall needs spans, which the run document omits
        assert (
            read(data / "diffs" / f"{base}__{head}.json")
            == client.get(f"/api/diff?base={base}&head={head}").json()
        )


def test_diffs_are_only_written_for_runs_of_the_same_suite(populated, tmp_path):
    db, (base, head), other = populated
    export_static(db, tmp_path)
    names = {p.name for p in (tmp_path / "data" / "diffs").iterdir()}
    assert names == {f"{base}__{head}.json", f"{head}__{base}.json"}
    assert not any(other in n for n in names)


def test_cli_seeds_demo_into_a_fresh_database_and_fails_on_an_empty_one(tmp_path):
    url = f"sqlite:///{tmp_path / 'fresh.db'}"
    assert main(["export-static", "--out", str(tmp_path / "e"), "--database", url]) == 1
    assert main(["export-static", "--out", str(tmp_path / "s"), "--database", url, "--seed-demo"]) == 0
    runs = read(tmp_path / "s" / "data" / "runs.json")
    assert {r["suite"] for r in runs} == {"retail-core", "airline-core", "netlab-bringup"}
    assert len(runs) == 6
