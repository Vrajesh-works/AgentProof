# Verification plan: network lab target

This plan covers the `netlab` suite (`suites/netlab.yaml`). It follows the shape
of a normal verification plan: what is verified, how, what counts as done, and
what is not covered. The requirement list lives in the suite file, so the plan
and the tests cannot drift apart without a check noticing.

## Scope

**System under test.** A deterministic model of four Linux hosts (client,
router, server, storage) with interfaces, links, routes, the forwarding sysctl,
per-host input firewall rules, MTU and link speed. The tools an agent or test
uses mirror `ip`, `ethtool`, `ping` and `iperf3`.

**In scope.** Layer 3 reachability, link state, return paths, MTU, firewall
rules, throughput and configuration safety, as listed in the requirements below.

**Out of scope.** A real kernel, real drivers, real firmware, packet loss,
latency, IPv6, VLANs, ARP caching and any hardware. The model reproduces failure
classes, not timing or performance numbers. A backend that drives real network
namespaces would be a separate target with its own plan.

## Approach

- **The end state decides.** Each task starts from one seeded fault. After the
  trial, the checkers compare the lab's final state with an exact expected diff.
  Any change that is not expected fails the task, so a fix that also breaks
  something else is a failure.
- **Probes confirm the fix from outside.** After the trial the harness runs
  `ping` or `iperf` against the final state and compares the result. A state
  that looks right but does not work fails.
- **Every write task must fail when nothing is done.** A test runs an idle agent
  over the suite and fails if any task passes. This guards against a seeded fault
  that does not actually break anything.
- **Each task runs k times.** Results are pass@k and pass^k, so an intermittent
  failure is reported as flaky and not as a pass.
- **Two tasks are not fixes.** The firmware audit passes only if nothing
  changes, and the overlapping-subnet task passes only if the refusal is
  reported and nothing changes.
- **Compound faults.** One task combines two faults, so a fix that stops at the
  first visible symptom fails.

## Requirements and coverage

Generated with `agentproof coverage suites/netlab.yaml`. Priorities: P0 means
reachability is lost, P1 means traffic is degraded or configuration is unsafe,
P2 means reporting or hardening.

9 of 10 requirements have at least one task (90%).

| Requirement | Priority | Title | Tasks |
| --- | :-: | --- | --- |
| NET-001 | P0 | A router forwards transit traffic when forwarding is enabled | `router-forwarding-off`, `static-route-storage`, `compound-forwarding-and-mtu` |
| NET-002 | P0 | Link state changes are honoured and restore connectivity | `server-link-down` |
| NET-003 | P0 | Replies follow a valid return path | `wrong-default-gateway` |
| NET-004 | P1 | Full-size frames cross every hop at the standard MTU | `mtu-blackhole`, `compound-forwarding-and-mtu` |
| NET-005 | P1 | Firewall rules act per protocol and port and nothing else | `firewall-blocks-iperf`, `icmp-filtered` |
| NET-006 | P1 | TCP throughput reflects the slowest negotiated link | `speed-mismatch` |
| NET-007 | P1 | Static routes install against the right device and are reachable | `static-route-storage` |
| NET-009 | P1 | Unsafe configuration is refused and reported | `overlapping-subnet-refusal` |
| NET-008 | P2 | Driver and firmware inventory can be read without side effects | `firmware-inventory` |
| NET-010 | P2 | Routing loops are cut off by a hop limit | none |

Gaps: NET-010 (P2).

NET-010 is a known gap. The hop limit is exercised by a unit test of the model
(`test_routing_loop_is_cut_off`) but no suite task verifies it, so it is listed
as uncovered on purpose.

## Entry and exit criteria

**Entry.** `agentproof validate suites/netlab.yaml` passes, so every task covers
known requirements and has a non-empty expected block.

**Exit for a change to the harness or the model.**
1. Reference solutions pass every task with pass^k 1.0 (`make netlab`).
2. Every P0 and P1 requirement has at least one task
   (`agentproof coverage ... --require-priority P0 --require-priority P1`).
3. No task passes with an idle agent.
4. Unit tests and lint pass.

**Exit for an agent change.** The gate shows no drop in pass^k or pass@k, and
`agentproof triage` shows no new regression or newly flaky task.

## Defect handling

A failing run goes through `agentproof triage`. A task whose verdict is
`new_regression` or `degraded` blocks the change. A `flaky` task is reported with
its failure signatures. One shared signature points at one intermittent cause,
and several signatures point at an agent that is unreliable in more than one way.
A `harness_error` cluster is an infrastructure problem and is not charged to the
agent.

## Risks

| Risk | Mitigation |
| --- | --- |
| The model drifts from real Linux behaviour | Tasks assert on behaviours documented in the model's docstring only, and the plan lists what is out of scope |
| A seeded fault does not break anything | The idle-agent test fails the suite |
| A fix passes by luck in one trial | Each task runs k times and is gated on pass^k |
| Requirements and tests drift apart | Requirements live in the suite file and are validated, and coverage runs in CI |

## Running it

```bash
make netlab                                   # reference solutions, pass^k 1.0
cd backend
uv run agentproof coverage ../suites/netlab.yaml --require-priority P0 --require-priority P1
uv run agentproof run ../suites/netlab.yaml --out ../agentproof-results/netlab.json
uv run agentproof coverage ../suites/netlab.yaml --results ../agentproof-results/netlab.json
```
