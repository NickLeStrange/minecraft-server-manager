# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""Installing Caddy on systems without apt: which of Caddy's RPM builds fits (Fedora, RHEL and
its rebuilds, openSUSE Tumbleweed), the steps taken (the signing key checked, then the package
checked to have come from Caddy's repository), removing it again, and firewalld and SELinux."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("MCSM_USER_SERVICE", "1")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import system  # noqa: E402

RELEASES = {
    "fedora": {"ID": "fedora", "VERSION_ID": "44", "PLATFORM_ID": "platform:f44", "NAME": "Fedora Linux"},
    "rhel": {"ID": "rhel", "ID_LIKE": "fedora", "VERSION_ID": "9.6", "PLATFORM_ID": "platform:el9"},
    "rocky": {"ID": "rocky", "ID_LIKE": "rhel centos fedora", "VERSION_ID": "10.0", "PLATFORM_ID": "platform:el10"},
    "alma": {"ID": "almalinux", "ID_LIKE": "rhel centos fedora", "VERSION_ID": "8.10", "PLATFORM_ID": "platform:el8"},
    "stream": {"ID": "centos", "ID_LIKE": "rhel fedora", "VERSION_ID": "9"},
    "oracle": {"ID": "ol", "ID_LIKE": "fedora", "VERSION_ID": "9.5", "PLATFORM_ID": "platform:el9"},
    "nobara": {"ID": "nobara", "ID_LIKE": "fedora", "VERSION_ID": "43"},
    "tumbleweed": {"ID": "opensuse-tumbleweed", "ID_LIKE": "opensuse suse", "VERSION_ID": "20261201"},
    "leap": {"ID": "opensuse-leap", "ID_LIKE": "suse opensuse", "VERSION_ID": "16.0",
             "PRETTY_NAME": "openSUSE Leap 16.0"},
    "arch": {"ID": "arch", "PRETTY_NAME": "Arch Linux"},
}


def which(*tools):
    return lambda name: f"/usr/bin/{name}" if name in tools else None


class Source(unittest.TestCase):
    def source(self, name, tools=("dnf", "zypper"), arch="x86_64"):
        with mock.patch.object(system.shutil, "which", side_effect=which(*tools)), \
                mock.patch.object(system.os.path, "exists", return_value=False):
            return system.caddy_source(RELEASES[name], arch)

    def test_builds(self):
        self.assertEqual(self.source("fedora"), ("dnf", "fedora-44-x86_64"))
        self.assertEqual(self.source("rhel"), ("dnf", "epel-9-x86_64"))
        self.assertEqual(self.source("rocky", arch="aarch64"), ("dnf", "epel-10-aarch64"))
        self.assertEqual(self.source("alma"), ("dnf", "epel-8-x86_64"))
        self.assertEqual(self.source("stream"), ("dnf", "epel-9-x86_64"))
        self.assertEqual(self.source("oracle"), ("dnf", "epel-9-x86_64"))
        self.assertEqual(self.source("nobara"), ("dnf", "fedora-43-x86_64"))
        self.assertEqual(self.source("tumbleweed"), ("zypper", "opensuse-tumbleweed-x86_64"))

    def test_apt_comes_first(self):
        self.assertEqual(self.source("fedora", tools=("apt-get", "dnf")), ("apt", None))

    def test_not_automatic(self):
        for name in ("leap", "arch"):
            tool, why = self.source(name)
            self.assertIsNone(tool)
            self.assertIn(RELEASES[name]["PRETTY_NAME"], why)
        tool, why = self.source("fedora", tools=())
        self.assertIsNone(tool)
        self.assertIn("dnf", why)
        tool, why = self.source("fedora", arch="riscv64")
        self.assertIsNone(tool)
        with mock.patch.object(system.shutil, "which", side_effect=which("dnf")), \
                mock.patch.object(system.os.path, "exists", side_effect=lambda p: p == "/run/ostree-booted"):
            self.assertIsNone(system.caddy_source(RELEASES["fedora"], "x86_64")[0])

    def test_os_release_read(self):
        rel = system.os_release()
        self.assertIsInstance(rel, dict)
        if os.path.exists("/etc/os-release"):
            self.assertIn("ID", rel)


class RpmInstall(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp(prefix="mcsm-caddy-")
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        self.d = d
        repos = {"dnf": d + "/yum.repos.d/caddy-copr.repo", "zypper": d + "/zypp/caddy-copr.repo"}
        for p in (mock.patch.object(system, "CADDY_RPM_KEY", d + "/pki/RPM-GPG-KEY-caddy-copr"),
                  mock.patch.object(system, "CADDY_RPM_REPOS", repos),
                  mock.patch.object(system, "CADDY_LIST", d + "/caddy-stable.list"),
                  mock.patch.object(system, "CADDY_KEYRING", d + "/keyring.gpg"),
                  mock.patch.object(system, "CADDY_PIN", d + "/pin"),
                  mock.patch.object(system, "say"),
                  mock.patch.object(system, "fetch", return_value=b""),
                  mock.patch.object(system, "checked_key", return_value=b"KEY"),
                  mock.patch.object(system.shutil, "which", side_effect=which("gpg", "dnf", "zypper", "rpm"))):
            p.start()
            self.addCleanup(p.stop)
        self.calls = []

    def install(self, tool, vendor=system.CADDY_RPM_VENDOR):
        def run(cmd, check=True, **kw):
            self.calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        query = subprocess.CompletedProcess([], 0, f"{vendor}\n2.11.9", "")
        with mock.patch.object(system, "run", side_effect=run), \
                mock.patch.object(system.subprocess, "run", return_value=query):
            build = "fedora-44-x86_64" if tool == "dnf" else "opensuse-tumbleweed-x86_64"
            system.install_caddy_rpm(tool, build)

    def test_dnf(self):
        self.install("dnf")
        repo = system.CADDY_RPM_REPOS["dnf"]
        with open(repo) as f:
            text = f.read()
        self.assertIn(f"baseurl={system.CADDY_RPM_BASE}fedora-44-x86_64/", text)
        self.assertIn("gpgcheck=1", text)
        self.assertIn(f"gpgkey=file://{system.CADDY_RPM_KEY}", text)
        self.assertIn("priority=10", text)
        with open(system.CADDY_RPM_KEY, "rb") as f:
            self.assertEqual(f.read(), b"KEY")
        self.assertEqual(self.calls, [["rpm", "--import", system.CADDY_RPM_KEY], ["dnf", "install", "-y", "caddy"]])

    def test_zypper(self):
        self.install("zypper")
        self.assertTrue(os.path.exists(system.CADDY_RPM_REPOS["zypper"]))
        self.assertEqual(self.calls[1:], [["zypper", "--non-interactive", "refresh", system.CADDY_RPM_REPO_ID],
                                          ["zypper", "--non-interactive", "install", "caddy"]])

    def test_wrong_vendor_takes_the_repository_away(self):
        with self.assertRaises(system.Fail):
            self.install("dnf", vendor="Fedora Project")
        self.assertFalse(os.path.exists(system.CADDY_RPM_REPOS["dnf"]))
        self.assertFalse(os.path.exists(system.CADDY_RPM_KEY))

    def test_no_build_for_this_system(self):
        with mock.patch.object(system, "fetch", side_effect=OSError("HTTP Error 404")):
            with self.assertRaises(system.Fail):
                self.install("dnf")
        self.assertFalse(os.path.exists(system.CADDY_RPM_REPOS["dnf"]))

    def test_remove(self):
        self.install("dnf")
        self.calls.clear()
        with mock.patch.object(system, "run", side_effect=lambda cmd, **k: self.calls.append(cmd) or
                               subprocess.CompletedProcess(cmd, 0, "", "")), \
                mock.patch.object(system, "CADDYFILE", self.d + "/Caddyfile"):
            system.remove_caddy()
        self.assertIn(["dnf", "remove", "-y", "caddy"], self.calls)
        self.assertFalse(os.path.exists(system.CADDY_RPM_REPOS["dnf"]))
        self.assertFalse(os.path.exists(system.CADDY_RPM_KEY))

    def test_ours(self):
        with mock.patch.object(system, "CADDYFILE", self.d + "/Caddyfile"):
            self.assertFalse(system.caddy_ours())
            self.install("zypper")
            self.assertTrue(system.caddy_ours())


class Firewalld(unittest.TestCase):
    def calls(self, allow, running=True):
        calls = []
        state = subprocess.CompletedProcess([], 0 if running else 252, "running\n", "")
        with mock.patch.object(system.shutil, "which", side_effect=which("firewall-cmd")), \
                mock.patch.object(system.subprocess, "run", return_value=state), \
                mock.patch.object(system, "run", side_effect=lambda cmd, **k: calls.append(cmd)):
            system.firewall(8443, allow=allow)
        return calls

    def test_rules_for_now_and_after_restart(self):
        added = self.calls(True)
        self.assertEqual(len(added), 2 * len(system.PRIVATE_NETS))
        for net in system.PRIVATE_NETS:
            rule = f'rule family="ipv4" source address="{net}" port port="8443" protocol="tcp" accept'
            self.assertIn(["firewall-cmd", "--add-rich-rule=" + rule], added)
            self.assertIn(["firewall-cmd", "--permanent", "--add-rich-rule=" + rule], added)
        removed = self.calls(False)
        self.assertTrue(all(c[-1].startswith("--remove-rich-rule=") for c in removed))
        self.assertEqual(len(removed), len(added))
        self.assertFalse(any("--reload" in c for c in added + removed))

    def test_off(self):
        self.assertEqual(self.calls(True, running=False), [])


SEMANAGE = """SELinux Port Type              Proto    Port Number

http_cache_port_t              tcp      8080, 8118, 8123, 10001-10010
http_port_t                    tcp      80, 81, 443, 488, 8008, 8009, 8443, 9000
http_port_t                    udp      80, 443
unreserved_port_t              tcp      1024-32767, 32768-60999
"""


class SELinux(unittest.TestCase):
    def test_port_list(self):
        ports = system.parse_port_list(SEMANAGE, "http_port_t")
        self.assertEqual(ports, {80, 81, 443, 488, 8008, 8009, 8443, 9000})
        self.assertIn(10005, system.parse_port_list(SEMANAGE, "http_cache_port_t"))

    def port(self, port, semanage=True, ok=True):
        calls = []
        listing = subprocess.CompletedProcess([], 0, SEMANAGE, "")
        tools = ("selinuxenabled", "semanage") if semanage else ("selinuxenabled",)
        with mock.patch.object(system.shutil, "which", side_effect=which(*tools)), \
                mock.patch.object(system.subprocess, "run", return_value=listing), \
                mock.patch.object(system, "run", side_effect=lambda cmd, **k: calls.append(cmd) or
                                  subprocess.CompletedProcess(cmd, 0 if ok else 1, "", "")):
            return system.selinux_port(port), calls

    def test_web_port_needs_nothing(self):
        self.assertEqual(self.port(8443), (None, []))
        self.assertEqual(self.port(9000), (None, []))
        self.assertEqual(self.port(8443, semanage=False), (None, []))

    def test_other_port_labelled(self):
        labelled, calls = self.port(9443)
        self.assertEqual(labelled, 9443)
        self.assertEqual(calls, [["semanage", "port", "-a", "-t", "http_port_t", "-p", "tcp", "9443"]])

    def test_port_kept_for_another_program(self):
        with self.assertRaises(system.Fail):
            self.port(8080, ok=False)
        with self.assertRaises(system.Fail):
            self.port(9443, semanage=False)

    def test_without_selinux_nothing_happens(self):
        with mock.patch.object(system.shutil, "which", side_effect=which("semanage")):
            self.assertIsNone(system.selinux_port(9443))

    def test_module(self):
        self.assertIn("(allow httpd_t unconfined_service_t (unix_stream_socket (connectto)))", system.SELINUX_RULES)
        self.assertEqual(system.SELINUX_RULES.count("(allow "), 2)


if __name__ == "__main__":
    unittest.main()
