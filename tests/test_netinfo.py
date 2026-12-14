# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The network (netinfo.py and the service): the addresses players connect to, the computer's
traffic, and a Java server's traffic counted on its connections."""
import os
import socket
import sys
import tempfile
import time
import unittest

os.environ.setdefault("MCSM_USER_SERVICE", "1")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import netinfo as N  # noqa: E402

IF_INET6 = """\
00000000000000000000000000000001 01 80 10 80       lo
fe800000000000001111111111111111 02 40 20 80   enp0s31f6
fd001234000000000000000000000001 02 40 00 00   enp0s31f6
20010db8000000000000000000000099 02 40 00 01   enp0s31f6
20010db8000000000000000000000042 02 40 00 00   enp0s31f6
"""

NET_DEV = """\
Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
    lo: 5000      10    0    0    0     0          0         0     5000      10    0    0    0     0       0          0
enp0s31f6: 1000   10    0    0    0     0          0         0     300       5    0    0    0     0       0          0
 wlan0: 200       2    0    0    0     0          0         0     100       1    0    0    0     0       0          0
docker0: 9999     9    0    0    0     0          0         0     9999      9    0    0    0     0       0          0
"""


def write(text):
    f = tempfile.NamedTemporaryFile("w", delete=False, suffix=".txt")
    f.write(text)
    f.close()
    return f.name


class Addresses(unittest.TestCase):
    def test_ipv6(self):
        path = write(IF_INET6)
        self.addCleanup(os.unlink, path)
        self.assertEqual(N.ipv6_global(path), "2001:db8::42",
                         "not loopback, link-local or a temporary address")
        path2 = write("\n".join(IF_INET6.splitlines()[:3]))
        self.addCleanup(os.unlink, path2)
        self.assertEqual(N.ipv6_global(path2), "fd00:1234::1", "a local-only one if that's all there is")
        self.assertIsNone(N.ipv6_global("/nonexistent"))

    def test_ports(self):
        self.assertEqual(N.ports("java", {}), [("TCP", 25565, "IPv4 and IPv6")])
        self.assertEqual(N.ports("java", {"server-port": "25570"})[0][1], 25570)
        self.assertEqual(N.ports("java", {"server-port": "lots"})[0][1], 25565)
        self.assertEqual(N.ports("bedrock", {"server-port": "19140"}),
                         [("UDP", 19140, "IPv4"), ("UDP", 19133, "IPv6")])

    def test_bound_address(self):
        a = N.addresses("java", {"server-ip": "10.0.0.7"})
        self.assertEqual((a["lan"], a["bound"]), ("10.0.0.7", "10.0.0.7"))
        a = N.addresses("java", {"server-ip": "0.0.0.0"})
        self.assertEqual(a["bound"], "", "0.0.0.0 means every address")

    def test_public_ip_checked(self):
        class Answer:
            def __init__(self, body):
                self.body = body

            def read(self, n):
                return self.body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False
        real = N.urllib.request.urlopen
        self.addCleanup(setattr, N.urllib.request, "urlopen", real)
        N.urllib.request.urlopen = lambda req, timeout: Answer(b"203.0.113.9\n")
        self.assertEqual(N.public_ip(), "203.0.113.9")
        N.urllib.request.urlopen = lambda req, timeout: Answer(b"<html>oops</html>")
        with self.assertRaises(OSError):
            N.public_ip()

    def test_rate_text(self):
        self.assertEqual(N.fmt_rate(None), "—")
        self.assertEqual(N.fmt_rate(999), "999 B/s")
        self.assertEqual(N.fmt_rate(12800), "12.5 KiB/s")
        self.assertEqual(N.fmt_rate(256000), "250 KiB/s")
        self.assertEqual(N.fmt_rate(2.5 * 1048576), "2.5 MiB/s")


class Traffic(unittest.TestCase):
    def test_computer(self):
        path = write(NET_DEV)
        self.addCleanup(os.unlink, path)
        cards = {"enp0s31f6", "wlan0"}
        self.assertEqual(N.computer_traffic(path, lambda n: n in cards), (1200, 400),
                         "network cards only: not the loopback or docker")
        self.assertEqual(N.computer_traffic(path, lambda n: False), (1200, 400),
                         "no cards found (a virtual machine): all but loopback and virtual ones")
        self.assertIsNone(N.computer_traffic("/nonexistent"))

    def test_counter_keeps_closed_connections(self):
        reads = [
            [(25565, 1, 100, 1000), (25565, 2, 10, 50), (8080, 3, 9999, 9999)],
            [(25565, 1, 300, 1500)],                         # 2 closed
            [(25565, 1, 300, 1500), (25565, 4, 20, 30)],     # a new one
        ]
        counter = N.TcpCounter(lambda: reads.pop(0))
        self.assertEqual(counter.sample({25565}), {25565: (1050, 110)}, "(received, sent)")
        self.assertEqual(counter.sample({25565}), {25565: (1550, 310)}, "a closed connection still counts")
        self.assertEqual(counter.sample({25565, 25570}), {25565: (1580, 330), 25570: (0, 0)})

    def test_rate(self):
        r = N.Rate()
        self.assertIsNone(r.update(10, 100, 50))
        self.assertEqual(r.update(12, 300, 50), (100.0, 0.0))
        self.assertIsNone(r.update(14, 0, 0), "counters went back: start again")
        self.assertEqual(r.update(15, 10, 20), (10.0, 20.0))

    def test_real_connection(self):
        """A connection on this computer: the kernel's counts reach the counter."""
        try:
            N._dump(socket.AF_INET)
        except OSError as e:
            self.skipTest(f"no sock_diag here: {e}")
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        cli = socket.create_connection(("127.0.0.1", port))
        conn, _ = srv.accept()
        for s in (srv, cli, conn):
            self.addCleanup(s.close)
        counter = N.TcpCounter()
        counter.sample({port})
        cli.sendall(b"x" * 5000)
        got = b""
        while len(got) < 5000:
            got += conn.recv(65536)
        conn.sendall(b"y" * 700)
        cli.recv(65536)
        time.sleep(0.05)
        received, sent = counter.sample({port})[port]
        self.assertEqual((received, sent), (5000, 700), "the server side's port: in and out")


class Service(unittest.TestCase):
    """The service's per-server numbers and actions."""

    def setUp(self):
        import actions
        self.A = actions
        host = actions.Host.__new__(actions.Host)
        host._srv_rate, host._srv_base, host._public = {}, {}, None
        self.host = host

    def fake(self, kind, pid=1, port="25565"):
        proc = type("P", (), {"pid": pid})() if pid else None
        return type("C", (), {"is_java": kind == "java", "proc": proc, "port": lambda self: port,
                              "cfg": {"type": kind}, "props": type("Pr", (), {"values": {}})()})()

    def test_server_traffic_since_start(self):
        c = self.fake("java")
        self.assertEqual(self.host._server_net("a", c, 10, {25565: (5000, 2000)}), (None, None, 0, 0),
                         "counted from when it started; no rate yet")
        self.assertEqual(self.host._server_net("a", c, 12, {25565: (5200, 2100)}), (100.0, 50.0, 200, 100))
        c.proc = type("P", (), {"pid": 2})()
        self.assertEqual(self.host._server_net("a", c, 14, {25565: (5300, 2100)}), (None, None, 0, 0),
                         "a restart starts again")
        self.assertIsNone(self.host._server_net("b", self.fake("bedrock", port="19132"), 14, {}),
                          "Bedrock: not measured")
        self.assertIsNone(self.host._server_net("c", self.fake("java", pid=None), 14, {}), "not running")

    def test_public_ip_remembered(self):
        self.host._public = (time.monotonic(), "203.0.113.9")
        ctx = type("Ctx", (), {"session": self.A.owner_session()})()
        self.assertEqual(self.A.ACTIONS["net.public_ip"].fn(self.host, None, {}, ctx), {"ip": "203.0.113.9"})
        self.assertEqual(self.A.ACTIONS["net.public_ip"].perm, "view")

    def test_addresses_action(self):
        ctx = type("Ctx", (), {"session": self.A.Session("friend", {"view"})})()
        a = self.A.ACTIONS["server.addresses"].fn(self.host, self.fake("bedrock"), {}, ctx)
        self.assertEqual(a["ports"], [["UDP", 19132, "IPv4"], ["UDP", 19133, "IPv6"]])
        self.assertEqual(self.A.ACTIONS["server.addresses"].perm, "view")


if __name__ == "__main__":
    unittest.main()
