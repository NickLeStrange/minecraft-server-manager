<div align="center">

<img src="packaging/io.github.McServerManager.svg" width="96" alt="">

# Overworldly

**Set up and run official Minecraft servers on Linux, for Java Edition and Bedrock Edition.**<br>
A friendly desktop app, plus a web portal for looking after your servers from any phone or computer at home.

![Linux](https://img.shields.io/badge/Linux-x86--64-2d2d2d?logo=linux&logoColor=white)
![GTK 4](https://img.shields.io/badge/GTK_4-libadwaita-4a86cf?logo=gnome&logoColor=white)
![Python](https://img.shields.io/badge/Python-3-3776ab?logo=python&logoColor=white)
![Java and Bedrock](https://img.shields.io/badge/Minecraft-Java_%26_Bedrock-62b47a)
[![License: AGPL v3 or later](https://img.shields.io/badge/License-AGPL_v3+-a42e2b)](LICENSE)

[Highlights](#highlights) · [Screenshots](#screenshots) · [How it's made](#how-this-app-is-made) · [Security](SECURITY.md) · [Code of conduct](CODE_OF_CONDUCT.md) · [Contributing](CONTRIBUTING.md) · [Discussions](https://github.com/NickLeStrange/overworldly/discussions) · [Get it running](#get-it-running) · [User guide](https://github.com/NickLeStrange/overworldly/wiki) · [Full feature list](#full-feature-list)

<br>

<img src="docs/img/console.png" width="860" alt="The app's console tab: a running Java server with its live log, players online, uptime and graphs of CPU and memory use">

</div>

## Highlights

- 🧱 **One-click servers:** pick Java or Bedrock and a version. The app downloads the official server from Mojang and gets it ready.
- 🖥️ **Live console:** coloured log, about 35 ready-made commands with fill-in fields, and auto-complete as you type.
- 👥 **Players:** see who's online, and op, kick or ban them with one click.
- 📦 **Packs made easy:** drop in data packs, resource packs and Bedrock add-ons. The app works out what each one is and puts it in the right place, warns about packs made for another Minecraft version, and lets you remove several at once.
- ⏰ **Schedules:** repeating chat messages, welcome messages for new players, and scheduled restarts with countdowns and verified backups.
- ⏳ **Play time**: choose the days and hours a server may be played on, for example to limit children's playing time. Outside them the server is stopped, or kept running with players kicked (except the ones you always allow), after the same warnings and countdown as a restart.
- 🎁 **Kits**: build sets of items, with enchantments, names and potions, that players get by typing `!kit` (Java) or `/kit` (Bedrock) and the kit's name. Choose who may claim each kit and how often; answers go only to the player who asked.
- 💾 **Backups you can trust:** each backup is read back to check it, and restoring is one dialog that can make an undo backup first.
- ⚙️ **Settings without typos:** a form for `server.properties` with switches, drop-downs and search.
- 📊 **Resource graphs:** CPU and memory use for the last 5 minutes, and the world's size.
- 🌐 **Web portal:** look after your servers from a browser on your home network, with your own users, permissions, authenticator-app sign-in and an activity log.
- 🔒 **Careful by design:** servers keep running when the window closes, and system changes always ask for your password.

## Screenshots

### Desktop app

<table>
  <tr>
    <td width="50%"><img src="docs/img/packs-java.png" alt="Packs tab with data packs switched on and off"><br><sub><b>Packs:</b> switch data packs on and off, and choose the resource pack to send to players.</sub></td>
    <td width="50%"><img src="docs/img/schedule.png" alt="Schedule tab with repeating and join messages"><br><sub><b>Schedule:</b> repeating messages, join messages and restarts.</sub></td>
  </tr>
  <tr>
    <td><img src="docs/img/template-editor.png" alt="Message editor with chat colours and styles"><br><sub><b>Message editor:</b> chat colours, styles and placeholders such as <code>{player}</code>.</sub></td>
    <td><img src="docs/img/settings.png" alt="Settings tab with switches and drop-downs"><br><sub><b>Settings:</b> <code>server.properties</code> as a searchable form.</sub></td>
  </tr>
  <tr>
    <td><img src="docs/img/players.png" alt="Players tab listing who is online"><br><sub><b>Players:</b> who's online, with Op, Kick and Ban.</sub></td>
    <td><img src="docs/img/new-server.png" alt="New server dialog"><br><sub><b>New server:</b> choose an edition and version, and the app does the rest.</sub></td>
  </tr>
  <tr>
    <td><img src="docs/img/packs-bedrock.png" alt="Bedrock behavior and resource packs"><br><sub><b>Bedrock add-ons:</b> behavior and resource packs, added to the world for you.</sub></td>
    <td><img src="docs/img/restore-list.png" alt="Restore a backup dialog" width="70%"><br><sub><b>Restore a backup:</b> check it, then restore the world, the settings or both.</sub></td>
  </tr>
</table>

### Web portal

<table>
  <tr>
    <td width="50%"><img src=".github/screenshots/portal-console.png" alt="Portal console page with live log and players"><br><sub><b>Console:</b> the live log, commands, and Kick, Ban and Op for each player.</sub></td>
    <td width="50%"><img src=".github/screenshots/portal-packs.png" alt="Portal packs page with a version warning and tick boxes"><br><sub><b>Packs:</b> warnings for packs made for another version, and tick boxes to remove several at once.</sub></td>
  </tr>
  <tr>
    <td><img src=".github/screenshots/portal-status.png" alt="Portal status page with CPU, memory and network graphs, and the server's addresses"><br><sub><b>Status:</b> uptime, players, CPU, memory, network traffic, world size, and the addresses players connect to, with copy buttons.</sub></td>
    <td><img src=".github/screenshots/portal-user.png" alt="Portal user page with permission tick boxes"><br><sub><b>Users:</b> choose exactly what each person may do.</sub></td>
  </tr>
</table>

<p align="center">
  <img src=".github/screenshots/portal-phone.png" width="260" alt="Portal console on a phone">
  &nbsp;&nbsp;
  <img src=".github/screenshots/portal-phone-status.png" width="260" alt="Portal status on a phone"><br>
  <sub>The portal works on phones too.</sub>
</p>

## How this app is made

This app is made by NickLeStrange together with [Claude](https://www.anthropic.com/claude), an AI
model by Anthropic. NickLeStrange decides what the app should do and how, and approves every change
before it is published; Claude writes the code, the tests and the user guide to those instructions.
AI can make mistakes, so please report anything that looks wrong. No AI runs inside the app: it
doesn't send your servers, settings or anything else to Anthropic or any other AI service.

**Security comes first.** Changes to the computer's system settings always ask for the system
password. The web portal works only on your home network, over HTTPS, with a password and an
authenticator app code for each person, and permissions chosen per person. Passwords are stored only
as secure hashes, server passwords and folder paths are never shown in the portal, and every change
is recorded in an activity log. Claude has also reviewed the whole app looking only for security
problems, and every problem found was fixed. Automated security tests
([`tests/test_security.py`](tests/test_security.py)) check these protections every time the tests
are run.

**Questions, ideas or something to show?** Join the
[Discussions](https://github.com/NickLeStrange/overworldly/discussions); start with the
[welcome post](https://github.com/NickLeStrange/overworldly/discussions/1).

**Found a security problem?** Please report it privately, as described in
[SECURITY.md](SECURITY.md), and never in a public issue.

**Be kind.** Everyone taking part, in issues, pull requests and discussions, follows the
[code of conduct](CODE_OF_CONDUCT.md) (the Contributor Covenant). It also says how to report
behaviour that breaks it.

**Want to help?** Bug reports, ideas and pull requests are welcome: the
[contributing guide](CONTRIBUTING.md) explains how.

## Get it running

The easiest way is the AppImage: a single file that runs on any x86-64 Linux desktop
(GNOME, KDE Plasma, XFCE, Cinnamon, MATE…) with Python, GTK 4 and libadwaita included.

**Download** `Overworldly-x86_64.AppImage` from the
[latest release](https://github.com/NickLeStrange/overworldly/releases/latest). Each release also has a `.sha256` file: to check the
download is complete and unchanged, put both files in one folder and run
`sha256sum -c Overworldly-x86_64.AppImage.sha256` (it should say `OK`).

```
chmod +x Overworldly-x86_64.AppImage
./Overworldly-x86_64.AppImage             # run it
./Overworldly-x86_64.AppImage --install   # add it to the app menu (optional)
```

The AppImage can update itself: [AppImageUpdate](https://github.com/AppImageCommunity/AppImageUpdate)
and app managers such as AppImageLauncher find each new release, and download only what changed.

Or run it from this folder on Ubuntu:

```
./install.sh          # adds it to the app grid (once)
python3 app.py        # or run it directly
```

Needs only what Ubuntu's GNOME desktop already includes (Python 3, GTK 4, libadwaita).
Java Edition servers also need Java: the app tells you which version and offers to
install it (`openjdk-25-jre-headless` for current releases).

### Building the AppImage

```
packaging/build-appimage.sh
```

This writes `dist/Overworldly-x86_64.AppImage`. It needs `curl` and an internet
connection: the first build downloads micromamba, appimagetool and conda-forge's Python,
GTK 4 and libadwaita (about 150 MB, cached in `packaging/.cache`). conda-forge builds these
to run on older Linux systems too, so the AppImage isn't tied to the computer that built it.
`packaging/AppRun` is the start script inside the AppImage.

Releases are built by GitHub Actions ([`.github/workflows/release.yml`](.github/workflows/release.yml)):
pushing a version tag (`vX.Y.Z`, matching `VERSION`) runs the tests, builds the AppImage, creates
the release with the changelog as its notes, and attaches the AppImage, its checksum and its
`.zsync` file (for updates). Then [`catalog-check.yml`](.github/workflows/catalog-check.yml) tests
the released AppImage the way the [AppImage catalogue](https://appimage.github.io) does: its lint,
the oldest supported Ubuntu, and a window within 30 seconds without network.

## User guide

A friendly, illustrated guide for players is on the
**[wiki](https://github.com/NickLeStrange/overworldly/wiki)**. Start at its Home page:
it takes you from checking your computer to your first server, page by page.

The same guide comes with the app, so it works without the internet: open it with
**☰ → User Guide** or <kbd>F1</kbd>, or open [`docs/index.html`](docs/index.html) in any web
browser.

### The wiki

The wiki is built from `docs/index.html`, so the guide is only ever written in one place. After
changing the guide, rebuild the wiki and publish it:

```bash
git clone https://github.com/NickLeStrange/overworldly.wiki.git ../wiki
python3 tools/build-wiki.py ../wiki
cd ../wiki && git add -A && git commit -m "Update from the user guide" && git push
```

## Full feature list

<details>
<summary><b>Show every feature, with the technical details</b></summary>

- **Setup:** pick an edition and version. The app downloads the official server from
  Mojang (Java: the version manifest; Bedrock: the same link API the
  minecraft.net download page uses) and accepts the EULA once you agree to it.
  You can also add a server folder you already have.
- **Status and controls:** shows Stopped / Starting / Running / Restarting / Stopping,
  with uptime and Start / Restart / Stop buttons. A server that crashes restarts
  on its own (at most 3 times in 10 minutes). You can turn this off.
- **Server resources:** a panel beside the console with graphs of the last 5 minutes of the
  server's CPU use (share of the whole computer) and memory (with the Java maximum memory
  setting marked), the computer's memory split into this server and everything else, network
  traffic (received and sent) of the server and of the whole computer, and the size of the
  active world. Read from /proc every 2 seconds, kept per server. A Java server's traffic is
  counted on its game connections (the kernel's per-connection counts, through sock_diag,
  without extra rights); Bedrock's (UDP) can't be counted per server without root, so only
  the computer's is shown. It can be hidden, and hides itself in narrow windows.
- **How players connect:** the server's address on your network, the computer's name
  (`name.local`), its IPv6 address and, when you click Look Up, your internet address (from
  api.ipify.org, only then), each with a copy button, plus the port and what to forward on
  your router. The same is on the portal's Status page.
- **Servers keep running when the window closes:** the servers run in a background service
  (started by the app when needed, one per user). Closing the app while servers run asks
  whether to keep them running or stop them safely. Opening the app again shows them as they
  are, console history included. The service stops by itself when nothing is left to do.
- **Remote access set-up (☰ → Remote Access…):** prepares the computer for the web portal.
  It creates a `mcserver` system user, installs the
  service in `/opt/mc-server-manager` as a locked-down systemd service, moves the servers
  to `/var/lib/mc-server-manager/servers` (each copy checked file by file before the
  originals are deleted), and installs Caddy, switched off: from Caddy's own repositories
  with apt on Debian and Ubuntu and with dnf (Caddy's COPR builds) on Fedora and RHEL 8–10 and
  its rebuilds, the signing key's fingerprint checked either way; and openSUSE's own package
  with zypper on openSUSE Tumbleweed and Leap. The package's origin is checked afterwards.
  With SELinux on, a small policy module lets Caddy reach the portal's socket, and a portal
  port other than 8443 is labelled as a web port (needs `semanage`). Tested in VMs on
  Fedora 44, Rocky Linux 10, openSUSE Tumbleweed and Leap 16.
  Every change asks for the system password (pkexec with a polkit rule). It can be
  removed again, which puts the servers back in your home folder.
- **Web portal:** turned on from ☰ → Remote Access… (password each time). Caddy serves it
  over HTTPS with its own certificate (exported for installing on devices), on the home
  network only, with no admin API and nothing on port 80. It passes requests to the service
  over a Unix socket only Caddy's group can open. The page (`portal/`) uses the same actions
  as the app, live events over Server-Sent Events, strict security headers and no outside
  scripts. Sign-in is password then authenticator code; sessions are `__Host-` HttpOnly,
  Secure, SameSite=Strict cookies that end after 30 idle minutes. Portal users never see
  passwords from server.properties or folder paths, can't change RCON, query or management
  server settings (another way in to the console), and can't point the world folder outside
  the server folder. Requests are limited (128 at once, 32 per address, 20 seconds to send),
  as is the unpacked size of uploaded packs. `tests/test_parity.py` fails if the app gains an
  action the portal can't use.
- **Portal users (☰ → Remote Access…):** the people who'll sign in to the web portal, each
  with a password (scrypt hash, at least 12 characters) and an authenticator app (TOTP codes,
  set up with a QR code), and their own permissions: what they may do, which servers, and
  optionally which console commands. Users who manage others can only give what they have.
  Five wrong tries lock a user out for 15 minutes. An activity log records every change and
  sign-in, without passwords or keys. Every change from the app asks for the system password.
- **Run in the background:** an option in the menu (off by default). When it's on, closing or
  minimizing the window hides it to a system tray icon (servers keep running). Click the icon
  to show the window again, or right-click for server status and Quit. Uses the
  StatusNotifierItem D-Bus standard (Ubuntu's AppIndicators extension), with no extra libraries.
- **Console and commands:** live log. Pick from about 35 common commands, fill in their
  fields (a button lists online players for player fields), or type any command.
  Up and Down keys recall earlier commands.
- **Command auto-complete:** suggestions as you type (commands, sub-commands, items, blocks,
  mobs, effects, enchantments, game rules, online players and selectors), with a usage line
  such as `give <targets> <item> [<count>]`. Tab completes. Java: the server's own data
  generator exports its exact command tree and registries once per version, in the background
  (cached in ~/.cache/mc-server-manager/commands). Bedrock: a built-in command grammar, with
  item, block and entity names read from the server's resource files. Emoji input is off in
  command fields.
- **Schedule tab:** message templates shared by all servers, written in an editor with the 16
  chat colours, bold, italic, underline, strikethrough and obfuscated text, and placeholders
  such as `{server}`, `{players}` and `{time}`. Sent as `tellraw`/`title` JSON components on Java
  and `tellraw`/`titleraw` with § codes on Bedrock, as a chat message, title or action bar.
  Repeating messages every N minutes, hours or days (optionally only when players are online).
  Join messages: shown to the joining player or to everyone, after a delay, optionally only on a
  player's first visit (Java: from usercache.json; Bedrock: players the app has seen), with a
  `{player}` placeholder. Java triggers on "joined the game", Bedrock on "Player Spawned".
  Scheduled restarts every N minutes/hours/days or daily at set times, with warnings N minutes
  before, a 10-second chat countdown, a cancel banner and a manual "restart with countdown".
  When a restart's time is up the server stops, an optional backup of the world and/or settings
  is written as a `.tar.gz`, read back in full to verify it (sizes and gzip checksum), old
  automatic backups beyond a set number are removed, and the server starts again (also when the
  backup fails, with a warning). Backup folder per server.
- **Kits (Java 1.13 and newer):** kits of items that players claim by typing `!kit <name>` in the
  chat (`!kit` alone lists theirs). Items are picked from the server version's own item list
  (every block, tool, food and crop), with a count (split into stacks), a custom name, any
  enchantments and levels (stored enchantments on enchanted books), a potion type for potions
  and tipped arrows, and unbreakable. Per kit: on or off, everyone or a list of players, and no
  limit, once per player or once every N minutes/hours/days, remembered across restarts. The
  kits are written into a data pack in the world (`mcsm-kits`, one function per kit, hidden from
  the Packs tab), so a whole kit is one console command and operators' chat isn't flooded; the
  item syntax follows the version (NBT tags before 1.20.5, item components after, the 1.21.5
  enchantment format), and the server reloads its data packs when kits change. Answers go to the
  asking player only (`tellraw`), the details to the console. Chat lines are matched on the
  server's own log prefix, so a player can only ask for themselves; requests are throttled, and
  kits the server failed to load are refused. Kits can also be given to an online player from
  the app or the portal, and claims reset.
- **Play time:** per server, a list of play times (days of the week and from–to, past midnight
  allowed, touching ones joined) on the computer's clock. Outside them either the server is
  stopped (started again when play time begins, once per stretch, so a stop by hand sticks;
  optional backup once stopped) or kept running with players kicked and late joiners kicked at
  once, except an always-allowed list. Warnings, countdown and a banner as for restarts;
  restarts in the last minutes of play time are skipped. Outside play time only the desktop
  app may start the server (it then runs to the end of the next play time); portal starts are
  refused, and changing play times is its own portal permission.
- **Kits (Bedrock 1.21.90 and newer):** the same kits, claimed with the command `/kit <name>`
  (cheats not needed). The Bedrock server doesn't show chat in its console, so the app writes a
  small behavior pack (`mcsm-kits`, hidden from the Packs tab and added to the world's pack
  list) whose script registers `/kit` (`@minecraft/server` 2.0.0) and prints each request in the
  console with a secret per-server token, so other add-ons can't pose as players. That needs
  `content-log-console-output-enabled`, which also shows other add-ons' messages in the console:
  the app and the portal explain this and ask before turning it on, and turn it off again with
  the last kit. Items are given by the script (`scriptevent` from the console only, names and
  enchantments up to their normal maximum), potions and tipped arrows with `/give` and their
  data value. Kit changes work at once; the add-on starts with the server.
- **Players:** a live count and list of who is online, with Op / Kick / Ban buttons.
- **Settings:** a form for `server.properties` with switches, drop-downs and number
  fields, plus search. Comments and the layout of the file are kept, and a
  `server.properties.bak` copy is written on each save.
- **Packs:** add data packs, behavior packs and resource packs to a server from files
  (`.zip`, `.mcpack`, `.mcaddon`) or folders, by button or drag and drop. The app works
  out what each pack is, puts it where that edition needs it, and lets you turn packs on
  and off or remove them, one at a time or several at once (removed packs go to the trash).
  - *Version check:* each pack is checked against the server's version (Java: the pack formats in
    pack.mcmeta against server.jar's version.json; Bedrock: min_engine_version). A pack made
    for another version is added switched off, switched off before the server starts, and shown
    with a warning; the user can switch it on anyway, and it then stays on.
  - *Java data packs* go in `<world>/datapacks/`. Packs you turn off move to
    `datapacks-disabled/<world>/`. While the server runs, the app runs `/reload` after a change.
    Before each start, the app updates the world's data pack lists in `level.dat` to match the folder
    (a copy of the previous file is kept as `level.dat_mcsm_backup`).
  - *Java resource packs*: a Java server can only send players a download link for one pack,
    so the app keeps your packs in `resourcepacks/` and you pick the one to send. The app
    can share it from this computer while the server runs (default TCP port 25580), or use a
    download link you provide. It fills in `resource-pack` and `resource-pack-sha1`.
  - *Bedrock behavior and resource packs* are unpacked into `behavior_packs/` and
    `resource_packs/`, and listed in the world's `world_behavior_packs.json` /
    `world_resource_packs.json`. Changes apply after a restart.
- **Updating a server:** only when you choose, step by step, in the app and the portal. It
  checks for a newer official version (Java: the newest release; Bedrock: the newest release,
  or preview for a preview server), lists what may stop working (the world can't go back, the
  packs in use, a newer Java needed), suggests a backup and waits for a click once it's saved,
  installs the version that was shown (worlds, settings, allowlist and packs stay), writes the
  kits again for the new version, names the packs made for another version, and then starts
  the server and lists the errors and warnings it printed while starting.
- **Maintenance:** back up the world (`backups/*.tar.gz`).
- **Restore a backup:** ☰ → Restore a Backup… lists the selected server's backups (date,
  time, size, kind, contents; a drop-down switches server), checks the chosen one by reading
  it back in full, then restores the world and/or settings. It can back up the current server
  first (a "before restore" backup, so a restore can be undone), shows the disk space needed,
  and asks for confirmation. The backup is unpacked inside the server folder and swapped in,
  and the replaced world is deleted, so the folder doesn't grow and a failure leaves the
  server unchanged. A running server is stopped and started again around the restore.
  Backups can be deleted from the list to free space.

Servers go in `~/MinecraftServers/<name>` by default (in
`/var/lib/mc-server-manager/servers` once remote access is set up). The app's list of servers is in
`~/.config/mc-server-manager/servers.json`.

</details>

## Versions

The version is in [`VERSION`](VERSION) and goes up with every change to the app or the web
portal, following
[semantic versioning](https://semver.org): **PATCH** for fixes, **MINOR** for new features, **MAJOR**
for changes that break older set-ups. [`CHANGELOG.md`](CHANGELOG.md) says what changed in each
version; the app's About dialog shows the newest entry under What's New, and the app and the web
portal both show the version.

What counts as the app is everything that ships with it: the Python files, `portal/`, the user
guide in `docs/`, `packaging/`, `install.sh`, `CHANGELOG.md` and `LICENSE`. Changes to the
repository alone (this README, the policies, `.github/`, the tests and `tools/`) don't need a new
version, and don't make a release.

A pre-commit hook in `tools/hooks` refuses a commit that changes the app without raising the
version, or without a changelog entry for it. Switch it on once in each copy of the repo:

```
git config core.hooksPath tools/hooks
```

### Protecting the repository

Only the maintainer can change `main` or make a release. Everyone else's changes come as pull
requests, which need the maintainer's approval (see [`.github/CODEOWNERS`](.github/CODEOWNERS))
and passing tests ([`.github/workflows/tests.yml`](.github/workflows/tests.yml)) before they can be
merged. `main` can't be deleted or have its history rewritten, and only the maintainer can create,
move or delete version tags, which start releases. These rules are kept in
[`.github/rulesets`](.github/rulesets) and switched on with `tools/apply-rulesets.sh` (GitHub
offers them on public repositories, or with GitHub Pro). GitHub Actions may only use GitHub's own
actions, each pinned to an exact commit, and pull requests from forks get no secrets or write
access.

## Notes

- The servers run in a background service, not in the window. If the service itself stops,
  the servers get SIGTERM, so they save and exit.
- Ports: Java uses 25565/TCP, Bedrock uses 19132/UDP. If ufw is enabled, open them
  with `sudo ufw allow 25565/tcp` or `sudo ufw allow 19132/udp`.

## How the code is organized

<details>
<summary><b>Show the files and how they fit together</b></summary>

Every module, class and function has a docstring that explains what it does. Start with
the docstring at the top of each file.

| File | What it does |
|---|---|
| `app.py` | The window and its tabs (GTK 4 and libadwaita). Run this file to start the app. |
| `service.py` | The background service that runs the servers. It listens on a Unix socket only this user can reach, and keeps running when the window closes. |
| `actions.py` | Everything that can be done to the servers, as named actions, each with the permission it needs and checks on every value it's given. |
| `client.py` | The window's connection to the service, and mirrors of the servers that the window shows. |
| `system.py` | Sets up and removes remote access (the system user, the systemd service, moving the servers, Caddy). Runs as root through pkexec, using only Python's standard library. |
| `remote_ui.py` | The "Remote Access" dialog. |
| `portal.py` | The web portal's server side, inside the service: sign-in, sessions, the live events, uploads and the page's files. |
| `portal/` | The web portal's page: `index.html`, `app.js` and `app.css` (the guide's theme). |
| `version.py` | The app's version (from `VERSION`) and its changes (from `CHANGELOG.md`), the license, and where this version's source code is. |
| `tools/hooks/` | The pre-commit hook that makes sure every commit raises the version. |
| `tools/apply-rulesets.sh` | Switches on the repository's protection rules from `.github/rulesets`. |
| `tools/build-wiki.py` | Builds the GitHub wiki's pages from the user guide (`docs/index.html`). |
| `tests/` | `test_parity.py`: every action the app has must be usable from the portal. `test_pack_versions.py`: packs made for another Minecraft version are found and switched off. `test_security.py`: the security protections, against a real portal on a temporary socket (sign-in, cookies, other sites, limits, permissions, hidden secrets, uploads, pack archives, the certificate copy, passwords, authenticator codes, the activity log). `test_icon.py`: the icon copies match. `test_version.py`: the version and changelog agree, and the hook refuses commits that don't raise the version. `test_license.py`: the license is in every file, shipped with the app, and shown in the app and the portal. `test_wiki.py`: the wiki builder turns every section of the guide into a page, with working links and pictures. `test_community.py`: the code of conduct, contributing guide, issue forms and pull request template are in place and linked. `test_names.py`: set-ups made under earlier names keep working, and earlier names are gone everywhere else. `test_packaging.py`: the AppStream metainfo, update information and release checks meet the AppImage catalogue's rules. `test_kits.py`: kits are checked, their items written right for each Minecraft version, the data pack (Java) and the add-on (Bedrock) kept up to date, the console setting asked for, and only real requests answered. `test_playtime.py`: play times worked out (past midnight, joined), the server started, warned, counted down and stopped or players kicked on time, and portal users kept from starting it outside play time. `test_netinfo.py`: the addresses and ports found, the computer's traffic read from its network cards, and a Java server's traffic counted on its connections, closed ones included. `test_widgets.py`: the window's widgets don't hide GTK's own methods by accident. `test_update.py`: newer versions found (Java releases, Bedrock release or preview), only the version agreed to installed, kits and packs looked at again afterwards, and the check start's report. Run `MCSM_USER_SERVICE=1 python3 -m unittest discover tests`. |
| `users_ui.py` | Portal users and the activity log, in the "Remote Access" dialog. |
| `users.py` | Portal users: password hashes, authenticator apps, lock-outs, what each user may do, and the activity log. No widgets. |
| `totp.py` | Authenticator app codes (RFC 6238). |
| `qr.py` | Makes QR codes (for setting up authenticator apps). |
| `core.py` | The servers themselves: downloading, starting and stopping, console output, players, `server.properties`. No widgets. |
| `packs.py` | Data packs, resource packs and Bedrock add-ons. It also shares a resource pack with players over HTTP. |
| `completion.py` | Auto-complete in the command box, for both Java and Bedrock. |
| `schedule.py` | Timed messages, join messages, scheduled restarts, and making, checking and restoring backups. No widgets. |
| `schedule_ui.py` | The Schedule tab and its dialogs. |
| `kits.py` | Kits: checking them, writing their items for each Minecraft version, their data pack (Java) or add-on (Bedrock), and answering `!kit` in the chat or `/kit`. No widgets. |
| `kits_ui.py` | The Kits tab and its kit and item dialogs. |
| `playtime.py` | Play time: checking play times, working out when play time is, and the words for it. No widgets. |
| `playtime_ui.py` | The Play Time tab and its play time dialog. |
| `netinfo.py` | The network: the addresses players connect to, the computer's traffic, and a Java server's traffic counted on its connections (sock_diag). No widgets. |
| `update_ui.py` | The "Update" dialog: checking for a newer version, what may stop working, a backup, the update, and a start to check it. |
| `connect_ui.py` | "How players connect" on the Players tab: the addresses and ports, with copy buttons. |
| `restore_ui.py` | The "Restore a Backup" dialog. |
| `tray.py` | The system tray icon (StatusNotifierItem over D-Bus). |
| `docs/` | The user guide (`index.html`) and its screenshots. |
| `packaging/` | The AppImage build, its start script and desktop entry, `metainfo.py` (the AppStream description, screenshots and release notes that software centres show), and the app icon (`io.github.McServerManager.svg`, an original pixel-art face). The portal (`portal/icon.svg`) and the guide (`docs/img/icon.svg`) keep copies of it; `tests/test_icon.py` checks they match. |

The window never changes a server itself. It asks the service to run an action (such as
`server.start` or `backups.restore`) and shows the events the service sends back (console
lines, state changes, progress). The service writes its log to
`~/.cache/mc-server-manager/service.log`.

Slow work, such as downloads, folder scans and backups, runs in the service's background
threads via `core.run_async`. Widgets are only changed on the GTK main thread, and `core.ui`
schedules a call there.

</details>

## License

Overworldly is free software, licensed under the
[GNU Affero General Public License, version 3 or later](LICENSE) (`AGPL-3.0-or-later`).

- **You can** use it for anything, read the code, change it, and share it, changed or not.
- **If you share it** (an AppImage, a copy, a fork), you must include the license and offer the
  complete source code, including your changes, under the same license.
- **If you run a changed version** where people use it over a network, such as the web portal,
  you must offer those people your changed source code too. The portal links to the source of
  the version it runs; if you change it, point `SOURCE_URL` in `version.py` at your own source.
- It comes with **no warranty**.

No license can make people send their changes back here, but the AGPL makes sure the changes
stay free and visible to everyone who gets or uses them. Pull requests are welcome (see [CONTRIBUTING.md](CONTRIBUTING.md)); by sending
one you agree that your contribution is licensed under the same terms.

The license is shown in the About dialog (Legal), on the portal at `/license` (linked at the bottom
of every page), and in the user guide. Each source file starts with
`SPDX-License-Identifier: AGPL-3.0-or-later`.
