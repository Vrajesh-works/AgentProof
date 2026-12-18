"""Requirements traceability: which requirement is verified by which task, and how it is doing.

A suite may declare ``requirements`` and tag each task with ``covers``. The matrix
answers three questions a verification plan has to answer: is every requirement
covered by at least one task (and how deeply), is any task verifying nothing
anyone wrote down, and, given a run, which requirements are currently passing,
flaky or failing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agentproof.results import RunResult
from agentproof.suite import Suite
from agentproof.triage import task_status

PRIORITIES = ("P0", "P1", "P2")
# Worst first, so a requirement takes the status of its weakest task.
STATUS_ORDER = ("fail", "flaky", "pass", "not_run", "uncovered")


@dataclass
class RequirementRow:
    id: str
    title: str
    priority: str
    tasks: list[str] = field(default_factory=list)
    task_status: dict[str, str] = field(default_factory=dict)  # task id -> pass / flaky / fail / not_run
    status: str = "uncovered"

    @property
    def covered(self) -> bool:
        return bool(self.tasks)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "priority": self.priority,
            "tasks": self.tasks,
            "task_status": self.task_status,
            "status": self.status,
        }


@dataclass
class CoverageReport:
    suite: str
    run_id: str | None
    rows: list[RequirementRow]
    orphan_tasks: list[str]

    @property
    def covered(self) -> int:
        return sum(r.covered for r in self.rows)

    @property
    def coverage(self) -> float:
        return self.covered / len(self.rows) if self.rows else 1.0

    def uncovered(self, priority: str | None = None) -> list[RequirementRow]:
        return [r for r in self.rows if not r.covered and priority in (None, r.priority)]

    def by_status(self, status: str) -> list[RequirementRow]:
        return [r for r in self.rows if r.status == status]

    def to_dict(self) -> dict[str, Any]:
        return {
            "suite": self.suite,
            "run": self.run_id,
            "requirements": len(self.rows),
            "covered": self.covered,
            "coverage": round(self.coverage, 4),
            "orphan_tasks": self.orphan_tasks,
            "rows": [r.to_dict() for r in self.rows],
        }

    def markdown(self) -> str:
        lines = [
            f"## Requirements coverage: `{self.suite}`",
            "",
            f"{self.covered} of {len(self.rows)} requirements have at least one task "
            f"({self.coverage:.0%})."
            + (f" Results from run `{self.run_id}`." if self.run_id else " No run supplied, so no results."),
            "",
        ]
        with_run = self.run_id is not None
        lines += [
            "| Requirement | Priority | Title | Tasks |" + (" Status |" if with_run else ""),
            "| --- | :-: | --- | --- |" + (" --- |" if with_run else ""),
        ]
        for r in self.rows:
            if r.tasks:
                tasks = ", ".join(f"`{t}` ({r.task_status[t]})" if with_run else f"`{t}`" for t in r.tasks)
            else:
                tasks = "none"
            status = f" {r.status.replace('_', ' ')} |" if with_run else ""
            lines.append(f"| {r.id} | {r.priority} | {r.title} | {tasks} |{status}")
        gaps = self.uncovered()
        if gaps:
            lines += ["", "Gaps: " + ", ".join(f"{r.id} ({r.priority})" for r in gaps) + "."]
        if self.orphan_tasks:
            lines += [
                "",
                "Tasks that verify no requirement: " + ", ".join(f"`{t}`" for t in self.orphan_tasks) + ".",
            ]
        return "\n".join(lines) + "\n"


def build_coverage(suite: Suite, run: RunResult | None = None) -> CoverageReport:
    if run is not None and run.suite != suite.suite:
        raise ValueError(f"run is for suite {run.suite!r}, not {suite.suite!r}")
    rows = {rid: RequirementRow(rid, req.title, req.priority) for rid, req in suite.requirements.items()}
    orphans = []
    for task in suite.tasks:
        if not task.covers:
            orphans.append(task.id)
        status = "not_run"
        if run is not None:
            status = task_status(run.task(task.id)) or "not_run"
        for rid in task.covers:
            rows[rid].tasks.append(task.id)
            rows[rid].task_status[task.id] = status
    for row in rows.values():
        if not row.tasks:
            row.status = "uncovered"
        elif run is None:
            row.status = "not_run"
        else:
            row.status = min(row.task_status.values(), key=STATUS_ORDER.index)
    ordered = sorted(rows.values(), key=lambda r: (PRIORITIES.index(r.priority), r.id))
    return CoverageReport(suite.suite, run.id if run else None, ordered, orphans)
