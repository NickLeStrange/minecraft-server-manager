# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The network: this computer's addresses (for players to connect to), and how much it and each
Java server send and receive.

  * The computer's traffic is read from /proc/net/dev, adding up its network cards (Wi-Fi,
    Ethernet), not the loopback or virtual interfaces (containers, VPN tunnels), whose traffic
    would otherwise be counted twice.
  * A Java server's traffic is the bytes sent and received on its game connections (TCP), as the
    kernel counts them for each connection (sock_diag netlink, the same as "ss -ti"). That needs
    no special rights, because the server runs as the same user as the service. Connections
    are sampled every few seconds, so the last bytes of a very short one (a server-list ping)
    may be missed.
  * Bedrock servers use UDP, for which the kernel keeps no count per connection: their traffic
    can't be measured without root, so it isn't.

The public (internet) address is only looked up when someone asks for it (public_ip), from
api.ipify.org. Nothing here imports the rest of the app, so it can be tested alone.
"""

import ipaddress
import os
import re
import socket
import struct
import urllib.request

PUBLIC_IP_URL = "https://api.ipify.org"
# Interfaces never counted, even if they look like hardware.
_SKIP = re.compile(r"^(lo|docker\d*|veth|br-|virbr|vnet|tun|tap|wg|tailscale|zt|lxc|lxd|cni|flannel)")


# --------------------------------------------------------------------------
# Addresses
# --------------------------------------------------------------------------

def lan_ip():
    """This computer's address on the local network (IPv4; no traffic is sent), or None."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            ip = s.getsockname()[0]
        return None if ip.startswith("127.") else ip
    except OSError:
        return None


def ipv6_global(path="/proc/net/if_inet6"):
    """The computer's global IPv6 address, or None: a lasting one rather than a temporary
    (privacy) one, and a public one (2000::/3) rather than a local-only one (fd00::/8)."""
    found = []
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    for line in lines:
        parts = line.split()
        if len(parts) < 6 or parts[5] == "lo" or parts[3] != "00":     # scope 00: global
            continue
        try:
            addr = ipaddress.IPv6Address(bytes.fromhex(parts[0]))
            flags = int(parts[4], 16)
        except ValueError:
            continue
        if flags & (0x01 | 0x20 | 0x40):        # temporary, deprecated, tentative
            continue
        found.append((not addr.is_global, str(addr)))
    return min(found)[1] if found else None


def host_name():
    """The name other devices can use for this computer ("name.local"), or None if this
    computer doesn't announce one (Avahi isn't running)."""
    name = socket.gethostname().split(".")[0]
    if not name or not os.path.exists("/run/avahi-daemon/socket"):
        return None
    return name + ".local"


def public_ip(timeout=6):
    """This network's public IPv4 address, from api.ipify.org (raises OSError if it can't be
    found)."""
    req = urllib.request.Request(PUBLIC_IP_URL, headers={"User-Agent": "server-manager"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        text = r.read(64).decode("ascii", "replace").strip()
    try:
        return str(ipaddress.IPv4Address(text))
    except ValueError:
        raise OSError("the answer wasn't an address")


def _port(props, key, default):
    """A port number from server.properties."""
    try:
        p = int(str(props.get(key) or default).strip())
    except ValueError:
        return default
    return p if 0 < p < 65536 else default


def ports(edition, props):
    """The server's game ports: [(protocol, port, what)]."""
    if edition == "java":
        return [("TCP", _port(props, "server-port", 25565), "IPv4 and IPv6")]
    return [("UDP", _port(props, "server-port", 19132), "IPv4"),
            ("UDP", _port(props, "server-portv6", 19133), "IPv6")]


def addresses(edition, props):
    """How players connect to a server: {"lan", "host", "ipv6", "bound", "ports"}. "bound" is the
    address the server is limited to by server-ip (the LAN address is then that one)."""
    bound = (props.get("server-ip") or "").strip()
    if bound in ("0.0.0.0", "::"):
        bound = ""
    return {"lan": bound or lan_ip(), "host": host_name(), "ipv6": ipv6_global(), "bound": bound,
            "ports": [list(p) for p in ports(edition, props)]}


# --------------------------------------------------------------------------
# The computer's traffic
# --------------------------------------------------------------------------

def _is_card(name, sysfs="/sys/class/net"):
    """True for a network card (it has a device behind it), not a virtual interface."""
    return not _SKIP.match(name) and os.path.exists(os.path.join(sysfs, name, "device"))


def computer_traffic(path="/proc/net/dev", is_card=_is_card):
    """Bytes the computer has received and sent through its network cards since it started:
    (received, sent), or None if it can't be read. If no interface looks like a card (some
    virtual machines), every one but the loopback counts."""
    try:
        with open(path) as f:
            lines = f.read().splitlines()[2:]
    except OSError:
        return None
    rows = []
    for line in lines:
        name, _, rest = line.partition(":")
        name, nums = name.strip(), rest.split()
        if len(nums) >= 9 and name != "lo":
            rows.append((name, int(nums[0]), int(nums[8])))
    cards = [r for r in rows if is_card(r[0])] or [r for r in rows if not _SKIP.match(r[0])]
    return sum(r[1] for r in cards), sum(r[2] for r in cards)


# --------------------------------------------------------------------------
# A Java server's traffic (its TCP connections)
# --------------------------------------------------------------------------

NETLINK_SOCK_DIAG = 4
SOCK_DIAG_BY_FAMILY = 20
INET_DIAG_INFO = 2
TCP_LISTEN = 10
_NOT_LISTENING = 0x1FFE & ~(1 << TCP_LISTEN)     # every TCP state but LISTEN


def _dump(family):
    """The TCP connections of one address family: [(local port, cookie, sent, received)]. Only
    connections of this user carry the counts; others are left out."""
    out = []
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, NETLINK_SOCK_DIAG) as s:
        s.settimeout(2)
        req = struct.pack("=BBBxI", family, socket.IPPROTO_TCP, 1 << (INET_DIAG_INFO - 1), _NOT_LISTENING)
        req += b"\0" * 48
        s.sendto(struct.pack("=LHHLL", 16 + len(req), SOCK_DIAG_BY_FAMILY, 0x1 | 0x300, 1, 0) + req, (0, 0))
        while True:
            data = s.recv(1 << 16)
            off = 0
            while off + 16 <= len(data):
                length, kind = struct.unpack_from("=LH", data, off)
                if kind == 3:                     # NLMSG_DONE
                    return out
                if kind == 2 or length < 16:      # NLMSG_ERROR
                    raise OSError("the kernel refused the connection list")
                body, end = off + 16, off + length
                if end - body >= 72:
                    sport, = struct.unpack_from(">H", data, body + 4)
                    cookie, = struct.unpack_from("=Q", data, body + 44)
                    a = body + 72
                    while a + 4 <= end:
                        rlen, rtype = struct.unpack_from("=HH", data, a)
                        if rlen < 4:
                            break
                        if rtype == INET_DIAG_INFO and rlen - 4 >= 136:
                            # struct tcp_info: tcpi_bytes_acked at 120, tcpi_bytes_received at 128
                            sent, received = struct.unpack_from("=QQ", data, a + 4 + 120)
                            out.append((sport, cookie, sent, received))
                        a += (rlen + 3) & ~3
                off += (length + 3) & ~3


def tcp_connections():
    """Every TCP connection of this user: [(local port, cookie, sent, received)]."""
    out = []
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            out += _dump(family)
        except OSError:
            pass
    return out


class TcpCounter:
    """Adds up the bytes sent and received on each local port, connection by connection, so
    connections that have closed still count. sample() is called every few seconds."""

    def __init__(self, read=tcp_connections):
        """read: gives the connections (changed by tests)."""
        self.read = read
        self.seen = {}        # cookie -> (port, sent, received) when last seen
        self.totals = {}      # port -> [received, sent]

    def sample(self, ports):
        """Count the connections on these local ports. Returns {port: (received, sent)} in all."""
        ports = set(ports)
        now = {}
        for port, cookie, sent, received in self.read():
            if port not in ports:
                continue
            now[cookie] = (port, sent, received)
            _p, s0, r0 = self.seen.get(cookie, (port, 0, 0))
            t = self.totals.setdefault(port, [0, 0])
            t[0] += max(0, received - r0)
            t[1] += max(0, sent - s0)
        self.seen = now
        return {p: tuple(self.totals.get(p, (0, 0))) for p in ports}


class Rate:
    """Bytes per second from running totals."""

    def __init__(self):
        """Nothing measured yet."""
        self.last = None      # (time, received, sent)

    def update(self, t, received, sent):
        """New totals at time t. Returns (received per second, sent per second), or None the
        first time (or when the totals went back, such as after a restart)."""
        last, self.last = self.last, (t, received, sent)
        if not last or t <= last[0] or received < last[1] or sent < last[2]:
            return None
        dt = t - last[0]
        return (received - last[1]) / dt, (sent - last[2]) / dt


def fmt_rate(bps):
    """Bytes per second as text, in the units the app shows sizes in: "12.5 KiB/s"."""
    if bps is None:
        return "—"
    for unit in ("B/s", "KiB/s", "MiB/s", "GiB/s"):
        if bps < 1024 or unit == "GiB/s":
            return f"{bps:.0f} {unit}" if unit == "B/s" or bps >= 100 else f"{bps:.1f} {unit}"
        bps /= 1024
