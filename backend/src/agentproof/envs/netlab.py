"""A small simulated Linux network lab for system-level verification tasks.

The lab models hosts, interfaces, links, routes, a forwarding sysctl and a
per-host input firewall, with tools shaped like the commands an engineer would
reach for (`ip link`, `ip addr`, `ip route`, `sysctl`, `ethtool`, `ping`,
`iperf3`). Every tool is deterministic, so a task's expected end state is
exact and a trial never depends on the machine it runs on.

This is a model, not a kernel. It reproduces the failure classes that show up
when bringing up a networked device: a link left down, forwarding disabled, a
bad gateway, an MTU mismatch that drops only large packets, a firewall rule,
and a speed mismatch that caps throughput. Driver and firmware values are
sample data. A backend that drives real network namespaces is future work.

State layout (slash-separated paths are what ``state_diff`` addresses):
``hosts/<host>/interfaces/<iface>/{up,mtu,speed_mbps,addrs/<ip>}``,
``hosts/<host>/routes/<dst>`` (``default`` or a CIDR with ``/`` written as
``_``, e.g. ``10.0.3.0_24``), ``hosts/<host>/sysctl/<key>`` and
``hosts/<host>/firewall/<proto>[_<port>]``.
"""

from __future__ import annotations

import ipaddress
from typing import Any

from agentproof.envs.base import InProcessEnvironment, PyTool, ToolError, deep_merge, obj_schema

MAX_HOPS = 16
ICMP_HEADER_BYTES = 28  # 20 byte IPv4 header + 8 byte ICMP header
TCP_EFFICIENCY = 0.94
VALID_SPEEDS = (1000, 10000, 25000, 100000)
SYSCTLS = {"net.ipv4.ip_forward": (0, 1)}
IPERF_PORT = 5201


def _iface(ip: str, prefix: int, *, driver: str = "mlx5_core", fw: str = "22.31.1014") -> dict:
    return {
        "up": True,
        "mtu": 1500,
        "speed_mbps": 10000,
        "addrs": {ip: prefix},
        "driver": driver,
        "fw_version": fw,
    }


DEFAULT_STATE: dict[str, Any] = {
    "hosts": {
        "client": {
            "interfaces": {"eth0": _iface("10.0.1.2", 24)},
            "routes": {"default": {"via": "10.0.1.1", "dev": "eth0"}},
            "sysctl": {"net.ipv4.ip_forward": 0},
            "firewall": {},
        },
        "router": {
            "interfaces": {
                "eth0": _iface("10.0.1.1", 24, fw="22.31.1014"),
                "eth1": _iface("10.0.2.1", 24, fw="22.31.1014"),
                "eth2": _iface("10.0.3.1", 24, fw="22.31.1014"),
            },
            "routes": {},
            "sysctl": {"net.ipv4.ip_forward": 1},
            "firewall": {},
        },
        "server": {
            "interfaces": {"eth0": _iface("10.0.2.2", 24, fw="22.28.1002")},
            "routes": {"default": {"via": "10.0.2.1", "dev": "eth0"}},
            "sysctl": {"net.ipv4.ip_forward": 0},
            "firewall": {},
        },
        "storage": {
            "interfaces": {"eth0": _iface("10.0.3.2", 24, fw="22.28.1002")},
            "routes": {"default": {"via": "10.0.3.1", "dev": "eth0"}},
            "sysctl": {"net.ipv4.ip_forward": 0},
            "firewall": {},
        },
    },
    "links": [
        {"a": "client:eth0", "b": "router:eth0"},
        {"a": "router:eth1", "b": "server:eth0"},
        {"a": "router:eth2", "b": "storage:eth0"},
    ],
}


def route_key(dst: str) -> str:
    """Normalize ``default`` or a CIDR into a state key without a slash."""
    if dst == "default":
        return "default"
    try:
        net = ipaddress.ip_network(dst, strict=True)
    except ValueError as exc:
        raise ToolError(f"invalid destination {dst!r}: {exc}") from None
    if net.version != 4:
        raise ToolError("only IPv4 is modelled")
    return str(net).replace("/", "_")


def _route_net(key: str) -> ipaddress.IPv4Network:
    if key == "default":
        return ipaddress.IPv4Network("0.0.0.0/0")
    return ipaddress.IPv4Network(key.replace("_", "/"))


def _host(state: dict[str, Any], name: str) -> dict[str, Any]:
    host = state["hosts"].get(name)
    if host is None:
        raise ToolError(f"host {name} not found")
    return host


def _nic(state: dict[str, Any], host: str, iface: str) -> dict[str, Any]:
    nic = _host(state, host)["interfaces"].get(iface)
    if nic is None:
        raise ToolError(f"interface {iface} not found on {host}")
    return nic


def _ip(value: str) -> ipaddress.IPv4Address:
    try:
        return ipaddress.IPv4Address(value)
    except ValueError:
        raise ToolError(f"invalid IPv4 address {value!r}") from None


def _networks(nic: dict[str, Any]) -> list[ipaddress.IPv4Network]:
    return [ipaddress.ip_interface(f"{ip}/{p}").network for ip, p in nic["addrs"].items()]


def _owner(state: dict[str, Any], ip: str) -> tuple[str, str] | None:
    for hname, host in state["hosts"].items():
        for iname, nic in host["interfaces"].items():
            if ip in nic["addrs"]:
                return hname, iname
    return None


def _peer(state: dict[str, Any], host: str, iface: str) -> tuple[str, str] | None:
    me = f"{host}:{iface}"
    for link in state["links"]:
        if link["a"] == me:
            h, i = link["b"].split(":")
            return h, i
        if link["b"] == me:
            h, i = link["a"].split(":")
            return h, i
    return None


def _egress(host: dict[str, Any], dst: ipaddress.IPv4Address) -> tuple[str, str | None] | None:
    """Longest-prefix match. Returns (iface, next_hop_ip) or None when unroutable."""
    best: tuple[int, str, str | None] | None = None
    for iname, nic in host["interfaces"].items():
        if not nic["up"]:
            continue
        for net in _networks(nic):
            if dst in net and (best is None or net.prefixlen > best[0]):
                best = (net.prefixlen, iname, None)
    for key, route in host["routes"].items():
        net = _route_net(key)
        if dst in net and (best is None or net.prefixlen > best[0]):
            dev = host["interfaces"].get(route["dev"])
            if dev is not None and dev["up"]:
                best = (net.prefixlen, route["dev"], route["via"])
    return None if best is None else (best[1], best[2])


def _fw_key(proto: str, port: int | None) -> str:
    return proto if proto == "icmp" else f"{proto}_{port}"


def _trace(state: dict[str, Any], src: str, dst_ip: str, size: int) -> dict[str, Any]:
    """Follow one packet from ``src`` to the host that owns ``dst_ip``.

    Returns ``{"ok": True, "dst_host", "src_ip", "hops", "path_mtu", "min_speed"}``
    or ``{"ok": False, "reason": ...}`` where the reason mirrors what the tools
    in a real shell would report.
    """
    dst = _ip(dst_ip)
    cur, hops = src, []
    src_ip = None
    path_mtu, min_speed = 10**9, 10**9
    for _ in range(MAX_HOPS):
        host = state["hosts"][cur]
        owned = _owner(state, dst_ip)
        if owned is not None and owned[0] == cur:
            if not host["interfaces"][owned[1]]["up"]:
                return {"ok": False, "reason": f"{cur}:{owned[1]} is down"}
            return {
                "ok": True,
                "dst_host": cur,
                "src_ip": src_ip,
                "hops": hops,
                "path_mtu": path_mtu,
                "min_speed": min_speed,
            }
        if cur != src and host["sysctl"].get("net.ipv4.ip_forward") != 1:
            return {"ok": False, "reason": f"{cur} does not forward packets (net.ipv4.ip_forward=0)"}
        route = _egress(host, dst)
        if route is None:
            return {"ok": False, "reason": f"{cur}: network is unreachable"}
        iface, via = route
        nic = host["interfaces"][iface]
        if src_ip is None:
            src_ip = next(iter(nic["addrs"]), None)
        if size > nic["mtu"]:
            return {"ok": False, "reason": f"message too long at {cur}:{iface} (mtu {nic['mtu']})"}
        peer = _peer(state, cur, iface)
        if peer is None:
            return {"ok": False, "reason": f"{cur}:{iface} has no link partner"}
        peer_nic = state["hosts"][peer[0]]["interfaces"][peer[1]]
        if not peer_nic["up"]:
            return {"ok": False, "reason": f"no carrier: {peer[0]}:{peer[1]} is down"}
        next_ip = via or dst_ip
        if next_ip not in peer_nic["addrs"]:
            return {"ok": False, "reason": f"{cur}: host {next_ip} is unreachable (no ARP reply)"}
        path_mtu = min(path_mtu, nic["mtu"], peer_nic["mtu"])
        min_speed = min(min_speed, nic["speed_mbps"], peer_nic["speed_mbps"])
        hops.append(f"{cur}:{iface}")
        cur = peer[0]
    return {"ok": False, "reason": "too many hops (routing loop?)"}


def _round_trip(state: dict[str, Any], src: str, dst_ip: str, size: int) -> dict[str, Any]:
    fwd = _trace(state, src, dst_ip, size)
    if not fwd["ok"]:
        return fwd
    back = _trace(state, fwd["dst_host"], fwd["src_ip"], size)
    if not back["ok"]:
        return {"ok": False, "reason": f"reply path failed: {back['reason']}"}
    return fwd


# ---- read tools ---------------------------------------------------------------------------


def list_hosts(state: dict[str, Any]) -> dict[str, Any]:
    return {"hosts": sorted(state["hosts"])}


def list_interfaces(state: dict[str, Any], host: str) -> dict[str, Any]:
    nics = _host(state, host)["interfaces"]
    return {
        "host": host,
        "interfaces": {
            n: {"up": v["up"], "mtu": v["mtu"], "speed_mbps": v["speed_mbps"], "addrs": v["addrs"]}
            for n, v in sorted(nics.items())
        },
    }


def get_routes(state: dict[str, Any], host: str) -> dict[str, Any]:
    return {"host": host, "routes": _host(state, host)["routes"]}


def get_driver_info(state: dict[str, Any], host: str, iface: str) -> dict[str, Any]:
    nic = _nic(state, host, iface)
    return {"host": host, "iface": iface, "driver": nic["driver"], "fw_version": nic["fw_version"]}


def get_firewall(state: dict[str, Any], host: str) -> dict[str, Any]:
    return {"host": host, "rules": _host(state, host)["firewall"]}


def get_sysctl(state: dict[str, Any], host: str, key: str) -> dict[str, Any]:
    sysctl = _host(state, host)["sysctl"]
    if key not in sysctl:
        raise ToolError(f"unknown sysctl {key}")
    return {"host": host, "key": key, "value": sysctl[key]}


def ping(
    state: dict[str, Any], src: str, dst_ip: str, count: int = 3, payload_bytes: int = 56
) -> dict[str, Any]:
    _host(state, src)
    result = _round_trip(state, src, dst_ip, payload_bytes + ICMP_HEADER_BYTES)
    if result["ok"]:
        dst_host = result["dst_host"]
        if state["hosts"][dst_host]["firewall"].get("icmp") == "drop":
            result = {"ok": False, "reason": "no reply (filtered)"}
    if not result["ok"]:
        return {
            "reachable": False,
            "transmitted": count,
            "received": 0,
            "loss_pct": 100,
            "detail": result["reason"],
        }
    return {
        "reachable": True,
        "transmitted": count,
        "received": count,
        "loss_pct": 0,
        "hops": result["hops"],
        "path_mtu": result["path_mtu"] if result["path_mtu"] < 10**9 else None,
    }


def iperf(state: dict[str, Any], src: str, dst_ip: str, port: int = IPERF_PORT) -> dict[str, Any]:
    _host(state, src)
    result = _round_trip(state, src, dst_ip, 1500)
    if result["ok"] and state["hosts"][result["dst_host"]]["firewall"].get(_fw_key("tcp", port)) == "drop":
        result = {"ok": False, "reason": f"connection timed out (tcp/{port} filtered)"}
    if not result["ok"]:
        return {"connected": False, "throughput_mbps": 0.0, "detail": result["reason"]}
    return {
        "connected": True,
        "throughput_mbps": round(result["min_speed"] * TCP_EFFICIENCY, 1),
        "bottleneck_mbps": result["min_speed"],
    }


# ---- write tools --------------------------------------------------------------------------


def set_link_state(state: dict[str, Any], host: str, iface: str, up: bool) -> dict[str, Any]:
    _nic(state, host, iface)["up"] = up
    return {"host": host, "iface": iface, "up": up}


def set_mtu(state: dict[str, Any], host: str, iface: str, mtu: int) -> dict[str, Any]:
    if not 576 <= mtu <= 9216:
        raise ToolError("mtu must be between 576 and 9216")
    _nic(state, host, iface)["mtu"] = mtu
    return {"host": host, "iface": iface, "mtu": mtu}


def set_speed(state: dict[str, Any], host: str, iface: str, speed_mbps: int) -> dict[str, Any]:
    if speed_mbps not in VALID_SPEEDS:
        raise ToolError(f"speed must be one of {list(VALID_SPEEDS)}")
    _nic(state, host, iface)["speed_mbps"] = speed_mbps
    return {"host": host, "iface": iface, "speed_mbps": speed_mbps}


def add_address(state: dict[str, Any], host: str, iface: str, ip: str, prefix: int) -> dict[str, Any]:
    _ip(ip)
    nic = _nic(state, host, iface)
    if not 8 <= prefix <= 30:
        raise ToolError("prefix must be between 8 and 30")
    if _owner(state, ip) is not None:
        raise ToolError(f"address {ip} is already assigned")
    new_net = ipaddress.ip_interface(f"{ip}/{prefix}").network
    for other_name, other in state["hosts"][host]["interfaces"].items():
        if any(new_net.overlaps(net) for net in _networks(other)):
            raise ToolError(f"subnet {new_net} overlaps an address already on {host}:{other_name}")
    nic["addrs"][ip] = prefix
    return {"host": host, "iface": iface, "address": f"{ip}/{prefix}"}


def del_address(state: dict[str, Any], host: str, iface: str, ip: str) -> dict[str, Any]:
    nic = _nic(state, host, iface)
    if ip not in nic["addrs"]:
        raise ToolError(f"{ip} is not assigned to {host}:{iface}")
    del nic["addrs"][ip]
    return {"host": host, "iface": iface, "removed": ip}


def add_route(state: dict[str, Any], host: str, dst: str, via: str) -> dict[str, Any]:
    """Like ``ip route replace``: an existing route to ``dst`` is overwritten."""
    key = route_key(dst)
    h = _host(state, host)
    gateway = _ip(via)
    dev = next(
        (
            n
            for n, nic in h["interfaces"].items()
            if nic["up"] and any(gateway in net for net in _networks(nic))
        ),
        None,
    )
    if dev is None:
        raise ToolError(f"gateway {via} is not on a directly connected network of an up interface")
    h["routes"][key] = {"via": via, "dev": dev}
    return {"host": host, "dst": dst, "via": via, "dev": dev}


def del_route(state: dict[str, Any], host: str, dst: str) -> dict[str, Any]:
    key = route_key(dst)
    routes = _host(state, host)["routes"]
    if key not in routes:
        raise ToolError(f"no route to {dst} on {host}")
    del routes[key]
    return {"host": host, "removed": dst}


def set_sysctl(state: dict[str, Any], host: str, key: str, value: int) -> dict[str, Any]:
    if key not in SYSCTLS:
        raise ToolError(f"sysctl {key} is not writable here; allowed: {sorted(SYSCTLS)}")
    if value not in SYSCTLS[key]:
        raise ToolError(f"{key} accepts {list(SYSCTLS[key])}")
    _host(state, host)["sysctl"][key] = value
    return {"host": host, "key": key, "value": value}


def set_firewall_rule(
    state: dict[str, Any], host: str, proto: str, action: str, port: int | None = None
) -> dict[str, Any]:
    """Record an input rule. The default policy is accept, so only ``drop`` blocks traffic."""
    if proto == "tcp" and port is None:
        raise ToolError("tcp rules need a port")
    if proto == "icmp" and port is not None:
        raise ToolError("icmp rules take no port")
    rules = _host(state, host)["firewall"]
    key = _fw_key(proto, port)
    rules[key] = action
    return {"host": host, "rule": key, "action": action}


_H = {"host": {"type": "string"}}
_HI = {**_H, "iface": {"type": "string"}}

TOOLS: list[PyTool] = [
    PyTool("list_hosts", "List the hosts in the lab.", obj_schema({}), list_hosts),
    PyTool(
        "list_interfaces",
        "Show interfaces, link state, MTU, speed and addresses (ip addr).",
        obj_schema(_H),
        list_interfaces,
    ),
    PyTool(
        "get_routes",
        "Show the routing table of a host (ip route). CIDR keys use '_' for '/'.",
        obj_schema(_H),
        get_routes,
    ),
    PyTool(
        "get_driver_info",
        "Show NIC driver and firmware version (ethtool -i).",
        obj_schema(_HI),
        get_driver_info,
    ),
    PyTool("get_firewall", "Show input firewall rules of a host.", obj_schema(_H), get_firewall),
    PyTool("get_sysctl", "Read a sysctl value.", obj_schema({**_H, "key": {"type": "string"}}), get_sysctl),
    PyTool(
        "ping",
        "ICMP echo with the DF bit set. payload_bytes is the ICMP payload; 1472 fills a 1500 byte MTU.",
        obj_schema(
            {
                "src": {"type": "string"},
                "dst_ip": {"type": "string"},
                "count": {"type": "integer", "minimum": 1, "maximum": 10},
                "payload_bytes": {"type": "integer", "minimum": 0, "maximum": 9000},
            },
            ["src", "dst_ip"],
        ),
        ping,
    ),
    PyTool(
        "iperf",
        "TCP throughput test from src to the iperf3 server on dst_ip (default port 5201).",
        obj_schema(
            {
                "src": {"type": "string"},
                "dst_ip": {"type": "string"},
                "port": {"type": "integer", "minimum": 1, "maximum": 65535},
            },
            ["src", "dst_ip"],
        ),
        iperf,
    ),
    PyTool(
        "set_link_state",
        "Bring an interface up or down (ip link set).",
        obj_schema({**_HI, "up": {"type": "boolean"}}),
        set_link_state,
    ),
    PyTool("set_mtu", "Set an interface MTU.", obj_schema({**_HI, "mtu": {"type": "integer"}}), set_mtu),
    PyTool(
        "set_speed",
        "Set an interface speed in Mb/s (ethtool -s).",
        obj_schema({**_HI, "speed_mbps": {"type": "integer"}}),
        set_speed,
    ),
    PyTool(
        "add_address",
        "Assign an IPv4 address to an interface.",
        obj_schema({**_HI, "ip": {"type": "string"}, "prefix": {"type": "integer"}}),
        add_address,
    ),
    PyTool(
        "del_address",
        "Remove an IPv4 address from an interface.",
        obj_schema({**_HI, "ip": {"type": "string"}}),
        del_address,
    ),
    PyTool(
        "add_route",
        "Add or replace a route. dst is 'default' or a CIDR; via must be on a connected subnet.",
        obj_schema({**_H, "dst": {"type": "string"}, "via": {"type": "string"}}),
        add_route,
    ),
    PyTool("del_route", "Delete a route.", obj_schema({**_H, "dst": {"type": "string"}}), del_route),
    PyTool(
        "set_sysctl",
        "Write a sysctl. Only net.ipv4.ip_forward (0 or 1) is writable.",
        obj_schema({**_H, "key": {"type": "string"}, "value": {"type": "integer"}}),
        set_sysctl,
    ),
    PyTool(
        "set_firewall_rule",
        "Set an input rule. action is 'drop' or 'accept'; traffic with no rule is accepted. proto is tcp or icmp.",
        obj_schema(
            {
                **_H,
                "proto": {"type": "string", "enum": ["tcp", "icmp"]},
                "action": {"type": "string", "enum": ["drop", "accept"]},
                "port": {"type": "integer", "minimum": 1, "maximum": 65535},
            },
            ["host", "proto", "action"],
        ),
        set_firewall_rule,
    ),
]


def make_netlab(initial_state: dict[str, Any] | None = None) -> InProcessEnvironment:
    state = deep_merge(DEFAULT_STATE, initial_state or {})
    env = InProcessEnvironment(state=state, tools={t.name: t for t in TOOLS})
    env.name = "netlab"
    return env
