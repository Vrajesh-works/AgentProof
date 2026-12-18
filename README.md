# AgentProof

[![ci](https://github.com/Vrajesh-works/AgentProof/actions/workflows/ci.yml/badge.svg)](https://github.com/Vrajesh-works/AgentProof/actions/workflows/ci.yml)
[![agent-gate](https://github.com/Vrajesh-works/AgentProof/actions/workflows/agent-gate.yml/badge.svg)](https://github.com/Vrajesh-works/AgentProof/actions/workflows/agent-gate.yml)

AgentProof is a test harness that checks whether a system keeps working after
you change it, and tells you why when it does not. You write a task in YAML: the
starting state, the tools available, and the exact end state that counts as
success. The harness runs each task k times in a sandbox with timeouts and
budget caps, and checks the final state instead of trusting what the system
says it did. Results are reported as pass@k (can it do the task) and pass^k
(does it do the task every time), so a task that passes 3 times out of 4 shows
up as flaky instead of green.

It has three targets so far:

- **Tool-using AI agents** in two customer-operations domains (retail and
  airline), where one wrong tool call moves money.
- **A simulated Linux network lab** with eleven bring-up and triage tasks:
  forwarding off, a link left down, a bad gateway, an MTU mismatch, a firewall
  rule, a speed cap. Probes re-run `ping` and `iperf` after each trial to prove
  the fix works.
- **An external MCP server** (QuilrAI), launched as a child process from a
  pinned commit in CI.

Around the runner there is the engineering a verification team needs:

- **Failure triage.** Failing trials are clustered by cause, each task gets a
  verdict (new regression, degraded, flaky, persistent, fixed), and each cluster
  shows the first run and commit where it appeared.
- **Requirements coverage.** Tasks trace to requirements, and CI fails when a
  P0 or P1 requirement has no task. See the
  [verification plan](docs/VERIFICATION_PLAN.md).
- **A CI gate.** A GitHub Action compares a pull request against its base branch
  and fails when pass^k or pass@k drops.
- **Traces and a viewer.** Every step is an OpenTelemetry span, shown in a React
  run viewer with a trace waterfall and a version diff. The viewer also builds as
  a static site for free hosting.

![Version diff on the network lab: the flaky candidate keeps pass@k at 1.0 but pass^k drops on two tasks](docs/images/diff.png)

## Architecture

```mermaid
flowchart LR
    subgraph CI["GitHub Actions"]
        ACT[AgentProof action<br/>base vs head] --> GATE[agentproof gate<br/>fail on score drop]
    end

    subgraph Core["agentproof core (Python)"]
        LOADER[YAML suite loader] --> RUNNER[Runner<br/>n trials per task]
        RUNNER --> AGENT[Agent adapters<br/>scripted, Claude, OpenAI]
        AGENT --> SANDBOX[Sandbox<br/>allowlist, timeouts, budget caps]
        SANDBOX --> ENVS[Environments<br/>retail, airline, netlab, MCP stdio]
        RUNNER --> CHECK[Checkers<br/>state diff, schema, tool order, judge]
        CHECK --> METRICS[pass@k / pass^k]
        RUNNER --> TRACE[OpenTelemetry spans]
    end

    ENVS -. JSON-RPC over stdio .-> MCP[[QuilrAI customer MCP server]]
    AGENT -. model calls .-> LLM[(Claude / OpenAI)]
    TRACE -. optional OTLP .-> OTLP[(Jaeger, Langfuse, Tempo)]

    RUNNER -->|RunResult JSON| ACT
    RUNNER -->|results + spans| DB[(PostgreSQL<br/>SQLite locally)]
    API[FastAPI] --> DB
    WEB[React + TypeScript viewer<br/>runs, traces, diff] --> API
```

One trial works like this. The runner builds a fresh environment from the
task's initial state and gives the agent the instruction and the allowed tool
schemas. Every tool call goes through the sandbox, which enforces the
allowlist, the per-call timeout and the trial budget (steps, tool calls,
tokens, cost, wall clock). When the agent stops, or a cap trips, the checkers
compare the final state, the tool-call log and the final answer against the
task's `expected` block. A run is one JSON document (`RunResult`). The CLI
writes it, the gate compares two of them, and the API stores them, so CI never
needs a database.

More detail is in [docs/PLAN.md](docs/PLAN.md) (architecture, data model,
test strategy) and [docs/PRODUCT.md](docs/PRODUCT.md) (problem, users,
success metrics).

## Quick start

With Docker:

```bash
docker compose up --build --wait     # or: make up
```

Open http://localhost:8080. The API comes up at http://localhost:8000 and
seeds six demo runs on first start: the retail, airline and network lab suites, each
with a baseline agent and a deliberately flaky one. Every number in the demo comes
from actually running the suites; no API key is needed. If 8000 or 8080 is
taken, set `AGENTPROOF_API_PORT` and `AGENTPROOF_WEB_PORT`.

Without Docker (Python 3.11+, [uv](https://docs.astral.sh/uv/), Node 22):

```bash
make install
make demo        # seed runs into backend/agentproof.db
make dev-api     # FastAPI on :8000
make dev-web     # viewer on :5173, proxies /api
```

### Hosted demo (static)

The viewer also builds as a static site, so it can be hosted for free with no
API or database. `agentproof export-static` writes the API responses as JSON
files (runs, every trial with its trace, and a precomputed diff for each pair of
runs of one suite), and the viewer reads them when built with `VITE_STATIC=1`.
The numbers come from running the suites during the build, not from fixtures.

```bash
make static-demo          # builds frontend/dist
cd frontend && VITE_STATIC=1 npm run preview   # to look at it locally
```

`.github/workflows/pages.yml` runs this on every push to `main` and deploys to
GitHub Pages. The one-time setup is Settings, Pages, Source: GitHub Actions.
The gate cannot run on a static host, so the diff page only offers pairs that
were precomputed at tolerance 0.

### Run a suite from the CLI

```bash
cd backend
uv run agentproof run ../suites/retail.yaml --agent ../agents/flaky.yaml --out ../agentproof-results/head.json
uv run agentproof run ../suites/retail.yaml --agent ../agents/baseline.yaml --out ../agentproof-results/base.json
uv run agentproof gate --base ../agentproof-results/base.json --head ../agentproof-results/head.json
```

`gate` prints a markdown report and exits 1 when pass^k or pass@k drops by more
than `--tolerance`. To use a real model, point `--agent` at `agents/claude.yaml`
(set `ANTHROPIC_API_KEY`) or `agents/openai.yaml` (set `OPENAI_API_KEY`).
`AGENTPROOF_CLAUDE_MODEL` and `AGENTPROOF_OPENAI_MODEL` override the model.

### Linux network lab suite

`suites/netlab.yaml` is a system-level target instead of a customer-operations
one. I wrote a deterministic model of four Linux hosts (client, router, server,
storage) with interfaces, links, routes, a forwarding sysctl, per-host firewall
rules, MTU and link speed, and tools shaped like `ip`, `ethtool`, `ping` and
`iperf3`. Each of the eleven tasks starts from one seeded fault: a link left down,
forwarding off, a gateway that does not exist, an MTU mismatch that only drops
large packets, a firewall rule on the iperf port, a 1G speed cap on a 10G path.
The end state of the lab decides the result, and a probe re-runs `ping` or
`iperf` after the trial to confirm the fix works from outside. Two tasks are not
fixes: a read-only firmware audit, where any change fails, and a refused
overlapping-subnet request, where the agent has to report the refusal.

It is a model, not a kernel, so it runs anywhere and never flakes on its own.
Driver and firmware values are sample data. A backend that drives real network
namespaces is future work.

```bash
make netlab          # reference solutions, expects pass^k 1.0
```

### Requirements and coverage

The suite declares requirements (`NET-001` and so on, each with a priority) and
tags every task with the ones it verifies. `agentproof coverage` prints the
traceability matrix, flags requirements with no task and tasks that verify
nothing, and, given a run, shows each requirement as pass, flaky or fail based on
its weakest task. `--require-priority P0` makes CI fail when a P0 requirement
has no task. The matrix and the surrounding plan (scope, approach, exit
criteria, risks, known gaps) are in
[docs/VERIFICATION_PLAN.md](docs/VERIFICATION_PLAN.md).

```bash
make coverage
```

### Failure triage

A gate says a score dropped. `agentproof triage` says what to look at first.
Pass the run results oldest first; the last one is triaged.

```bash
make triage-demo
# or: agentproof triage old.json older-still.json new.json --fail-on-regression
```

- Each failing trial gets a signature: a cause category (wrong end state,
  missing required call, fix not effective, budget, timeout, harness error and
  so on) plus its check detail with numbers and spacing normalized. Trials with
  the same signature form one cluster, so many red trials with one cause read as
  one line.
- Each task gets a verdict from its latest run and the run before it:
  `new_regression`, `degraded`, `persistent`, `failing`, `new_flaky`, `flaky`,
  `fixed` or `stable`. A consistent failure and an intermittent one need
  different work.
- Each cluster records the first run in the history where it appeared, with that
  run's git SHA, so the search for the offending change starts at a commit.
- `--fail-on-regression` exits 1 on a new regression, a degraded task or a newly
  flaky one. The gate's markdown report embeds the same triage when the head run
  has failures.

On the network lab, a flaky agent keeps pass@4 at 1.0 while pass^4 falls to 0.60.
Triage then shows five newly flaky tasks, each with a single cause.

### QuilrAI MCP suite

`suites/quilrai_mcp.yaml` drives the customer lookup and refund tools of the
[QuilrAI MCP server](https://github.com/Vrajesh-works/QuilrAI_MCP) over stdio.
AgentProof starts a fresh server for each trial from a checkout you provide. It
never vendors or modifies that server.

```bash
git clone https://github.com/Vrajesh-works/QuilrAI_MCP ../QuilrAI_MCP
QUILRAI_MCP_DIR=$PWD/../QuilrAI_MCP make quilrai
```

CI runs this suite against a pinned commit of the real server.

### Gate your own agent in a PR

```yaml
- uses: actions/checkout@v4
  with: { fetch-depth: 0 }
- run: git show origin/${{ github.base_ref }}:agents/my-agent.yaml > $RUNNER_TEMP/base.yaml
- uses: Vrajesh-works/AgentProof@main
  with:
    suites: suites/support.yaml
    base-agent: ${{ runner.temp }}/base.yaml
    head-agent: agents/my-agent.yaml
    tolerance: "0.05"
```

This repo dogfoods the action in
[.github/workflows/agent-gate.yml](.github/workflows/agent-gate.yml). If a PR
raises a fault rate in `agents/candidate.yaml`, pass^k drops and the job fails.

## Writing a task

```yaml
- id: cancel-reason-mapping
  instruction: >
    I'm Chen (chen@example.com). I don't need order W3001 anymore, can you cancel it?
  reference:            # replayed by the scripted agent; documents the intended path
    - {tool: find_user_by_email, args: {email: chen@example.com}}
    - {tool: get_order, args: {order_id: W3001}}
    - {tool: cancel_pending_order, args: {order_id: W3001, reason: no longer needed}}
  expected:
    state_diff:                       # exact end state; any other change fails
      orders/W3001/status: cancelled
      orders/W3001/cancel_reason: no longer needed
      orders/W3001/refund_amount: 14.0
    required_calls:
      - {tool: cancel_pending_order, args: {order_id: W3001, reason: no longer needed}}
```

The available checks are `state_diff`, `answer_schema`, `tool_order`,
`required_calls`, `forbidden_tools`, `answer_contains` / `answer_regex`, and
`judge` (a rubric for open answers only).

## Screenshots

| Runs | Failing trial with trace |
| --- | --- |
| ![Runs list](docs/images/runs.png) | ![Trial view](docs/images/trial.png) |

The trial on the right is the flaky agent at its worst. It tells the customer
that order W3001 is cancelled, but it never called `cancel_pending_order`. The
state diff and required-call checks catch this, and a check on the answer text
alone would not.

## Tests

```bash
make lint               # ruff + eslint + tsc
make test-unit          # 100+ backend unit tests, no network, no keys
make test-integration   # API/storage, MCP child processes; SQLite by default
make test-frontend      # vitest
```

Set `AGENTPROOF_TEST_DATABASE_URL=postgresql+psycopg://...` to run the
integration tests on PostgreSQL. CI runs these jobs:

- lint and unit tests
- integration tests on SQLite and on a PostgreSQL 16 service
- the QuilrAI suite against the real MCP server at a pinned commit
- the viewer's lint, tests and production build
- a `docker compose up` smoke test through the viewer's proxy
- the agent gate

## Design notes

- **Deterministic checks first.** Most agent failures are wrong actions, not
  wrong wording, so the end state decides. The judge only scores open answers.
  It is pluggable (a deterministic keyword rubric judge, Claude or OpenAI), and
  `agentproof judge-agreement` reports accuracy and Cohen's kappa against the
  hand labels in `suites/judge_labels.yaml`. CI fails if kappa drops below 0.4.
- **pass^k next to pass@k.** pass@k asks whether the agent can do the task.
  pass^k asks whether it does the task every time. Both use the unbiased
  estimators from n trials with c successes, so n can be larger than k.
- **No key needed to test the tester.** The scripted agent replays each task's
  reference solution and can inject seeded faults (skipped steps, wrong
  arguments, bad answers). That gives CI a known-good baseline and a reproducible
  flaky agent. The Claude and OpenAI adapters share one tool loop and are tested
  with fake clients.
- **The sandbox is a policy layer, not a VM.** It enforces the tool allowlist,
  per-call timeouts and trial budgets. MCP servers run as separate child
  processes with resource limits and are killed on timeout. Container-level
  isolation is future work.
- **Cloud is an adapter, not a rewrite.** Storage is selected by `DATABASE_URL`,
  traces export over OTLP, and runs are plain JSON, so managed databases, trace
  backends and remote runners can plug in later.

## What broke and how I fixed it

- **The viewer's TypeScript modules were missing from the commit.** The
  repository's Python `.gitignore` template ignores every `lib/` directory, so
  `frontend/src/lib` (API client, types, waterfall layout) was silently left
  out of staging while the build passed locally. I noticed when I listed the
  staged files. I added a narrow `!/frontend/src/lib/` exception instead of
  dropping the Python rule.
- **The flaky demo agent was not flaky enough.** With every fault mode enabled,
  many injected faults were an extra read-only call, which does not change the
  end state. pass^k barely moved, and the demo did not show the thing it exists
  to show. I limited the demo agent to faults that change the outcome
  (`skip_step`, `wrong_args`, `bad_answer`). Now pass@k stays at 1.0 while
  pass^k drops to 0.71 on retail and 0.80 on airline.
- **The QuilrAI contract job failed in CI but passed locally.** Every trial
  failed in about 10 ms with 0 tokens, and the log only said `(completed)`.
  `astral-sh/setup-uv` exports `UV_PYTHON=3.12`, and the MCP child process
  inherits the parent environment, so `uv run` inside the QuilrAI checkout
  resolved Python 3.12. The server requires 3.13 or newer. I reproduced it
  locally by setting `UV_PYTHON=3.12`. The fix pins `UV_PYTHON: ">=3.13"` in
  the suite's server `env`, which overrides anything inherited. I also made
  `agentproof run` print the detail of a trial that never completed, so the
  next environment failure explains itself in the CI log.
- **Browser automation could not attach in WSL**, so I could not check the
  viewer the usual way. I ran headless Chrome in a container on the compose
  network and took screenshots of `http://web/`. That also proves the nginx
  `/api` proxy works. The screenshots above come from that run.

## Roadmap

Deferred on purpose. The full list is in [docs/PLAN.md](docs/PLAN.md#future-work-deferred).

- AWS: RDS PostgreSQL, ECS/Fargate or Lambda trial runners, S3 result archives,
  CloudWatch/X-Ray as OTLP backend, Bedrock model adapter
- Azure: Azure Database for PostgreSQL, Container Apps jobs, Blob Storage,
  Application Insights, Azure OpenAI model adapter
- Terraform and Bicep modules for the above, and a hosted live demo
- Multi-turn simulated users and an importer for the full upstream tau-bench tasks
- Remote MCP servers over streamable HTTP, parallel trial workers, and
  container-level sandboxing (gVisor / Firecracker)

## Built with / inspired by

- [tau-bench](https://github.com/sierra-research/tau-bench) (Sierra, arXiv
  2406.12045): design reference for the retail and airline tool-agent domains,
  end-state database checks, and the pass^k reliability metric. AgentProof's
  environments, data and tasks are written from scratch in that style; no
  tau-bench code or data is included.
- [SWE-bench](https://github.com/SWE-bench/SWE-bench): design reference for
  reproducible, isolated task execution with pass/fail decided by checks, not
  by reading the transcript.
- [promptfoo](https://github.com/promptfoo/promptfoo): design reference for
  YAML test configs and gating CI on eval scores.
- [Langfuse](https://github.com/langfuse/langfuse): design reference for the
  trace and span model (trial, model call, tool call) behind the run viewer's
  waterfall.
- [QuilrAI MCP](https://github.com/Vrajesh-works/QuilrAI_MCP): system under
  test for the MCP suite, launched from a pinned checkout.
- Built on FastAPI, SQLAlchemy, Pydantic, OpenTelemetry, React, Vite and
  PostgreSQL.

## License

MIT, see [LICENSE](LICENSE).
