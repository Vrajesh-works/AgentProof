"""Export the viewer's data as plain JSON files, so the viewer can be hosted statically.

The files mirror the API responses one to one, so the viewer reads them with the
same types it uses for the live API:

    data/runs.json                       GET /api/runs
    data/runs/<run>.json                 GET /api/runs/<run>
    data/trials/<run>/<task>/<i>.json    GET /api/runs/<run>/tasks/<task>/trials/<i>
    data/diffs/<base>__<head>.json       GET /api/diff, for every ordered pair of runs of one suite

Diffs are precomputed at tolerance 0 because a static host cannot run the gate.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agentproof.db import Database
from agentproof.gate import compare


def _write(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, separators=(",", ":")) + "\n", encoding="utf-8")


def export_static(db: Database, out: Path) -> dict[str, int]:
    """Write every run, trial and same-suite diff under ``out/data``. Returns file counts."""
    data = out / "data"
    listing = db.list_runs(limit=1000)
    _write(data / "runs.json", listing)
    counts = {"runs": 0, "trials": 0, "diffs": 0}
    runs = {}
    for item in listing:
        run = db.get_run(item["id"])
        if run is None:
            continue
        runs[run.id] = run
        _write(data / "runs" / f"{run.id}.json", run.model_dump(mode="json"))
        counts["runs"] += 1
        for task in run.tasks:
            for trial in task.trials:
                full = db.get_trial(run.id, task.task_id, trial.index)
                if full is not None:
                    _write(
                        data / "trials" / run.id / task.task_id / f"{trial.index}.json",
                        full.model_dump(mode="json"),
                    )
                    counts["trials"] += 1
    for base in runs.values():
        for head in runs.values():
            if base.id == head.id or base.suite != head.suite:
                continue
            report = compare(base, head)
            _write(
                data / "diffs" / f"{base.id}__{head.id}.json",
                {**report.to_dict(), "markdown": report.markdown()},
            )
            counts["diffs"] += 1
    return counts
