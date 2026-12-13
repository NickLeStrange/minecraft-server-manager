# Security policy

Minecraft Server Manager runs servers on your computer, can set up a system service with your
system password, and can open a web portal on your home network. We take its security seriously,
and we're grateful to anyone who helps keep its users safe.

## Supported versions

Security fixes are made for the newest version only. Please update before reporting, and check
whether the problem is still there.

| Version | Security fixes |
|---|---|
| 1.1.x (newest) | Yes |
| 1.0.x and older | No: please update |

The version is shown in the app (☰ → About) and at the bottom of the web portal's menu. See
[CHANGELOG.md](CHANGELOG.md) for what changed in each version.

## Reporting a vulnerability

**Please report security problems privately, never in a public issue, pull request or
discussion.**

Use GitHub's private vulnerability reporting: open the repository's **Security** tab and click
**Report a vulnerability**, or go straight to
<https://github.com/NickLeStrange/minecraft-server-manager/security/advisories/new>. Only you and
the maintainer can see the report.

Please include, as far as you can:

- the version (☰ → About → Troubleshooting has the details to copy) and how the app runs
  (AppImage or from its folder, with or without remote access set up);
- what the problem is and what an attacker could do with it;
- the steps to reproduce it, and any proof of concept;
- where in the code it is, if you know;
- how you'd like to be credited (or that you'd rather not be).

## What to expect

| Step | When |
|---|---|
| We confirm we've received your report | within 7 days |
| We tell you whether we can reproduce it, and how serious we think it is | within 14 days |
| A fixed version is released, for serious problems | within 90 days of the report |
| We keep you updated on progress | at least every 14 days, until it's fixed |

We rate how serious a problem is with [CVSS](https://www.first.org/cvss/). If we decide it
isn't a security problem, we'll explain why. If you don't hear back within 7 days, please
send a short follow-up through the same report.

## Coordinated disclosure

We follow coordinated disclosure:

1. We work on a fix privately, and may ask you to check it.
2. We release a fixed version, with the fix noted in [CHANGELOG.md](CHANGELOG.md) and the
   GitHub release.
3. We publish a GitHub security advisory with the details, crediting you if you'd like, and
   request a CVE where it's warranted.

Please keep the details private until the advisory is published, or until **90 days** after
your report, whichever is sooner. If a problem is already being exploited, we'll aim to move
faster and may publish a warning before the fix.

## Scope

In scope: everything in this repository, including

- the desktop app and its background service;
- the remote access set-up (the system service, the `mcserver` user, the polkit rule and the
  helper run with your system password);
- the web portal (sign-in, sessions, permissions, uploads and the pages themselves);
- the AppImage, its start script, and the install scripts;
- how the app handles server files, packs, backups and settings.

Out of scope:

- the Minecraft server software itself (please report that to Mojang), and other software the
  app uses, such as Caddy, Python, GTK and Java, unless the app uses it unsafely;
- problems that need someone to already have administrator (root) access, or the `mcserver`
  account, on the computer;
- putting the web portal on the internet, which the app doesn't support and the guide advises
  against;
- denial of service by flooding the network, and social engineering;
- reports from automated scanners without a way to exploit them, and missing "best practice"
  settings without a demonstrated impact.

If you're unsure whether something is in scope, please report it anyway.

## Safe harbour

If you research in good faith and follow this policy, we will consider your research
authorised, we won't take legal action against you over it, and we'll work with you to
understand and fix the problem. Please:

- test only on computers and servers you own, or have permission to test;
- never access, change or delete other people's data, and stop as soon as you've shown the
  problem;
- don't degrade anyone's service (no load testing against other people's portals);
- give us reasonable time to fix the problem before telling anyone else.

## How the app protects you

A summary of the app's protections is in the README's
[How this app is made](README.md#how-this-app-is-made) section, and the user guide explains how to
keep the portal safe. The protections are checked by automated security tests in
[`tests/test_security.py`](tests/test_security.py). Every security fix gets a test of its own, so
the problem can't quietly come back.

This app is written with the help of Claude, an AI model by Anthropic. Every security report is
read and assessed by the maintainer, and every fix is reviewed and approved by the maintainer
before it is released.
