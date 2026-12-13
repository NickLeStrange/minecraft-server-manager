# Minecraft Server Manager

A GTK4 / libadwaita desktop app for Ubuntu that sets up and runs the official
vanilla Minecraft dedicated servers (Java Edition and Bedrock Edition).

## Run

The easiest way is the AppImage: a single file that runs on any x86-64 Linux desktop
(GNOME, KDE Plasma, XFCE, Cinnamon, MATE…) with Python, GTK 4 and libadwaita included.

```
chmod +x Minecraft_Server_Manager-x86_64.AppImage
./Minecraft_Server_Manager-x86_64.AppImage             # run it
./Minecraft_Server_Manager-x86_64.AppImage --install   # add it to the app menu (optional)
```

Or run it from this folder on Ubuntu:

```
./install.sh          # adds it to the app grid (once)
python3 app.py        # or run it directly
```

Needs only what Ubuntu's GNOME desktop already includes (Python 3, GTK 4, libadwaita).
Java Edition servers also need Java: the app tells you which version and offers to
install it (`openjdk-25-jre-headless` for current releases).

## Building the AppImage

```
packaging/build-appimage.sh
```

This writes `dist/Minecraft_Server_Manager-x86_64.AppImage`. It needs `curl` and an internet
connection: the first build downloads micromamba, appimagetool and conda-forge's Python,
GTK 4 and libadwaita (about 150 MB, cached in `packaging/.cache`). conda-forge builds these
to run on older Linux systems too, so the AppImage isn't tied to the computer that built it.
`packaging/AppRun` is the start script inside the AppImage.

## User guide

A friendly, illustrated guide for players is in [`docs/index.html`](docs/index.html). Open it from
the app with **☰ → User Guide** or <kbd>F1</kbd>, or open the file in any web browser.

## Features

- **Setup:** pick an edition and version. The app downloads the official server from
  Mojang (Java: the version manifest; Bedrock: the same link API the
  minecraft.net download page uses) and accepts the EULA once you agree to it.
  You can also add a server folder you already have.
- **Status and controls:** shows Stopped / Starting / Running / Restarting / Stopping,
  with uptime and Start / Restart / Stop buttons. A server that crashes restarts
  on its own (at most 3 times in 10 minutes). You can turn this off.
- **Server resources:** a panel beside the console with graphs of the last 5 minutes of the
  server's CPU use (share of the whole computer) and memory (with the Java maximum memory
  setting marked), the computer's memory split into this server and everything else, and the
  size of the active world. Read from /proc every 2 seconds, kept per server. It can be hidden,
  and hides itself in narrow windows.
- **Servers keep running when the window closes:** the servers run in a background service
  (started by the app when needed, one per user). Closing the app while servers run asks
  whether to keep them running or stop them safely. Opening the app again shows them as they
  are, console history included. The service stops by itself when nothing is left to do.
- **Remote access set-up (☰ → Remote Access…):** prepares the computer for the web portal
  (which comes in a later update). It creates a `mcserver` system user, installs the
  service in `/opt/mc-server-manager` as a locked-down systemd service, moves the servers
  to `/var/lib/mc-server-manager/servers` (each copy checked file by file before the
  originals are deleted), and installs Caddy from its official repository, switched off.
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
- **Maintenance:** update the server to the newest release (worlds and settings are
  kept) and back up the world (`backups/*.tar.gz`).
- **Restore a backup:** ☰ → Restore a Backup… lists the selected server's backups (date,
  time, size, kind, contents; a drop-down switches server), checks the chosen one by reading
  it back in full, then restores the world and/or settings. It can back up the current server
  first (a "before restore" backup, so a restore can be undone), shows the disk space needed,
  and asks for confirmation. The backup is unpacked inside the server folder and swapped in,
  and the replaced world is deleted, so the folder doesn't grow and a failure leaves the
  server unchanged. A running server is stopped and started again around the restore.
  Backups can be deleted from the list to free space.

Servers go in `~/MinecraftServers/<name>` by default. The app's list of servers is in
`~/.config/mc-server-manager/servers.json`.

## Notes

- Servers run as child processes of the app. When you close the app, it stops them
  safely first. If the app crashes, they get SIGTERM, so they save and exit.
- Ports: Java uses 25565/TCP, Bedrock uses 19132/UDP. If ufw is enabled, open them
  with `sudo ufw allow 25565/tcp` or `sudo ufw allow 19132/udp`.

## How the code is organized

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
| `tests/` | `test_parity.py`: every action the app has must be usable from the portal. `test_pack_versions.py`: packs made for another Minecraft version are found and switched off. Run `python3 -m unittest discover tests`. |
| `users_ui.py` | Portal users and the activity log, in the "Remote Access" dialog. |
| `users.py` | Portal users: password hashes, authenticator apps, lock-outs, what each user may do, and the activity log. No widgets. |
| `totp.py` | Authenticator app codes (RFC 6238). |
| `qr.py` | Makes QR codes (for setting up authenticator apps). |
| `core.py` | The servers themselves: downloading, starting and stopping, console output, players, `server.properties`. No widgets. |
| `packs.py` | Data packs, resource packs and Bedrock add-ons. It also shares a resource pack with players over HTTP. |
| `completion.py` | Auto-complete in the command box, for both Java and Bedrock. |
| `schedule.py` | Timed messages, join messages, scheduled restarts, and making, checking and restoring backups. No widgets. |
| `schedule_ui.py` | The Schedule tab and its dialogs. |
| `restore_ui.py` | The "Restore a Backup" dialog. |
| `tray.py` | The system tray icon (StatusNotifierItem over D-Bus). |
| `docs/` | The user guide (`index.html`) and its screenshots. |

The window never changes a server itself. It asks the service to run an action (such as
`server.start` or `backups.restore`) and shows the events the service sends back (console
lines, state changes, progress). The service writes its log to
`~/.cache/mc-server-manager/service.log`.

Slow work, such as downloads, folder scans and backups, runs in the service's background
threads via `core.run_async`. Widgets are only changed on the GTK main thread, and `core.ui`
schedules a call there.
