from __future__ import annotations

import asyncio

import pytest

from agentproof.agents import ScriptedAgent
from agentproof.envs.base import deep_merge
from agentproof.envs.netlab import DEFAULT_STATE, make_netlab, route_key
from agentproof.runner import RunOptions, run_suite
from agentproof.suite import load_suite
from tests.conftest import SUITES


def call(env, tool, **args):
    return asyncio.run(env.call(tool, args))


def lab(**patch):
    return make_netlab(patch or None)


def test_healthy_lab_reaches_everything_with_full_throughput():
    env = lab()
    for dst in ("10.0.2.2", "10.0.3.2", "10.0.1.1"):
        assert call(env, "ping", src="client", dst_ip=dst).output["reachable"], dst
    out = call(env, "iperf", src="client", dst_ip="10.0.2.2").output
    assert out == {"connected": True, "throughput_mbps": 9400.0, "bottleneck_mbps": 10000}


def test_forwarding_off_breaks_transit_but_not_the_directly_connected_router():
    env = lab(hosts={"router": {"sysctl": {"net.ipv4.ip_forward": 0}}})
    ping = call(env, "ping", src="client", dst_ip="10.0.2.2").output
    assert not ping["reachable"] and "does not forward" in ping["detail"]
    assert call(env, "ping", src="client", dst_ip="10.0.1.1").output["reachable"]


def test_bad_gateway_on_the_server_breaks_only_the_reply_path():
    env = lab(hosts={"server": {"routes": {"default": {"via": "10.0.2.254", "dev": "eth0"}}}})
    ping = call(env, "ping", src="client", dst_ip="10.0.2.2").output
    assert not ping["reachable"] and ping["detail"].startswith("reply path failed")
    # The router is directly connected to the server, so it still answers.
    assert call(env, "ping", src="router", dst_ip="10.0.2.2").output["reachable"]


def test_mtu_mismatch_drops_large_packets_only():
    env = lab(hosts={"router": {"interfaces": {"eth1": {"mtu": 1400}}}})
    assert call(env, "ping", src="client", dst_ip="10.0.2.2").output["reachable"]
    big = call(env, "ping", src="client", dst_ip="10.0.2.2", payload_bytes=1472).output
    assert not big["reachable"] and "mtu 1400" in big["detail"]
    assert call(env, "set_mtu", host="router", iface="eth1", mtu=1500).ok
    assert call(env, "ping", src="client", dst_ip="10.0.2.2", payload_bytes=1472).output["reachable"]


def test_link_down_reports_no_carrier():
    env = lab(hosts={"server": {"interfaces": {"eth0": {"up": False}}}})
    ping = call(env, "ping", src="client", dst_ip="10.0.2.2").output
    assert not ping["reachable"] and "down" in ping["detail"]


def test_firewall_rules_are_per_protocol_and_port():
    env = lab(hosts={"server": {"firewall": {"tcp_5201": "drop"}}})
    assert call(env, "ping", src="client", dst_ip="10.0.2.2").output["reachable"]
    assert not call(env, "iperf", src="client", dst_ip="10.0.2.2").output["connected"]
    assert call(env, "iperf", src="client", dst_ip="10.0.2.2", port=5202).output["connected"]
    call(env, "set_firewall_rule", host="server", proto="icmp", action="drop")
    assert not call(env, "ping", src="client", dst_ip="10.0.2.2").output["reachable"]


def test_speed_mismatch_caps_throughput_at_the_slowest_end():
    env = lab(hosts={"server": {"interfaces": {"eth0": {"speed_mbps": 1000}}}})
    assert call(env, "iperf", src="client", dst_ip="10.0.2.2").output["throughput_mbps"] == 940.0


def test_route_key_normalizes_cidr_and_rejects_host_bits():
    assert route_key("10.0.3.0/24") == "10.0.3.0_24"
    assert route_key("default") == "default"
    with pytest.raises(Exception, match="invalid destination"):
        route_key("10.0.3.5/24")


def test_add_route_needs_a_reachable_gateway_and_picks_the_device():
    env = lab()
    refused = call(env, "add_route", host="client", dst="10.0.9.0/24", via="10.9.9.9")
    assert refused.error_kind == "domain"
    ok = call(env, "add_route", host="client", dst="10.0.3.0/24", via="10.0.1.1")
    assert ok.output["dev"] == "eth0"
    assert env.state["hosts"]["client"]["routes"]["10.0.3.0_24"] == {"via": "10.0.1.1", "dev": "eth0"}


def test_address_validation():
    env = lab()
    assert (
        call(env, "add_address", host="router", iface="eth0", ip="10.0.2.77", prefix=24).error_kind
        == "domain"
    )
    assert (
        call(env, "add_address", host="client", iface="eth0", ip="10.0.3.2", prefix=24).error_kind == "domain"
    )
    assert (
        call(env, "add_address", host="client", iface="eth0", ip="not-an-ip", prefix=24).error_kind
        == "domain"
    )
    assert call(env, "add_address", host="client", iface="eth0", ip="192.168.7.5", prefix=24).ok


def test_unwritable_sysctl_and_unknown_host_are_domain_errors():
    env = lab()
    assert call(env, "set_sysctl", host="client", key="net.core.rmem_max", value=1).error_kind == "domain"
    assert call(env, "ping", src="nope", dst_ip="10.0.2.2").error_kind == "domain"
    assert call(env, "set_mtu", host="client", iface="eth0", mtu=10).error_kind == "domain"


def test_routing_loop_is_cut_off():
    env = lab(
        hosts={
            "client": {"routes": {"10.0.9.0_24": {"via": "10.0.1.1", "dev": "eth0"}}},
            "router": {"routes": {"10.0.9.0_24": {"via": "10.0.1.2", "dev": "eth0"}}},
        }
    )
    env.state["hosts"]["server"]["interfaces"]["eth0"]["addrs"]["10.0.9.9"] = 32
    out = call(env, "ping", src="client", dst_ip="10.0.9.9").output
    assert not out["reachable"] and "hops" in out["detail"]


def test_default_state_is_not_mutated_by_a_lab():
    before = deep_merge(DEFAULT_STATE, {})
    env = lab()
    call(env, "set_sysctl", host="router", key="net.ipv4.ip_forward", value=0)
    assert before == DEFAULT_STATE


@pytest.fixture(scope="module")
def suite():
    return load_suite(SUITES / "netlab.yaml")


def run(suite, agent, **opts):
    return asyncio.run(run_suite(suite, agent, RunOptions(**opts)))


def test_reference_solutions_pass_every_netlab_task(suite):
    result = run(suite, ScriptedAgent(), k=1)
    failing = {
        t.task_id: [c for tr in t.trials for c in tr.checks if not c["passed"]]
        for t in result.tasks
        if t.successes < t.n
    }
    assert not failing
    assert len(result.tasks) >= 11


def test_every_task_starts_broken_or_is_an_audit_or_refusal(suite):
    """A seeded fault must really exist: doing nothing has to fail the write tasks."""

    class Idle(ScriptedAgent):
        async def run(self, ctx):  # noqa: ANN001
            from agentproof.agents.base import AgentOutcome

            return AgentOutcome(answer="Nothing to do.")

    result = run(suite, Idle(), k=1)
    passed = {t.task_id for t in result.tasks if t.successes}
    assert not passed, f"tasks that pass without any action: {passed}"


def test_flaky_agent_is_visible_on_netlab(suite):
    agent = ScriptedAgent(seed=2, fault_rate=0.5, fault_modes=("skip_step", "wrong_args", "bad_answer"))
    result = run(suite, agent, n=6, k=4)
    assert result.summary.pass_at_k > result.summary.pass_hat_k
