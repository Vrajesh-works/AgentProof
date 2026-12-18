"""Failure triage: turn run results into a short list of things to look at.

A gate says that something got worse. Triage answers what, and how sure we are:

* every failing trial gets a *signature* (a cause category plus its normalized
  check detail), and trials with the same signature form one cluster, so forty
  red trials with one cause read as one line;
* every task gets a verdict from its latest run and the run before it
  (``new_regression``, ``degraded``, ``persistent``, ``flaky``, ``fixed``,
  ``stable``), because a consistent failure and an intermittent one need
  different work;
* each cluster records the first run in the history where it appeared, with
  that run's git SHA, so the search for the offending change starts at a commit.

Results are ordered oldest to newest and the last one is the run being triaged.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from agentproof.results import RunResult, TaskResult, TrialResult

# Highest severity first; used to sort the report.
VERDICTS = ("new_regression", "degraded", "persistent", "failing", "new_flaky", "flaky", "fixed", "stable")
FAILING_VERDICTS = {"new_regression", "degraded", "persistent", "failing"}

_CHECK_CATEGORY = {
    "state_diff": "wrong_end_state",
    "required_calls": "missing_required_call",
    "forbidden_tools": "forbidden_tool_used",
    "tool_order": "wrong_tool_order",
    "probes": "fix_not_effective",
    "answer_contains": "wrong_answer",
    "answer_not_contains": "wrong_answer",
    "answer_regex": "wrong_answer",
    "answer_schema": "wrong_answer",
}
_CHECK_PRIORITY = list(_CHECK_CATEGORY)
_STOP_CATEGORY = {"budget": "budget_exceeded", "timeout": "timeout", "refusal": "refusal"}

_NUMBER = re.compile(r"\d+")
_SPACE = re.compile(r"\s+")


def _normalize(detail: str) -> str:
    """Make details of the same cause compare equal: digits and spacing do not matter."""
    return _SPACE.sub(" ", _NUMBER.sub("N", detail)).strip()[:140]


def classify_trial(trial: TrialResult) -> tuple[str, str]:
    """Return ``(category, detail)`` for a failed trial."""
    if trial.stop_reason == "error":
        text = trial.error or ""
        category = "harness_error" if text.startswith("environment error") else "agent_error"
        return category, text
    if trial.stop_reason in _STOP_CATEGORY:
        return _STOP_CATEGORY[trial.stop_reason], trial.error or trial.stop_reason
    failed = {c["name"]: c.get("detail", "") for c in trial.checks if not c["passed"]}
    for name in _CHECK_PRIORITY:
        if name in failed:
            return _CHECK_CATEGORY[name], failed[name]
    for name, detail in failed.items():
        if name.startswith("judge"):
            return "judge_failed", detail
    if failed:
        name, detail = next(iter(failed.items()))
        return name, detail
    return "unknown", ""


def signature(trial: TrialResult) -> str:
    category, detail = classify_trial(trial)
    return f"{category}: {_normalize(detail)}" if detail else category


def _last_tool_error(trial: TrialResult) -> str | None:
    for call in reversed(trial.tool_calls):
        if not call.get("ok", True):
            return f"{call['tool']} -> {call.get('error_kind')}: {call.get('error')}"
    return None


def task_status(task: TaskResult | None) -> str | None:
    """``pass``, ``fail`` or ``flaky`` for one task in one run; None when absent."""
    if task is None or task.n == 0:
        return None
    if task.successes == task.n:
        return "pass"
    return "fail" if task.successes == 0 else "flaky"


def verdict(head: str, base: str | None) -> str:
    if head == "pass":
        return "fixed" if base in {"fail", "flaky"} else "stable"
    if head == "flaky":
        return "new_flaky" if base == "pass" else "flaky"
    # head is failing outright
    return {"pass": "new_regression", "flaky": "degraded", "fail": "persistent"}.get(base or "", "failing")


@dataclass
class TaskTriage:
    task_id: str
    verdict: str
    successes: int
    n: int
    base_successes: int | None
    failure_rate: float
    signatures: dict[str, list[int]] = field(default_factory=dict)  # signature -> failing trial indexes

    @property
    def single_cause(self) -> bool:
        return len(self.signatures) == 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "verdict": self.verdict,
            "successes": self.successes,
            "n": self.n,
            "base_successes": self.base_successes,
            "failure_rate": self.failure_rate,
            "signatures": self.signatures,
        }


@dataclass
class Cluster:
    signature: str
    category: str
    trials: int = 0
    tasks: dict[str, list[int]] = field(default_factory=dict)
    example: str = ""
    last_tool_error: str | None = None
    first_seen_run: str | None = None
    first_seen_sha: str | None = None
    new_in_head: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "signature": self.signature,
            "category": self.category,
            "trials": self.trials,
            "tasks": self.tasks,
            "example": self.example,
            "last_tool_error": self.last_tool_error,
            "first_seen_run": self.first_seen_run,
            "first_seen_sha": self.first_seen_sha,
            "new_in_head": self.new_in_head,
        }


@dataclass
class Triage:
    head: RunResult
    base: RunResult | None
    history: int
    tasks: list[TaskTriage]
    clusters: list[Cluster]

    @property
    def regressions(self) -> list[TaskTriage]:
        return [t for t in self.tasks if t.verdict in {"new_regression", "degraded", "new_flaky"}]

    @property
    def failing_tasks(self) -> list[TaskTriage]:
        return [t for t in self.tasks if t.verdict in FAILING_VERDICTS]

    def to_dict(self) -> dict[str, Any]:
        return {
            "suite": self.head.suite,
            "head": self.head.id,
            "base": self.base.id if self.base else None,
            "runs_considered": self.history,
            "tasks": [t.to_dict() for t in self.tasks],
            "clusters": [c.to_dict() for c in self.clusters],
        }

    def markdown(self, max_clusters: int = 8) -> str:
        counts = {v: sum(t.verdict == v for t in self.tasks) for v in VERDICTS}
        summary = ", ".join(f"{n} {v.replace('_', ' ')}" for v, n in counts.items() if n and v != "stable")
        stable = counts["stable"]
        lines = [
            f"## Failure triage: `{self.head.suite}`",
            "",
            f"{len(self.tasks)} tasks over {self.history} run(s): {summary or 'no failures'}"
            f"{f', {stable} stable' if stable else ''}.",
        ]
        if self.clusters:
            lines += [
                "",
                "### Failure clusters",
                "",
                "| Trials | Category | Signature | Tasks | First seen |",
                "| ---: | --- | --- | --- | --- |",
            ]
            for c in self.clusters[:max_clusters]:
                names = ", ".join(f"`{t}`" for t in list(c.tasks)[:3]) + (" ..." if len(c.tasks) > 3 else "")
                seen = (
                    "this run"
                    if c.new_in_head
                    else f"{c.first_seen_run} ({(c.first_seen_sha or 'no sha')[:9]})"
                )
                sig = c.signature.replace("|", "\\|")
                lines.append(f"| {c.trials} | {c.category} | {sig} | {names} | {seen} |")
            if len(self.clusters) > max_clusters:
                lines.append(f"\n{len(self.clusters) - max_clusters} more cluster(s) not shown.")
        interesting = [t for t in self.tasks if t.verdict not in {"stable", "fixed"}]
        if interesting:
            lines += [
                "",
                "### Tasks",
                "",
                "| Task | Verdict | Passed | Before | Causes |",
                "| --- | --- | ---: | ---: | --- |",
            ]
            for t in interesting:
                before = "-" if t.base_successes is None else f"{t.base_successes}/{t.n}"
                cause = "one cause" if t.single_cause else f"{len(t.signatures)} causes"
                lines.append(
                    f"| `{t.task_id}` | {t.verdict.replace('_', ' ')} | {t.successes}/{t.n} | {before} | {cause} |"
                )
        return "\n".join(lines) + "\n"


def triage(runs: list[RunResult]) -> Triage:
    """Triage ``runs[-1]`` against the runs before it (oldest first)."""
    if not runs:
        raise ValueError("triage needs at least one run")
    head = runs[-1]
    suites = {r.suite for r in runs}
    if len(suites) > 1:
        raise ValueError(f"cannot triage runs of different suites: {sorted(suites)}")
    history = runs[:-1]
    base = history[-1] if history else None

    task_rows: list[TaskTriage] = []
    clusters: dict[str, Cluster] = {}
    for task in head.tasks:
        head_status = task_status(task)
        assert head_status is not None
        base_task = base.task(task.task_id) if base else None
        base_status = task_status(base_task)
        sigs: dict[str, list[int]] = {}
        for trial in task.trials:
            if trial.passed:
                continue
            sig = signature(trial)
            sigs.setdefault(sig, []).append(trial.index)
            cluster = clusters.get(sig)
            if cluster is None:
                category, detail = classify_trial(trial)
                cluster = clusters[sig] = Cluster(
                    sig, category, example=detail[:300], last_tool_error=_last_tool_error(trial)
                )
            cluster.trials += 1
            cluster.tasks.setdefault(task.task_id, []).append(trial.index)
        task_rows.append(
            TaskTriage(
                task.task_id,
                verdict(head_status, base_status),
                task.successes,
                task.n,
                base_task.successes if base_task else None,
                round(1 - task.successes / task.n, 6),
                sigs,
            )
        )

    for sig, cluster in clusters.items():
        for run in history:
            if any(not t.passed and signature(t) == sig for task in run.tasks for t in task.trials):
                cluster.first_seen_run, cluster.first_seen_sha = run.id, run.git_sha
                break
        else:
            cluster.new_in_head = True
            cluster.first_seen_run, cluster.first_seen_sha = head.id, head.git_sha

    order = {v: i for i, v in enumerate(VERDICTS)}
    task_rows.sort(key=lambda t: (order[t.verdict], -t.failure_rate, t.task_id))
    ordered_clusters = sorted(clusters.values(), key=lambda c: (-c.trials, c.signature))
    return Triage(head, base, len(runs), task_rows, ordered_clusters)
