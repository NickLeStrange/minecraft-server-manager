#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""Overworldly — a GTK4/libadwaita app for running vanilla
Minecraft Java and Bedrock dedicated servers on Ubuntu.

This file is the user interface; start the app with `python3 app.py`.

The servers run in a background service (service.py), so they keep running when the window is
closed; the window talks to it through client.py, and every change goes through one of the
named actions in actions.py (which are also what the web portal will use).

The other modules:

  service.py      the background service: owns the servers, listens on a private Unix socket
  actions.py      everything that can be done (start, back up, change settings…), with checks
  client.py       the window's connection to the service, and mirrors of the servers
  core.py         servers themselves: download, start/stop, console, players, settings file
  packs.py        data packs, resource packs and Bedrock add-ons; shares resource packs over HTTP
  completion.py   the command box's auto-complete (command trees for Java and Bedrock)
  schedule.py     timed messages, join messages, scheduled restarts; making, checking and
                  restoring backups (no widgets)
  schedule_ui.py  the Schedule tab and its dialogs
  kits.py         kits players claim with !kit: checks, item syntax per version, the data pack
  kits_ui.py      the Kits tab and its dialogs
  restore_ui.py   the "Restore a Backup" dialog
  tray.py         the system tray icon (StatusNotifierItem over D-Bus)

Threads: slow work (downloads, scanning folders, backups) runs in the service's background
threads; widgets are only touched on the GTK main thread (core.ui schedules a call there).

Layout of this file, top to bottom: the command picker data, small helpers, NewServerDialog,
CommandBar (the command box), SettingsView, PacksView, the resource graphs (Graph, MemoryBar,
ResourcePanel), MainWindow and App.
"""

import collections
import os
import re
import shutil
import subprocess
import sys
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gsk", "4.0")
from gi.repository import Adw, Gdk, Gio, GLib, Graphene, Gsk, Gtk, Pango  # noqa: E402

import client  # noqa: E402
import completion  # noqa: E402
import connect_ui  # noqa: E402
import core  # noqa: E402
import kits_ui  # noqa: E402
import packs  # noqa: E402
import playtime as PT  # noqa: E402
import playtime_ui  # noqa: E402
import remote_ui  # noqa: E402
import restore_ui  # noqa: E402
import schedule  # noqa: E402
import schedule_ui  # noqa: E402
import tray  # noqa: E402
import netinfo  # noqa: E402
import version  # noqa: E402
from core import State, ui  # noqa: E402

APP_ID = "io.github.McServerManager"
APP_NAME = "Overworldly"
APP_VERSION = version.VERSION
REPO_URL = version.SOURCE_URL

# Shown in the About dialog (Details, and Legal → How this app is made).
AI_NOTE = (
    "This app is made by NickLeStrange together with Claude, an AI model by Anthropic. "
    "NickLeStrange decides what the app should do and how, and approves every change before it is "
    "published. Claude writes the code, the tests and the user guide to those instructions. AI can "
    "make mistakes, so please report anything that looks wrong. No AI runs inside the app: it "
    "doesn't send your servers, settings or anything else to Anthropic or any other AI service.")
SECURITY_NOTE = (
    "Security comes first. Changes to the computer's system settings always ask for the system "
    "password. The web portal works only on your home network, over HTTPS, with a password and an "
    "authenticator app code for each person, and permissions you choose per person. Passwords are "
    "stored only as secure hashes, server passwords and folder paths are never shown in the portal, "
    "and every change is recorded in an activity log. Claude has also reviewed the whole app "
    "looking only for security problems, and every problem found was fixed. Automated security "
    "tests check these protections every time the tests are run.")
GUIDE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "docs", "index.html")


def _icon_file():
    """The app's icon (packaging/ when run from its folder; the AppImage keeps it in
    usr/share/icons, next to the app's own usr/share/mc-server-manager)."""
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(here, "packaging", APP_ID + ".svg"),
              os.path.join(here, os.pardir, "icons", "hicolor", "scalable", "apps", APP_ID + ".svg")):
        if os.path.isfile(p):
            return os.path.normpath(p)
    return None


ICON_FILE = _icon_file()


def _release_notes():
    """What's new in this version, from CHANGELOG.md, as the About dialog's release notes."""
    items = version.changes()
    if not items:
        return ""
    return "<ul>" + "".join(f"<li>{GLib.markup_escape_text(c)}</li>" for c in items) + "</ul>"


def _about_summary(dialog, text):
    """Show a short description on the About dialog's first page, under the version.

    libadwaita only shows the description (comments) on the Details page, so this puts a label
    after the version button. If a later libadwaita lays the page out differently, nothing is
    added (the full description is still under Details)."""
    def find(w):
        if isinstance(w, Gtk.Button) and w.has_css_class("app-version"):
            return w
        c = w.get_first_child()
        while c:
            r = find(c)
            if r:
                return r
            c = c.get_next_sibling()
        return None
    version = find(dialog)
    box = version.get_parent() if version else None
    if not isinstance(box, Gtk.Box):
        return
    label = Gtk.Label(label=text, wrap=True, justify=Gtk.Justification.CENTER, max_width_chars=48,
                      margin_top=6, margin_bottom=6, css_classes=["dimmed"])
    box.insert_child_after(label, version)

CSS = """
.state-pill { border-radius: 999px; padding: 6px 16px; font-weight: 800; }
.state-stopped { background: alpha(currentColor, 0.12); }
.state-running { background: rgba(46, 194, 126, 0.22); }
.state-busy { background: rgba(229, 165, 10, 0.25); }
.player-count { font-size: 22pt; font-weight: 800; }
.status-card { padding: 12px 16px; }
.console-view { padding: 8px; }
.console-view text { background: transparent; }
"""

# --------------------------------------------------------------------------
# Server commands offered in the command picker
# --------------------------------------------------------------------------


class Arg:
    """One argument of a command in the command picker (the drop-down above the command box).

    kind is "text", "int", "player" (an entry with a player list button) or "choice" (a drop-down
    of options). Optional arguments are left out of the built command when empty; width is the
    entry's width in characters.
    """
    def __init__(self, name, kind="text", required=True, options=None, width=12):
        """Store the argument's description (see the class docstring)."""
        self.name, self.kind, self.required = name, kind, required
        self.options, self.width = options or [], width


class Cmd:
    """One entry of the command picker.

    label is what the drop-down shows, base the command word ("say"; None for "Custom command…",
    which leaves the box alone), args the Arg list, desc the help text under the picker and ed
    the edition it works on: "java", "bedrock" or "both".
    """
    def __init__(self, label, base, args=(), desc="", ed="both"):
        """Store the command's description (see the class docstring)."""
        self.label, self.base, self.args, self.desc, self.ed = label, base, list(args), desc, ed


# Values offered by the picker's drop-downs.
GAMEMODES_J = ["survival", "creative", "adventure", "spectator"]
GAMEMODES_B = ["survival", "creative", "adventure", "spectator"]
DIFFICULTIES = ["peaceful", "easy", "normal", "hard"]

# The command picker's entries. ed limits a command to one edition.
COMMANDS = [
    Cmd("Custom command…", None, desc="Type any server command in the box below and press Send."),
    Cmd("say — broadcast a message", "say", [Arg("message", width=40)],
        "Sends a message to every player."),
    Cmd("tell — private message", "tell", [Arg("player", "player"), Arg("message", width=30)],
        "Sends a private message to one player."),
    Cmd("list — show online players", "list", desc="Lists online players (also refreshes the player count)."),
    Cmd("op — make operator", "op", [Arg("player", "player")], "Gives a player operator (admin) rights."),
    Cmd("deop — remove operator", "deop", [Arg("player", "player")], "Removes operator rights."),
    Cmd("kick — kick a player", "kick", [Arg("player", "player"), Arg("reason", required=False, width=24)],
        "Disconnects a player from the server."),
    Cmd("ban — ban a player", "ban", [Arg("player", "player"), Arg("reason", required=False, width=24)],
        "Bans a player.", ed="java"),
    Cmd("pardon — unban a player", "pardon", [Arg("player", "player")], "Removes a player's ban.", ed="java"),
    Cmd("ban-ip — ban an IP address", "ban-ip", [Arg("ip or player", "player")], "Bans an IP address.", ed="java"),
    Cmd("pardon-ip — unban an IP", "pardon-ip", [Arg("ip")], "Removes an IP ban.", ed="java"),
    Cmd("whitelist add", "whitelist add", [Arg("player", "player")], "Adds a player to the whitelist.", ed="java"),
    Cmd("whitelist remove", "whitelist remove", [Arg("player", "player")],
        "Removes a player from the whitelist.", ed="java"),
    Cmd("whitelist on/off/list", "whitelist", [Arg("action", "choice", options=["on", "off", "list", "reload"])],
        "Turns the whitelist on/off or lists it.", ed="java"),
    Cmd("allowlist add", "allowlist add", [Arg("player", "player")], "Adds a player to the allowlist.",
        ed="bedrock"),
    Cmd("allowlist remove", "allowlist remove", [Arg("player", "player")],
        "Removes a player from the allowlist.", ed="bedrock"),
    Cmd("allowlist on/off/list", "allowlist", [Arg("action", "choice", options=["on", "off", "list", "reload"])],
        "Turns the allowlist on/off or lists it.", ed="bedrock"),
    Cmd("gamemode — change a player's mode", "gamemode",
        [Arg("mode", "choice", options=GAMEMODES_J), Arg("player", "player")],
        "Changes the game mode of a player."),
    Cmd("defaultgamemode", "defaultgamemode", [Arg("mode", "choice", options=GAMEMODES_J)],
        "Sets the game mode for new players."),
    Cmd("difficulty", "difficulty", [Arg("level", "choice", options=DIFFICULTIES)], "Sets the world difficulty."),
    Cmd("time set", "time set", [Arg("time", "choice", options=["day", "noon", "night", "midnight", "sunrise", "sunset"])],
        "Sets the time of day."),
    Cmd("weather", "weather", [Arg("type", "choice", options=["clear", "rain", "thunder"])], "Changes the weather."),
    Cmd("tp — teleport to player", "tp", [Arg("player", "player"), Arg("destination player", "player")],
        "Teleports a player to another player."),
    Cmd("tp — teleport to coordinates", "tp", [Arg("player", "player"), Arg("x y z", width=16)],
        "Teleports a player to coordinates, e.g. 100 64 -200."),
    Cmd("give — give an item", "give",
        [Arg("player", "player"), Arg("item", width=20), Arg("amount", "int", required=False, width=5)],
        "Gives an item, e.g. diamond or minecraft:oak_log."),
    Cmd("clear — clear inventory", "clear", [Arg("player", "player"), Arg("item", required=False)],
        "Clears items from a player's inventory."),
    Cmd("kill", "kill", [Arg("target", "player")], "Kills a player or entities (e.g. @e[type=zombie])."),
    Cmd("effect give", "effect give",
        [Arg("player", "player"), Arg("effect", width=16), Arg("seconds", "int", required=False, width=5)],
        "Gives a status effect, e.g. speed or night_vision.", ed="java"),
    Cmd("effect", "effect",
        [Arg("player", "player"), Arg("effect", width=16), Arg("seconds", "int", required=False, width=5)],
        "Gives a status effect, e.g. speed or night_vision.", ed="bedrock"),
    Cmd("gamerule", "gamerule", [Arg("rule", width=22), Arg("value", required=False, width=10)],
        "Shows or changes a game rule. Leave value empty to see the current value."),
    Cmd("setworldspawn", "setworldspawn", [Arg("x y z", required=False, width=16)], "Sets the world spawn point."),
    Cmd("spawnpoint", "spawnpoint", [Arg("player", "player"), Arg("x y z", required=False, width=16)],
        "Sets a player's spawn point."),
    Cmd("summon", "summon", [Arg("entity", width=18), Arg("x y z", required=False, width=16)],
        "Summons an entity, e.g. lightning_bolt."),
    Cmd("save-all — save the world now", "save-all", desc="Saves the world to disk.", ed="java"),
    Cmd("save-off / save-on", "", [Arg("command", "choice", options=["save-off", "save-on"])],
        "Disables/enables automatic saving.", ed="java"),
    Cmd("seed — show world seed", "seed", desc="Shows the world seed.", ed="java"),
    Cmd("reload", "reload", desc="Reloads data packs (Java) or functions/scripts (Bedrock)."),
    Cmd("help", "help", desc="Lists all server commands."),
]



def fallback_grammar():
    """The commands above, in completion's grammar: used until (or if) a Java server can't
    export its own command list."""
    lines = []
    for c in COMMANDS:
        if not c.base or c.ed == "bedrock":
            continue
        parts = [c.base]
        for a in c.args:
            if a.kind == "choice":
                t = "|".join(a.options)
            elif a.kind == "player":
                t = "target"
            elif a.kind == "int":
                t = "int"
            elif a.name == "x y z":
                t = "pos"
            elif a.name in ("message", "reason"):
                t = "text"
            elif a.name == "item":
                t = "item"
            else:
                t = "string"
            name = a.name.replace(" ", "_")
            parts.append(f"<{name}:{t}>" if a.required else f"[{name}:{t}]")
        lines.append(" ".join(parts))
    return "\n".join(lines + ["save-off", "save-on", "stop"])


# --------------------------------------------------------------------------
# server.properties presentation hints
# --------------------------------------------------------------------------

GENERAL_KEYS = {
    "java": ["motd", "gamemode", "difficulty", "max-players", "hardcore", "pvp", "online-mode",
             "white-list", "enforce-whitelist", "level-name", "level-seed", "level-type",
             "view-distance", "simulation-distance", "spawn-protection", "server-port"],
    "bedrock": ["server-name", "gamemode", "force-gamemode", "difficulty", "allow-cheats",
                "max-players", "online-mode", "allow-list", "level-name", "level-seed",
                "view-distance", "tick-distance", "default-player-permission-level",
                "server-port", "server-portv6"],
}

LABELS = {
    "motd": "Message of the day", "pvp": "PvP (players can hurt each other)",
    "online-mode": "Online mode", "white-list": "Whitelist", "allow-list": "Allowlist",
    "enforce-whitelist": "Enforce whitelist", "level-name": "World name", "level-seed": "World seed",
    "level-type": "World type", "server-portv6": "Server port (IPv6)", "server-name": "Server name",
    "allow-cheats": "Allow cheats", "max-players": "Max players", "view-distance": "View distance",
    "simulation-distance": "Simulation distance", "tick-distance": "Tick distance",
    "spawn-protection": "Spawn protection radius", "op-permission-level": "Operator permission level",
    "server-ip": "Server IP (bind address)", "enable-rcon": "Enable RCON",
    "enable-query": "Enable query", "player-idle-timeout": "Idle kick timeout (minutes)",
}

DESCS = {
    "motd": "Shown under the server name in the multiplayer list.",
    "gamemode": "Game mode for new players.",
    "difficulty": "World difficulty.",
    "max-players": "Maximum number of players online at once.",
    "hardcore": "Players are set to spectator mode when they die.",
    "pvp": "Allow players to damage each other.",
    "online-mode": "Check players against Microsoft accounts. Keep on unless you know why.",
    "white-list": "Only players on the whitelist can join.",
    "enforce-whitelist": "Kick players not on the whitelist when it is reloaded.",
    "level-name": "Folder name of the world. A new name creates a new world.",
    "level-seed": "Seed for generating a new world. Empty = random.",
    "level-type": "Generator used when creating a new world.",
    "view-distance": "How many chunks are sent to players (3–32).",
    "simulation-distance": "How many chunks around players are actively updated.",
    "spawn-protection": "Radius around spawn where only operators can build (0 to disable).",
    "server-port": "Network port the server listens on.",
    "allow-flight": "Allow flying in survival (otherwise players may be kicked for flying).",
    "allow-nether": "Allow players to travel to the Nether.",
    "spawn-monsters": "Whether hostile mobs spawn.",
    "force-gamemode": "Force players into the default game mode when they join.",
    "op-permission-level": "Default permission level for operators (1–4).",
    "player-idle-timeout": "Kick players idle for this many minutes (0 = never).",
    "enable-command-block": "Allow command blocks to run.",
    "max-world-size": "Maximum world border radius in blocks.",
    "resource-pack": "Download link for the resource pack. Filled in by the app when you choose a pack "
                     "on the Packs tab.",
    "resource-pack-sha1": "Checksum of the resource pack. Filled in by the app from the Packs tab.",
    "require-resource-pack": "Disconnect players who decline the server's resource pack.",
}

ENUMS = {
    "gamemode": {"java": GAMEMODES_J, "bedrock": ["survival", "creative", "adventure"]},
    "difficulty": {"java": DIFFICULTIES, "bedrock": DIFFICULTIES},
    "level-type": {"java": ["minecraft:normal", "minecraft:flat", "minecraft:large_biomes",
                            "minecraft:amplified", "minecraft:single_biome_surface"]},
    "default-player-permission-level": {"bedrock": ["visitor", "member", "operator"]},
    "region-file-compression": {"java": ["deflate", "lz4", "none"]},
    "chat-restriction": {"bedrock": ["None", "Dropped", "Disabled"]},
    "server-authoritative-movement": {"bedrock": ["client-auth", "server-auth", "server-auth-with-rewind"]},
    "compression-algorithm": {"bedrock": ["zlib", "snappy"]},
}

RANGES = {
    "server-port": (1, 65535), "server-portv6": (1, 65535), "query.port": (1, 65535),
    "rcon.port": (1, 65535), "op-permission-level": (0, 4), "function-permission-level": (1, 4),
    "max-players": (1, 100000), "view-distance": (2, 96), "simulation-distance": (2, 32),
    "tick-distance": (4, 12), "spawn-protection": (0, 1000000), "player-idle-timeout": (0, 100000),
}

TEXT_KEYS = {"level-seed", "motd", "server-name", "level-name", "server-ip", "resource-pack",
             "resource-pack-sha1", "rcon.password", "resource-pack-id", "resource-pack-prompt"}


def humanize(key):
    """A readable title for a server.properties key: from LABELS, else "max-players" -> "Max
    players".
    """
    if key in LABELS:
        return LABELS[key]
    s = key.replace("-", " ").replace(".", " ").replace("_", " ")
    return s[:1].upper() + s[1:]


def fmt_duration(sec):
    """Seconds as H:MM:SS, for the uptime."""
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}"


def launch_uri(uri, on_error=None):
    """Open a file, folder or web link in the user's default app.

    xdg-open works on every desktop (it hands over to KDE's, XFCE's… own opener); gio open is
    GNOME's and is tried next. The other app's output is discarded. Browsers and file managers
    print their own messages (such as GTK's "Not loading module atk-bridge"), which would
    otherwise appear in the terminal this app was started from. The opener gets
    core.host_env(), so programs started from the AppImage don't inherit its settings.
    on_error(message) is called if it could not be opened.
    """
    env = core.host_env()
    for cmd in (["xdg-open", uri], ["gio", "open", uri]):
        try:
            p = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
            break
        except OSError:
            continue
    else:  # neither command exists: let GLib do it, with the same clean environment
        ctx = Gio.AppLaunchContext()
        for name in set(os.environ) - set(env):
            ctx.unsetenv(name)
        for name, value in env.items():
            if os.environ.get(name) != value:
                ctx.setenv(name, value)
        try:
            Gio.AppInfo.launch_default_for_uri(uri, ctx)
        except GLib.Error as e:
            if on_error:
                on_error(e.message)
        return

    def reaped(_pid, status):
        """The opener exited: collect its exit status and report a failure."""
        p.returncode = status  # collected here, so Python doesn't try again later
        if status != 0 and on_error:
            on_error("no app is set up to open it")
    GLib.child_watch_add(GLib.PRIORITY_DEFAULT, p.pid, reaped)


def open_path(path):
    """Open a local file or folder in the user's default app (usually the file manager)."""
    launch_uri(Gio.File.new_for_path(path).get_uri())


def open_guide(win, section=None):
    """Open the user guide in the web browser, at a section if given."""
    uri = Gio.File.new_for_path(GUIDE).get_uri() + (f"#{section}" if section else "")
    launch_uri(uri, lambda msg: win.toast(f"Could not open the guide ({msg}). It is in {GUIDE}"))


def confirm(parent, heading, body, ok_label, on_ok, destructive=False):
    """Ask a yes/no question in a dialog and call on_ok() if the user agrees.

    destructive=True makes the button red and Cancel the default, for actions that lose
    something.
    """
    d = Adw.AlertDialog.new(heading, body)
    d.add_response("cancel", "Cancel")
    d.add_response("ok", ok_label)
    d.set_response_appearance(
        "ok", Adw.ResponseAppearance.DESTRUCTIVE if destructive else Adw.ResponseAppearance.SUGGESTED)
    d.set_default_response("cancel" if destructive else "ok")
    d.set_close_response("cancel")
    d.connect("response", lambda _d, r: on_ok() if r == "ok" else None)
    d.present(parent)


# --------------------------------------------------------------------------
# New server dialog
# --------------------------------------------------------------------------


class NewServerDialog(Adw.Dialog):
    """The "Set up a new server" dialog.

    The user picks Java or Bedrock, a name, a version and a folder. The version lists are fetched
    by the background service when an edition is first chosen. "Download & Create" has the
    service download the official server into the folder and add it (the server.create action);
    with "Use existing server files" on, nothing is downloaded and the folder is just added.
    """
    def __init__(self, win):
        """Build the form. win: the main window, which receives the new server."""
        super().__init__(title="Set up a new server", content_width=580, content_height=700)
        self.win = win
        self._java = None        # {"latest": id, "versions": [id, …]}
        self._bedrock = None     # {"release": version, "preview": version}
        self._custom_dir = None
        self._busy = False

        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar(show_start_title_buttons=False, show_end_title_buttons=False)
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda *_: self.close())
        self.create_btn = Gtk.Button(label="Download & Create")
        self.create_btn.add_css_class("suggested-action")
        self.create_btn.connect("clicked", self._on_create)
        hb.pack_start(cancel)
        hb.pack_end(self.create_btn)
        tv.add_top_bar(hb)

        page = Adw.PreferencesPage()
        g = Adw.PreferencesGroup(title="Server")
        self.name_row = Adw.EntryRow(title="Name")
        self.name_row.set_text(self._unique_name("My Minecraft Server"))
        self.name_row.connect("changed", lambda *_: self._update_dir())
        g.add(self.name_row)

        self.ed_row = Adw.ComboRow(title="Edition", model=Gtk.StringList.new(["Java Edition", "Bedrock Edition"]))
        self.ed_row.set_subtitle("Java: PC/Mac/Linux players. Bedrock: consoles, phones, Windows.")
        self.ed_row.connect("notify::selected", lambda *_: self._on_edition())
        g.add(self.ed_row)

        self.ver_model = Gtk.StringList.new(["Loading…"])
        self.ver_row = Adw.ComboRow(title="Version", model=self.ver_model)
        g.add(self.ver_row)

        self.dir_row = Adw.ActionRow(title="Install folder")
        self.dir_row.set_subtitle_selectable(True)
        btn = Gtk.Button(label="Choose…", valign=Gtk.Align.CENTER)
        btn.connect("clicked", self._choose_dir)
        self.dir_row.add_suffix(btn)
        g.add(self.dir_row)

        self.existing_row = Adw.SwitchRow(
            title="Use existing server files",
            subtitle="Add a server already in this folder instead of downloading one")
        self.existing_row.connect("notify::active", lambda *_: self._sync_sensitivity())
        g.add(self.existing_row)
        page.add(g)

        self.java_group = Adw.PreferencesGroup(title="Java options")
        self.mem_row = Adw.SpinRow.new_with_range(512, 65536, 256)
        self.mem_row.set_title("Maximum memory (MB)")
        self.mem_row.set_subtitle("RAM the server may use. 2048–4096 MB suits most small servers.")
        self.mem_row.set_value(2048)
        self.java_group.add(self.mem_row)
        page.add(self.java_group)

        lg = Adw.PreferencesGroup(title="License")
        self.eula_row = Adw.SwitchRow(title="I agree to the Minecraft EULA",
                                      subtitle="Required by Mojang to run a Minecraft server.")
        lg.add(self.eula_row)
        link_row = Adw.ActionRow(title="Minecraft End User License Agreement")
        eula_link = Gtk.LinkButton.new_with_label(core.EULA_URL, "Read it")
        eula_link.connect("activate-link", lambda b: (launch_uri(b.get_uri()), True)[1])
        link_row.add_suffix(eula_link)
        lg.add(link_row)
        page.add(lg)

        tv.set_content(page)

        bottom = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                         margin_start=12, margin_end=12, margin_top=6, margin_bottom=12)
        self.status = Gtk.Label(xalign=0, wrap=True)
        self.status.add_css_class("dim-label")
        self.progress = Gtk.ProgressBar(visible=False)
        bottom.append(self.progress)
        bottom.append(self.status)
        tv.add_bottom_bar(bottom)

        self.set_child(tv)
        self.connect("close-attempt", self._on_close_attempt)
        self._update_dir()
        self._on_edition()

    def _unique_name(self, base):
        """base, or "base 2", "base 3"… if a server already has that name."""
        names = {s["name"] for s in self.win.cfg.servers}
        name, i = base, 2
        while name in names:
            name, i = f"{base} {i}", i + 1
        return name

    @property
    def edition(self):
        """"java" or "bedrock", as chosen in the dialog."""
        return "java" if self.ed_row.get_selected() == 0 else "bedrock"

    def _slug(self):
        """The name made safe for a folder name (letters, digits, - and _)."""
        s = re.sub(r"[^A-Za-z0-9_-]+", "-", self.name_row.get_text().strip()).strip("-")
        return s or "server"

    def _target_dir(self):
        """The folder the server goes in: the chosen one, or one named after the server."""
        return self._custom_dir or os.path.join(self.win.servers_dir, self._slug())

    def _update_dir(self):
        """Show the target folder in the folder row."""
        self.dir_row.set_subtitle(self._target_dir())

    def _choose_dir(self, *_):
        """Let the user pick the server's folder."""
        dlg = Gtk.FileDialog(title="Choose server folder")

        def done(d, res):
            """The folder dialog closed: use the chosen folder (if any)."""
            try:
                f = d.select_folder_finish(res)
            except GLib.Error:
                return
            self._custom_dir = f.get_path()
            self._update_dir()
        dlg.select_folder(self.win, None, done)

    def _sync_sensitivity(self):
        """Enable/disable rows to match the choices (an existing folder needs no version)."""
        existing = self.existing_row.get_active()
        self.ver_row.set_sensitive(not existing and not self._busy)
        self.java_group.set_visible(self.edition == "java")
        self.create_btn.set_label("Add Server" if existing else "Download & Create")

    def _set_versions(self, items):
        """Replace the version drop-down's items and select the first."""
        self.ver_model.splice(0, self.ver_model.get_n_items(), items)
        self.ver_row.set_selected(0)

    def _on_edition(self):
        """The edition changed: show its versions, fetching them the first time."""
        self._sync_sensitivity()
        self.status.set_text("")
        if self.edition == "java":
            if self._java:
                return self._fill_java()
            self._set_versions(["Loading versions…"])
            self.win.client.call("versions.java", on_done=self._got_java)
        else:
            if self._bedrock:
                return self._fill_bedrock()
            self._set_versions(["Loading versions…"])
            self.win.client.call("versions.bedrock", on_done=self._got_bedrock)

    def _got_java(self, ok, res):
        """The Java version list arrived: {"latest", "versions"} (or the reason it didn't)."""
        if not ok:
            return self._version_error(res)
        self._java = res
        if self.edition == "java":
            self._fill_java()

    def _got_bedrock(self, ok, res):
        """The Bedrock versions arrived: {"release": version, "preview": version}."""
        if not ok:
            return self._version_error(res)
        self._bedrock = res
        if self.edition == "bedrock":
            self._fill_bedrock()

    def _fill_java(self):
        """Show the Java releases, newest first, marking the latest."""
        latest = self._java["latest"]
        self._set_versions([f"{v} (latest)" if v == latest else v for v in self._java["versions"]])

    def _fill_bedrock(self):
        """Show the Bedrock release and preview builds."""
        items = []
        for ch in ("release", "preview"):
            if ch in self._bedrock:
                v = self._bedrock[ch]
                items.append(f"Latest release — {v}" if ch == "release" else f"Preview — {v}")
        self._set_versions(items)

    def _version_error(self, e):
        """Fetching the versions failed (usually no internet): say so."""
        self._set_versions(["(could not load versions)"])
        self.status.set_text(f"Could not reach the Minecraft download servers: {e}")

    def _on_close_attempt(self, *_):
        """The dialog can't close during a download; explain why."""
        if self._busy:
            self.win.toast("Please wait for the download to finish.")

    def _on_create(self, *_):
        """Check the form, then add the existing folder or download and set up the server.

        The download runs in the background with a progress bar; the dialog can't be closed
        meanwhile.
        """
        name = self.name_row.get_text().strip()
        kind = self.edition
        d = os.path.expanduser(self._target_dir())
        existing = self.existing_row.get_active()
        if not name:
            return self.status.set_text("Please enter a name.")
        if any(s["name"] == name for s in self.win.cfg.servers):
            return self.status.set_text("A server with that name already exists.")
        if any(os.path.realpath(s["dir"]) == os.path.realpath(d) for s in self.win.cfg.servers):
            return self.status.set_text("Another server already uses that folder.")
        if not self.eula_row.get_active():
            return self.status.set_text("You need to agree to the Minecraft EULA to run a server.")
        marker = "server.jar" if kind == "java" else "bedrock_server"
        if existing:
            if not os.path.isfile(os.path.join(d, marker)):
                return self.status.set_text(f"No {marker} found in {d}.")
        elif os.path.isdir(d) and os.listdir(d):
            return self.status.set_text(
                "That folder is not empty. Choose another folder or turn on “Use existing server files”.")

        params = {"name": name, "type": kind, "dir": d, "existing": existing, "eula": True,
                  "mem_max": int(self.mem_row.get_value())}
        if not existing:
            idx = self.ver_row.get_selected()
            if kind == "java":
                if not self._java:
                    return self.status.set_text("Version list not loaded yet.")
                params["version"] = self._java["versions"][idx]
            else:
                if not self._bedrock:
                    return self.status.set_text("Version list not loaded yet.")
                params["channel"] = [c for c in ("release", "preview") if c in self._bedrock][idx]

        self._busy = True
        self.set_can_close(False)
        self.create_btn.set_sensitive(False)
        self.progress.set_visible(True)
        self.status.set_text("Downloading…")
        self._sync_sensitivity()

        def finished(ok, res):
            """The service set the server up (it is in the list already), or couldn't."""
            self._busy = False
            self.set_can_close(True)
            if ok:
                self.win.server_added(res["id"])
                return self.force_close()
            self.create_btn.set_sensitive(True)
            self.progress.set_visible(False)
            self._sync_sensitivity()
            self.status.set_text(f"Setup failed: {res}")

        self.win.client.call("server.create", params, finished, self._progress)

    def _progress(self, done, total, _text=""):
        """Download progress, reported by the service."""
        if total:
            self.progress.set_fraction(done / total)
            self.status.set_text(f"Downloading… {done // 1048576} of {total // 1048576} MB")
        else:
            self.progress.pulse()
            self.status.set_text(f"Downloading… {done // 1048576} MB")


# --------------------------------------------------------------------------
# Command picker
# --------------------------------------------------------------------------


class CommandBar(Gtk.Box):
    """Pick a command from a list, fill in its arguments, and send it."""

    def __init__(self, win):
        """Build the command picker row and the command box row.

        win: the main window (gives the selected server, its command list and toasts). history is
        the list of sent commands for Up/Down; hist_pos is the position while browsing it (None =
        not).
        """
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                         margin_start=12, margin_end=12, margin_top=6, margin_bottom=12)
        self.win = win
        self.cmds = []
        self.arg_widgets = []
        self.history = []
        self.hist_pos = None

        row1 = Gtk.Box(spacing=6)
        row1.append(Gtk.Label(label="Command:"))
        self.model = Gtk.StringList()
        self.dd = Gtk.DropDown(model=self.model)
        self.dd.set_enable_search(True)
        self.dd.set_expression(Gtk.PropertyExpression.new(Gtk.StringObject, None, "string"))
        self.dd.connect("notify::selected", lambda *_: self._on_pick())
        row1.append(self.dd)
        self.args_box = Gtk.Box(spacing=6)
        row1.append(self.args_box)
        self.append(row1)

        self.desc = Gtk.Label(xalign=0, wrap=True)
        self.desc.add_css_class("dim-label")
        self.desc.add_css_class("caption")
        self.append(self.desc)

        row2 = Gtk.Box(spacing=6)
        self.entry = Gtk.Entry(hexpand=True, placeholder_text="Type a command (Tab completes), or pick one above…",
                               input_hints=Gtk.InputHints.NO_EMOJI)
        self.entry.add_css_class("monospace")
        self.entry.connect("activate", lambda *_: self.send())
        self.entry.connect("changed", lambda *_: self._on_changed())
        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_key)
        self.entry.add_controller(keys)
        focus = Gtk.EventControllerFocus()
        focus.connect("leave", lambda *_: self._hide_suggestions())
        self.entry.add_controller(focus)
        self._build_suggestions()
        row2.append(self.entry)
        self.send_btn = Gtk.Button(label="Send")
        self.send_btn.add_css_class("suggested-action")
        self.send_btn.connect("clicked", lambda *_: self.send())
        row2.append(self.send_btn)
        self.append(row2)

    def set_edition(self, ed):
        """Show the picker commands for an edition ("java" or "bedrock")."""
        self.cmds = [c for c in COMMANDS if c.ed in ("both", ed)]
        self.model.splice(0, self.model.get_n_items(), [c.label for c in self.cmds])
        self.dd.set_selected(0)
        self._on_pick()

    def _on_pick(self):
        """A command was picked: show its help text and argument fields and fill the box."""
        idx = self.dd.get_selected()
        if idx >= len(self.cmds):
            return
        cmd = self.cmds[idx]
        self.desc.set_text(cmd.desc)
        child = self.args_box.get_first_child()
        while child:
            nxt = child.get_next_sibling()
            self.args_box.remove(child)
            child = nxt
        self.arg_widgets = []
        for a in cmd.args:
            w = self._make_arg(a)
            self.args_box.append(w[0])
            self.arg_widgets.append((a, w[1]))
        if cmd.base is None:
            self._set_text("")
            self.entry.grab_focus()
        else:
            self._rebuild()

    def _make_arg(self, a):
        """Make the widget for one Arg. Returns (widget, function that gives its value)."""
        if a.kind == "choice":
            dd = Gtk.DropDown.new_from_strings(a.options)
            dd.set_tooltip_text(a.name)
            dd.connect("notify::selected", lambda *_: self._rebuild())
            return dd, lambda: a.options[dd.get_selected()]
        e = Gtk.Entry(placeholder_text=a.name + ("" if a.required else " (optional)"),
                      width_chars=a.width, input_hints=Gtk.InputHints.NO_EMOJI)
        if a.kind == "int":
            e.set_input_purpose(Gtk.InputPurpose.DIGITS)
        e.connect("changed", lambda *_: self._rebuild())
        e.connect("activate", lambda *_: self.send())
        if a.kind != "player":
            return e, lambda: e.get_text().strip()
        box = Gtk.Box()
        box.add_css_class("linked")
        box.append(e)
        mb = Gtk.MenuButton(icon_name="avatar-default-symbolic", tooltip_text="Pick an online player")

        def build_popover(button):
            """The player button's list: online players and the @a/@p/@r/@e targets."""
            pop = Gtk.Popover()
            lb = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            lb.add_css_class("boxed-list")
            ctrl = self.win.ctrl
            names = list(ctrl.players) if ctrl else []
            items = [(n, n) for n in names] + [
                ("@a  (all players)", "@a"), ("@p  (nearest player)", "@p"),
                ("@r  (random player)", "@r"), ("@e  (all entities)", "@e")]
            if not names:
                lbl = Gtk.Label(label="No players online", margin_top=6, margin_bottom=6)
                lbl.add_css_class("dim-label")
                lb.append(lbl)
            for title, val in items:
                b = Gtk.Button(label=title)
                b.add_css_class("flat")
                b.connect("clicked", lambda _b, v=val: (e.set_text(v), pop.popdown()))
                lb.append(b)
            pop.set_child(lb)
            button.set_popover(pop)
        mb.set_create_popup_func(build_popover)
        box.append(mb)
        return box, lambda: e.get_text().strip()

    def _rebuild(self):
        """Put the picked command and its argument values in the box; empty required ones show as
        <name>.
        """
        cmd = self.cmds[self.dd.get_selected()]
        if cmd.base is None:
            return
        parts = [cmd.base] if cmd.base else []
        for a, getter in self.arg_widgets:
            v = getter()
            if v:
                parts.append(v)
            elif a.required:
                parts.append(f"<{a.name}>")
        self._set_text(" ".join(parts))

    def send(self):
        """Send the command box's text to the server and remember it in the history.

        "stop" goes through the controller's own stop (so the app knows it's stopping on
        purpose). Unfilled <fields> from the picker are refused.
        """
        text = self.entry.get_text().strip()
        ctrl = self.win.ctrl
        if not text or not ctrl:
            return
        if re.search(r"<[a-z][a-z ]*>", text):
            self.win.toast("Fill in the highlighted <fields> first.")
            return
        words = text.lstrip("/").split()
        if not words:
            return
        if words[0] == "stop":
            ctrl.stop()
        elif not ctrl.send(text):
            return
        if not self.history or self.history[-1] != text:
            self.history.append(text)
        self.hist_pos = None
        cmd = self.cmds[self.dd.get_selected()]
        if cmd.base is None:
            self._set_text("")
        self._hide_suggestions()

    def _set_text(self, text):
        """Set the box's text without opening suggestions, cursor at the end."""
        self._quiet = True
        self.entry.set_text(text)
        self.entry.set_position(-1)
        self._quiet = False
        self._hide_suggestions()

    # ---- auto-complete ---------------------------------------------------
    def _build_suggestions(self):
        """Create the auto-complete popover above the box.

        _sugg is the list of (value, description) shown; _sugg_start is where in the text the
        word being completed begins. _quiet stops our own text changes from triggering
        suggestions. _navigated is True once the user has moved through the list with the arrow
        keys (so Enter picks instead of sends).
        """
        self._quiet = False
        self._pending = 0
        self._navigated = False
        self._sugg = []
        self._sugg_start = 0
        self.pop = Gtk.Popover(autohide=False, has_arrow=False, position=Gtk.PositionType.TOP,
                               can_focus=False)
        self.pop.set_parent(self.entry)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, width_request=440)
        self.usage = Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                               margin_start=8, margin_end=8, margin_top=4, margin_bottom=4)
        self.usage.add_css_class("monospace")
        self.usage.add_css_class("caption")
        box.append(self.usage)
        self.sugg_sep = Gtk.Separator()
        box.append(self.sugg_sep)
        self.sugg_sw = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, max_content_height=260,
                                          propagate_natural_height=True)
        self.sugg_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.BROWSE, can_focus=False)
        self.sugg_list.add_css_class("navigation-sidebar")
        self.sugg_list.connect("row-activated", lambda _l, row: self._accept(row.get_index()))
        self.sugg_sw.set_child(self.sugg_list)
        box.append(self.sugg_sw)
        hint = Gtk.Label(label="Tab: complete   ↑↓: choose   Esc: close", xalign=0, margin_start=8,
                         margin_bottom=4, margin_top=2)
        hint.add_css_class("dim-label")
        hint.add_css_class("caption")
        self.sugg_hint = hint
        box.append(hint)
        self.pop.set_child(box)

    def _commands(self):
        """The selected server's command tree (completion.Commands), or None.

        The first time it may be built in the background; on_ready re-runs the suggestions when
        it's done.
        """
        ctrl = self.win.ctrl
        if not ctrl:
            return None
        return self.win.cmd_provider.get(ctrl, on_ready=self._on_changed)

    def _hide_suggestions(self):
        """Close the suggestion list."""
        self._sugg = []
        self._navigated = False
        if self.pop.get_visible():
            self.pop.popdown()

    def _on_changed(self):
        """The text changed: update the suggestions once the entry is done.

        GTK sends "changed" before it moves the cursor past the new text, so the update waits for
        idle.
        """
        if self._quiet:
            return False
        self.hist_pos = None
        if not self._pending:   # after the entry has moved its cursor past the new text
            self._pending = GLib.idle_add(self._deferred_update)
        return False

    def _deferred_update(self):
        """Idle callback: update the suggestions now that the cursor is in place."""
        self._pending = 0
        self._update_suggestions()
        return False

    def _update_suggestions(self):
        """Show the completions for the word at the cursor.

        Only when the box has focus, the cursor is at the end and the text isn't empty. Each item
        shows its value and what it is; the usage of the command so far is shown at the bottom.
        """
        cmds = self._commands()
        text = self.entry.get_text()
        root = self.entry.get_root()
        focus = root.get_focus() if root else None
        focused = focus is not None and (focus == self.entry or focus.is_ancestor(self.entry))
        if not cmds or not text.strip() or self.entry.get_position() < len(text) or not focused:
            self._hide_suggestions()
            return
        ctrl = self.win.ctrl
        start, sugg, usage = cmds.complete(text, ctrl.players if ctrl else ())
        self._sugg, self._sugg_start = sugg[:80], start
        self._navigated = False
        child = self.sugg_list.get_first_child()
        while child:
            nxt = child.get_next_sibling()
            self.sugg_list.remove(child)
            child = nxt
        for value, kind in self._sugg:
            row = Gtk.Box(spacing=12, margin_start=4, margin_end=4)
            v = Gtk.Label(label=value, xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END)
            v.add_css_class("monospace")
            row.append(v)
            if kind != "literal":
                k = Gtk.Label(label=completion._label(kind))
                k.add_css_class("dim-label")
                k.add_css_class("caption")
                row.append(k)
            self.sugg_list.append(row)
            self.sugg_list.get_last_child().set_focusable(False)   # clicking keeps typing in the box
        if self._sugg:
            self.sugg_list.select_row(self.sugg_list.get_row_at_index(0))
            self.sugg_sw.get_vadjustment().set_value(0)
        self.usage.set_text(usage)
        self.usage.set_visible(bool(usage))
        self.sugg_sep.set_visible(bool(usage) and bool(self._sugg))
        self.sugg_sw.set_visible(bool(self._sugg))
        self.sugg_hint.set_visible(bool(self._sugg))
        if not self._sugg and not usage:
            self._hide_suggestions()
            return
        # point at the word being completed (the entry uses a fixed-width font)
        cw = self.entry.create_pango_layout("M").get_pixel_size()[0] or 8
        x = min(8 + cw * start, max(self.entry.get_width() - 40, 0))
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), 0, 1, 1
        self.pop.set_pointing_to(rect)
        width = self.pop.get_width() or 504
        self.pop.set_offset(width // 2 - 24, -2)    # left edge near the word, not centred on it
        if not self.pop.get_visible():
            self.pop.popup()

    def _move(self, step):
        """Move the highlight in the suggestion list up (-1) or down (+1)."""
        if not self._sugg:
            return
        row = self.sugg_list.get_selected_row()
        i = (row.get_index() if row else -1) + step
        i = max(0, min(i, len(self._sugg) - 1))
        r = self.sugg_list.get_row_at_index(i)
        self.sugg_list.select_row(r)
        self._navigated = True
        # keep the chosen row in view
        ok, bounds = r.compute_bounds(self.sugg_list)
        if ok:
            adj = self.sugg_sw.get_vadjustment()
            y, h = bounds.get_y(), bounds.get_height()
            if y < adj.get_value():
                adj.set_value(y)
            elif y + h > adj.get_value() + adj.get_page_size():
                adj.set_value(y + h - adj.get_page_size())

    def _accept(self, index=None):
        """Put a suggestion (the highlighted one by default) into the box, followed by a space."""
        if index is None:
            row = self.sugg_list.get_selected_row()
            index = row.get_index() if row else 0
        if not self._sugg or index >= len(self._sugg):
            return
        value = self._sugg[index][0]
        text = self.entry.get_text()[:self._sugg_start] + value + " "
        self._quiet = True
        self.entry.set_text(text)
        self.entry.set_position(-1)
        self._quiet = False
        self.entry.grab_focus()
        self.entry.set_position(-1)
        self._update_suggestions()     # straight on to what comes next

    def _on_key(self, _ctl, keyval, _code, state):
        """Keyboard handling for the command box.

        Tab completes (or picks the only match), Up/Down move through suggestions or the history,
        Enter picks a suggestion if one was navigated to, Escape closes the list. Returns True
        when the key was used, so GTK doesn't also handle it.
        """
        shown = self.pop.get_visible() and self._sugg
        if keyval in (Gdk.KEY_Tab, Gdk.KEY_ISO_Left_Tab) and not state & Gdk.ModifierType.CONTROL_MASK:
            if shown:
                self._accept()
            else:
                self._update_suggestions()
                if len(self._sugg) == 1:
                    self._accept(0)
            return True       # Tab never leaves the command box
        if keyval == Gdk.KEY_Escape and self.pop.get_visible():
            self._hide_suggestions()
            return True
        if shown and keyval in (Gdk.KEY_Up, Gdk.KEY_Down, Gdk.KEY_Page_Up, Gdk.KEY_Page_Down):
            self._move({Gdk.KEY_Up: -1, Gdk.KEY_Down: 1, Gdk.KEY_Page_Up: -8, Gdk.KEY_Page_Down: 8}[keyval])
            return True
        if shown and self._navigated and keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            self._accept()
            return True
        if not self.history or keyval not in (Gdk.KEY_Up, Gdk.KEY_Down):
            return False
        if self.hist_pos is None:
            self.hist_pos = len(self.history)
        self.hist_pos += -1 if keyval == Gdk.KEY_Up else 1
        self.hist_pos = max(0, min(self.hist_pos, len(self.history)))
        text = self.history[self.hist_pos] if self.hist_pos < len(self.history) else ""
        pos = self.hist_pos
        self._set_text(text)
        self.hist_pos = pos
        return True


# --------------------------------------------------------------------------
# Settings page
# --------------------------------------------------------------------------


class SettingsView(Gtk.Box):
    """The Settings tab: the server's server.properties as a searchable form, plus the app's own
    options for the server ("Manager options", such as memory and auto-start).

    Edits are collected in self.changes ({key: new value}) and only written when the user presses
    Save (or Save & Restart). self.orig holds the values as loaded, so changing a value back
    removes it from the changes. The form is rebuilt when the file changes on disk and nothing is
    being edited (maybe_reload), since Java rewrites the file when it starts.
    """
    def __init__(self, win):
        """Build the search bar and Save/Revert buttons. win: the main window."""
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.win = win
        self.ctrl = None
        self.props = None
        self.orig = {}
        self.changes = {}
        self.rows = []      # (key, row, group)

        bar = Gtk.Box(spacing=6, margin_start=12, margin_end=12, margin_top=8, margin_bottom=8)
        self.search = Gtk.SearchEntry(placeholder_text="Find a setting…", hexpand=True)
        self.search.connect("search-changed", lambda *_: self._filter())
        bar.append(self.search)
        self.revert_btn = Gtk.Button(label="Revert")
        self.revert_btn.connect("clicked", lambda *_: self.load(self.ctrl, force=True))
        self.save_btn = Gtk.Button(label="Save")
        self.save_btn.add_css_class("suggested-action")
        self.save_btn.connect("clicked", lambda *_: self.save(False))
        self.save_restart_btn = Gtk.Button(label="Save & Restart")
        self.save_restart_btn.connect("clicked", lambda *_: self.save(True))
        for b in (self.revert_btn, self.save_restart_btn, self.save_btn):
            bar.append(b)
        self.append(bar)
        self.append(Gtk.Separator())
        self.page = None

    def has_changes(self):
        """True if there are unsaved edits."""
        return bool(self.changes)

    def maybe_reload(self):
        """Reload the form if the file changed on disk and nothing is being edited."""
        if self.ctrl and not self.changes:
            p = self.ctrl.props
            if self.props is None or p.mtime != self.props.mtime:
                self.load(self.ctrl, force=True)

    def load(self, ctrl, force=False):
        """Build the form for a server (None = empty). Does nothing if it's already shown, unless
        force=True. Unsaved edits are dropped.
        """
        if ctrl is self.ctrl and not force:
            return
        self.ctrl = ctrl
        self.changes = {}
        self.rows = []
        if self.page:
            self.remove(self.page)
        self.page = Adw.PreferencesPage(vexpand=True)
        self.append(self.page)
        if ctrl is None:
            self._update_buttons()
            return
        self.props = ctrl.props
        self.orig = dict(self.props.values)
        self._build_manager_group()

        if not self.props.exists():
            g = Adw.PreferencesGroup(title="Server properties")
            r = Adw.ActionRow(title="server.properties has not been created yet",
                              subtitle="Start the server once and it will generate its settings file. "
                                       "The settings will then appear here.")
            r.set_use_markup(False)
            g.add(r)
            self.page.add(g)
        else:
            ed = ctrl.cfg["type"]
            general = [k for k in GENERAL_KEYS[ed] if k in self.props.values]
            rest = [k for k in self.props.order if k not in general]
            for title, keys in (("General", general), ("Advanced", rest)):
                if not keys:
                    continue
                g = Adw.PreferencesGroup(
                    title=title,
                    description=("Saved to server.properties. Most changes apply after a restart."
                                 if title == "General" else None))
                for k in keys:
                    row = self._make_row(k, self.props.values[k], ed)
                    g.add(row)
                    self.rows.append((k, row, g))
                self.page.add(g)
        self._filter()
        self._update_buttons()

    # -- manager-only options (stored in the app config) --
    def _build_manager_group(self):
        """The "Manager options" group: the app's own per-server settings, saved at once."""
        ctrl = self.ctrl
        cfg = ctrl.cfg
        g = Adw.PreferencesGroup(title="Manager options",
                                 description="Applied immediately. Not part of server.properties.")
        info = Adw.ActionRow(title=f"{'Java' if ctrl.is_java else 'Bedrock'} Edition {cfg.get('version') or ''}",
                             subtitle=ctrl.directory)
        info.set_use_markup(False)
        info.set_subtitle_selectable(True)
        ob = Gtk.Button(icon_name="folder-open-symbolic", valign=Gtk.Align.CENTER, tooltip_text="Open folder")
        ob.add_css_class("flat")
        ob.connect("clicked", lambda *_: open_path(ctrl.directory))
        info.add_suffix(ob)
        g.add(info)

        ar = Adw.SwitchRow(title="Restart automatically after a crash",
                           active=cfg.get("auto_restart", True))
        ar.connect("notify::active", lambda r, *_: self._set_cfg("auto_restart", r.get_active()))
        g.add(ar)

        if ctrl.is_java:
            mx = Adw.SpinRow.new_with_range(512, 131072, 256)
            mx.set_title("Maximum memory (MB)")
            mx.set_value(cfg.get("mem_max", 2048))
            mx.connect("notify::value", lambda r, *_: self._set_cfg("mem_max", int(r.get_value())))
            g.add(mx)
            mn = Adw.SpinRow.new_with_range(256, 131072, 256)
            mn.set_title("Starting memory (MB)")
            mn.set_value(cfg.get("mem_min", 1024))
            mn.connect("notify::value", lambda r, *_: self._set_cfg("mem_min", int(r.get_value())))
            g.add(mn)
            jp = Adw.EntryRow(title="Java executable (empty = detect automatically)")
            jp.set_text(cfg.get("java_path", ""))
            jp.set_show_apply_button(True)

            def apply_java(r):
                """Save the Java path the user typed and check Java again."""
                if self._set_cfg("java_path", r.get_text().strip()):
                    self.win.refresh_java_banner()
            jp.connect("apply", apply_java)
            g.add(jp)

        up = Adw.ActionRow(title="Update server software",
                           subtitle="Download the newest official release. Back up your world first.")
        ub = Gtk.Button(label="Update…", valign=Gtk.Align.CENTER)
        ub.connect("clicked", lambda *_: self.win.update_server())
        up.add_suffix(ub)
        g.add(up)

        bk = Adw.ActionRow(title="Back up world and settings",
                           subtitle="Saves a checked .tar.gz copy into the backup folder (see the Schedule tab).")
        bb = Gtk.Button(label="Back Up", valign=Gtk.Align.CENTER)
        bb.connect("clicked", lambda *_: self.win.backup_world())
        bk.add_suffix(bb)
        g.add(bk)
        rs = Adw.ActionRow(title="Restore a backup",
                           subtitle="Choose one of this server's backups and put it back.")
        rb = Gtk.Button(label="Restore…", valign=Gtk.Align.CENTER)
        rb.connect("clicked", lambda *_: self.win.open_restore())
        rs.add_suffix(rb)
        g.add(rs)
        self.page.add(g)

    def _set_cfg(self, key, val):
        """Save one of the app's per-server settings (the service checks it). True if saved."""
        return self.win.set_cfg(self.ctrl, key, val)

    # -- property rows --
    def _make_row(self, key, val, ed):
        """The form row for one server.properties key.

        true/false values get a switch, known keys with a fixed set of values a drop-down
        (ENUMS), numbers a spin button and everything else a text entry. The subtitle shows the
        key and what it does (DESCS, or the comments in Bedrock's file).
        """
        title = humanize(key)
        desc = DESCS.get(key) if ed == "java" else " ".join(self.props.desc.get(key, [])) or DESCS.get(key)
        sub = f"{key}" + (f" — {desc}" if desc else "")
        low = val.strip().lower()
        options = ENUMS.get(key, {}).get(ed)

        if low in ("true", "false") and key not in TEXT_KEYS:
            row = Adw.SwitchRow(title=title, subtitle=sub, active=(low == "true"))
            row.connect("notify::active", lambda r, *_: self._changed(key, "true" if r.get_active() else "false"))
        elif options:
            opts = list(options)
            if val not in opts:
                opts.insert(0, val)
            row = Adw.ComboRow(title=title, subtitle=sub, model=Gtk.StringList.new(opts))
            row.set_selected(opts.index(val))
            row.connect("notify::selected", lambda r, *_: self._changed(key, opts[r.get_selected()]))
        elif re.fullmatch(r"-?\d{1,9}", val.strip()) and key not in TEXT_KEYS:
            lo, hi = RANGES.get(key, (-1, 2147483647))
            row = Adw.SpinRow.new_with_range(min(lo, int(val)), max(hi, int(val)), 1)
            row.set_title(title)
            row.set_subtitle(sub)
            row.set_value(int(val))
            row.connect("notify::value", lambda r, *_: self._changed(key, str(int(r.get_value()))))
        else:
            row = Adw.EntryRow(title=f"{title}   ({key})")
            row.set_text(val)
            if desc:
                row.set_tooltip_text(desc)
            row.connect("changed", lambda r: self._changed(key, r.get_text()))
        row.set_use_markup(False)
        if isinstance(row, Adw.ActionRow):
            row.set_subtitle_lines(2)
            row.set_tooltip_text(sub)
        return row

    def _changed(self, key, val):
        """A row was edited: record it (or forget it if it's back to the saved value)."""
        if self.orig.get(key) == val:
            self.changes.pop(key, None)
        else:
            self.changes[key] = val
        self._update_buttons()

    def _update_buttons(self):
        """Enable Save/Revert to match the edits; Save & Restart only while the server runs."""
        dirty = bool(self.changes)
        has_file = bool(self.ctrl and self.props and self.props.exists())
        self.save_btn.set_sensitive(dirty and has_file)
        self.revert_btn.set_sensitive(dirty)
        running = bool(self.ctrl and self.ctrl.is_active())
        self.save_restart_btn.set_visible(running)
        self.save_restart_btn.set_sensitive(dirty and has_file)
        self.win.set_settings_dirty(dirty)

    def _filter(self):
        """Show only the rows matching the search text (and hide empty groups)."""
        q = self.search.get_text().strip().lower()
        groups = {}
        for k, row, g in self.rows:
            vis = not q or q in k.lower() or q in humanize(k).lower()
            row.set_visible(vis)
            groups[g] = groups.get(g, False) or vis
        for g, vis in groups.items():
            g.set_visible(vis)

    def save(self, restart):
        """Write the edits to server.properties, optionally restarting the server to apply them.

        If the server changed the file meanwhile it is read again first, so only our edits are
        applied.
        """
        if not self.changes or not self.ctrl:
            return
        # The service reads the file again first (Java rewrites it when it starts), so only these
        # edits are applied, and it restarts the server if asked.
        try:
            snap = self.ctrl.call_sync("server.props.save", {"changes": self.changes, "restart": restart})
        except client.ServiceError as e:
            self.win.toast(f"Could not save: {e}")
            return
        self.ctrl._props = client.RemoteProps(snap)
        self.load(self.ctrl, force=True)
        self.win.refresh_status()
        if restart:
            self.win.toast("Settings saved. Restarting server…")
        elif self.ctrl.is_active():
            self.win.toast("Settings saved. Restart the server to apply them.")
        else:
            self.win.toast("Settings saved.")


# --------------------------------------------------------------------------
# Packs page
# --------------------------------------------------------------------------


def fmt_size(n):
    """A file size as "1.5 MB" or "12 KB"."""
    return f"{n / 1048576:.1f} MB" if n >= 1048576 else f"{max(1, n // 1024)} KB"


class PacksView(Gtk.Box):
    """Add, turn on/off and remove data packs, behavior packs and resource packs."""

    def __init__(self, win):
        """Build the buttons bar and the drop target for pack files. win: the main window."""
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.win = win
        self.ctrl = None
        self.page = None
        self._busy = False
        self._refresh_pending = False

        bar = Gtk.Box(spacing=6, margin_start=12, margin_end=12, margin_top=8, margin_bottom=8)
        hint = Gtk.Label(xalign=0, hexpand=True, wrap=True,
                         label="Add pack files (.zip, .mcpack, .mcaddon) or pack folders, or drop them here. "
                               "The app works out what kind of pack each one is.")
        hint.add_css_class("dim-label")
        bar.append(hint)
        self.files_btn = Gtk.Button(child=Adw.ButtonContent(label="Add Files…", icon_name="document-open-symbolic"))
        self.files_btn.add_css_class("suggested-action")
        self.files_btn.connect("clicked", lambda *_: self._choose(False))
        self.folder_btn = Gtk.Button(child=Adw.ButtonContent(label="Add Folders…", icon_name="folder-open-symbolic"))
        self.folder_btn.connect("clicked", lambda *_: self._choose(True))
        help_btn = Gtk.Button(icon_name="help-about-symbolic", tooltip_text="How packs work (opens the guide)")
        help_btn.connect("clicked", lambda *_: open_guide(self.win, "packs-explained"))
        bar.append(help_btn)
        bar.append(self.folder_btn)
        bar.append(self.files_btn)
        self.append(bar)
        self.append(Gtk.Separator())

        drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        drop.connect("drop", self._on_drop)
        self.add_controller(drop)

    # ---- building ----------------------------------------------------------
    def load(self, ctrl, force=False):
        """Build the tab for a server (None = empty). Does nothing if it's already shown, unless
        force=True. Java gets data packs and a resource pack; Bedrock behavior and resource
        packs.
        """
        if ctrl is self.ctrl and not force:
            return
        self.ctrl = ctrl
        if self.page:
            self.remove(self.page)
        self.page = Adw.PreferencesPage(vexpand=True)
        self.append(self.page)
        if ctrl is None:
            return
        try:
            self.data = ctrl.call_sync("packs.list")
            if ctrl.is_java:
                self._build_java()
            else:
                self._build_bedrock()
        except client.ServiceError as e:
            g = Adw.PreferencesGroup(title="Packs")
            g.add(Adw.ActionRow(title="Could not read the pack folders", subtitle=str(e)))
            self.page.add(g)
        self._sync_buttons()

    def refresh(self):
        """Rebuild soon (not from inside a widget's own signal handler)."""
        if self._refresh_pending:
            return
        self._refresh_pending = True

        def do():
            """Rebuild the tab (once, however many refreshes were asked for)."""
            self._refresh_pending = False
            self.load(self.ctrl, force=True)
            return False
        GLib.idle_add(do)

    def _sync_buttons(self):
        """Disable the add buttons while packs are being added."""
        ok = bool(self.ctrl) and not self._busy
        self.files_btn.set_sensitive(ok)
        self.folder_btn.set_sensitive(ok)

    def _rel(self, path):
        """A path relative to the server's folder, for showing."""
        return os.path.relpath(path, self.ctrl.directory)

    def _empty_row(self, text):
        """A greyed-out row such as "No data packs yet"."""
        r = Adw.ActionRow(title=text)
        r.add_css_class("dim-label")
        return r

    def _bulk_button(self, kind, title, items, key):
        """The "Remove Several…" button above a list of packs (kind: "datapack", "rp" or
        "bedrock"; key(item) is what packs.remove_many needs: its name, or its uuid)."""
        b = Gtk.Button(label="Remove Several…", valign=Gtk.Align.CENTER, sensitive=len(items) > 1,
                       tooltip_text="Choose several packs to remove at once")
        b.add_css_class("flat")
        b.connect("clicked", lambda *_: self._bulk_dialog(kind, title, items, key))
        return b

    def _bulk_dialog(self, kind, title, items, key):
        """Choose packs to remove together. Those made for another Minecraft version are ticked
        to begin with."""
        if not self._guard():
            return
        d = Adw.AlertDialog.new(f"Remove {title}", "Tick the packs to remove. They're moved to the trash.")
        checks = {}
        lb = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        lb.add_css_class("boxed-list")
        for it in items:
            cb = Gtk.CheckButton(active=bool(it.get("warning")), valign=Gtk.Align.CENTER)
            row = Adw.ActionRow(title=it["name"], subtitle="⚠ Made for another Minecraft version" if it.get("warning") else "")
            row.set_use_markup(False)
            row.add_prefix(cb)
            row.set_activatable_widget(cb)
            lb.append(row)
            checks[key(it)] = cb
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, propagate_natural_height=True,
                                    max_content_height=380, child=lb)
        picks = Gtk.Box(spacing=6, halign=Gtk.Align.CENTER, margin_bottom=8)

        def select(want):
            """Tick the packs want(item) says, untick the rest."""
            for it in items:
                checks[key(it)].set_active(want(it))
        if any(it.get("warning") for it in items):
            picks.append(self._small_btn("Made for Another Version", lambda: select(lambda it: bool(it.get("warning")))))
        picks.append(self._small_btn("All", lambda: select(lambda it: True)))
        picks.append(self._small_btn("None", lambda: select(lambda it: False)))
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(picks)
        box.append(scroll)
        d.set_extra_child(box)
        d.add_response("cancel", "Cancel")
        d.add_response("remove", "Remove")
        d.set_response_appearance("remove", Adw.ResponseAppearance.DESTRUCTIVE)
        d.set_default_response("cancel")
        d.set_close_response("cancel")

        def update(*_):
            """The Remove button says how many, and only works with at least one ticked."""
            n = sum(cb.get_active() for cb in checks.values())
            d.set_response_label("remove", f"Remove {n}" if n else "Remove")
            d.set_response_enabled("remove", n > 0)
        for cb in checks.values():
            cb.connect("toggled", update)
        update()
        d.connect("response", lambda _d, r: r == "remove" and self._remove_many(
            kind, [k for k, cb in checks.items() if cb.get_active()]))
        d.present(self.win)

    @staticmethod
    def _small_btn(label, cb):
        """A small flat button for the pack chooser."""
        b = Gtk.Button(label=label)
        b.add_css_class("pill")
        b.add_css_class("small")
        b.connect("clicked", lambda *_: cb())
        return b

    def _remove_many(self, kind, keys):
        """Remove the chosen packs together (one data pack reload at the end)."""
        if not keys or not self._guard():
            return
        params = {"kind": kind, "uuids" if kind == "bedrock" else "names": keys}
        r = self._do("packs.remove_many", params)
        if not r:
            return
        n = len(r["removed"])
        msg = f"Removed {n} pack{'' if n == 1 else 's'}"
        if r.get("applies"):
            self._datapacks_toast(msg, r["applies"])
        elif kind == "bedrock" and n:
            self._applied_at_start(msg)
        else:
            self.win.toast(msg + ".")
        if r.get("problems"):
            self.win.toast(" ".join(r["problems"])[:300])

    def _add_pack(self, group, row, warning):
        """Add a pack's row to the group, with its warning (made for another Minecraft version)
        on a row of its own right underneath."""
        group.add(row)
        if warning:
            box = Gtk.Box(spacing=8, margin_start=12, margin_end=12, margin_top=6, margin_bottom=8)
            box.append(Gtk.Image(icon_name="dialog-warning-symbolic", valign=Gtk.Align.START))
            lbl = Gtk.Label(label=warning, xalign=0, wrap=True, hexpand=True)
            lbl.add_css_class("caption")
            box.append(lbl)
            box.add_css_class("warning")
            w = Adw.PreferencesRow(child=box, activatable=False, focusable=False)
            w.set_tooltip_text(warning)
            group.add(w)

    def _pack_row(self, title, subtitle, on=None, on_toggle=None, on_remove=None):
        """A row for one pack, with an on/off switch and a remove button when the callbacks are
        given.
        """
        row = Adw.ActionRow(title=title, subtitle=subtitle)
        row.set_use_markup(False)
        row.set_subtitle_lines(2)
        row.set_tooltip_text(subtitle)
        if on_toggle:
            sw = Gtk.Switch(active=on, valign=Gtk.Align.CENTER, tooltip_text="Turn this pack on or off")
            sw.connect("notify::active", lambda s, *_: on_toggle(s.get_active()))
            row.add_suffix(sw)
            row.set_activatable_widget(sw)
        if on_remove:
            rb = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER,
                            tooltip_text="Remove this pack (moved to the trash)")
            rb.add_css_class("flat")
            rb.connect("clicked", lambda *_: on_remove())
            row.add_suffix(rb)
        return row

    def _build_java(self):
        """The Java sections: data packs (on/off/remove) and the resource pack sent to players."""
        d = self.data

        g = Adw.PreferencesGroup(
            title="Data packs",
            description=f"Kept in {self._rel(d['datapack_dir'])}. Packs you turn off move to "
                        f"{self._rel(d['disabled_dir'])}. While the server runs, changes apply at once "
                        "(the app runs /reload); otherwise at the next start. Packs that change world "
                        "generation only affect new worlds and chunks nobody has visited yet.")
        items = d["datapacks"]
        g.set_header_suffix(self._bulk_button("datapack", "Data Packs", items, lambda it: it["name"]))
        if not items:
            g.add(self._empty_row("No data packs yet"))
        for it in items:
            sub = it["desc"] or ("zip file" if it["zip"] else "folder")
            warning = packs.warning_note(it.get("warning"), it["enabled"], it.get("forced"))
            self._add_pack(g, self._pack_row(it["name"], sub, it["enabled"],
                                             lambda on, it=it: self._toggle_datapack(it, on),
                                             lambda it=it: self._remove(it["name"], lambda: self._remove_datapack(it))),
                           warning)
        self.page.add(g)

        g = Adw.PreferencesGroup(
            title="Resource pack",
            description="A Java server can't install a resource pack: it sends players a download link "
                        "when they join, and only one pack. Pick the pack to send. "
                        "This takes effect the next time the server starts.")
        rps = d["rps"]
        g.set_header_suffix(self._bulk_button("rp", "Resource Packs", rps, lambda it: it["name"]))
        none_btn = Gtk.CheckButton(active=not any(r["active"] for r in rps), valign=Gtk.Align.CENTER)
        none_row = Adw.ActionRow(title="No resource pack", subtitle="Players use their own packs.")
        none_row.add_prefix(none_btn)
        none_row.set_activatable_widget(none_btn)
        none_btn.connect("toggled", lambda b: b.get_active() and self._set_active_rp(""))
        g.add(none_row)
        for r in rps:
            sub = " · ".join(x for x in (r["desc"], fmt_size(r["size"])) if x)
            row = self._pack_row(r["name"], sub,
                                 on_remove=lambda r=r: self._remove(r["name"], lambda: self._remove_rp(r)))
            cb = Gtk.CheckButton(active=r["active"], valign=Gtk.Align.CENTER, group=none_btn)
            cb.connect("toggled", lambda b, n=r["name"]: b.get_active() and self._set_active_rp(n))
            row.add_prefix(cb)
            row.set_activatable_widget(cb)
            w = r.get("warning")
            self._add_pack(g, row, w and w + " Players are told it may not work; you can still send it.")
        self.page.add(g)
        self._build_java_sending()

    def _build_java_sending(self):
        """The "How players download it" section for the Java resource pack.

        Either this computer serves the file over HTTP (packs.PackHost, on rp_port) or the user
        gives their own download link. Also whether players must accept the pack.
        """
        cfg, d = self.ctrl.cfg, self.data
        host = cfg.get("rp_mode", "host") == "host"
        g = Adw.PreferencesGroup(title="How players download it")
        mode = Adw.ComboRow(title="Download from", model=Gtk.StringList.new(
            ["This computer (the app shares the file)", "My own download link"]))
        mode.set_selected(0 if host else 1)
        mode.connect("notify::selected", lambda r, *_: (
            self._set_cfg("rp_mode", "host" if r.get_selected() == 0 else "url"), self.refresh()))
        g.add(mode)
        if host:
            port = Adw.SpinRow.new_with_range(1024, 65535, 1)
            port.set_title("Port for sharing the pack (TCP)")
            port.set_value(d["host_port"])
            port.connect("notify::value", lambda r, *_: self._set_cfg("rp_port", int(r.get_value())))
            g.add(port)
            addr = Adw.EntryRow(title=f"Address players use (empty = this computer's LAN address, {d['lan_ip']})")
            addr.set_text(cfg.get("rp_address", ""))
            addr.set_show_apply_button(True)
            addr.connect("apply", lambda r: (self._set_cfg("rp_address", r.get_text().strip()), self.refresh()))
            g.add(addr)
            p = d["host_port"]
            info = Adw.ActionRow(
                title=f"Players download from http://{d['host_address']}:{p}/…",
                subtitle=f"Shared only while the server runs. For players outside your network, forward TCP "
                         f"port {p} on your router and set the address to your public IP or domain name. "
                         f"If the ufw firewall is enabled: sudo ufw allow {p}/tcp")
            info.set_use_markup(False)
            info.set_subtitle_lines(4)
            info.set_subtitle_selectable(True)
            g.add(info)
        else:
            url = Adw.EntryRow(title="Direct download link to the same .zip file")
            url.set_text(cfg.get("rp_url", ""))
            url.set_show_apply_button(True)
            url.connect("apply", lambda r: self._set_cfg("rp_url", r.get_text().strip()))
            g.add(url)
            info = Adw.ActionRow(
                title="Upload the chosen pack somewhere that gives a direct link",
                subtitle="The link must download the exact file chosen above: the app sends players its "
                         "checksum, and a different file will be rejected.")
            info.set_subtitle_lines(3)
            g.add(info)
        g.add(self._prop_switch("require-resource-pack", "Players must accept the pack",
                                "Players who decline it are disconnected."))
        self.page.add(g)

    def _build_bedrock(self):
        """The Bedrock sections: behavior packs and resource packs in the active world."""
        for kind, title, desc in (
                (packs.BEHAVIOR, "Behavior packs",
                 "Bedrock's version of data packs. Kept in behavior_packs and listed in the world's "
                 "world_behavior_packs.json. Restart the server to apply changes. Packs that need "
                 "experiments (such as Beta APIs) only work in a world created with those turned on."),
                (packs.RESOURCE, "Resource packs",
                 "Kept in resource_packs and listed in the world's world_resource_packs.json. The server "
                 "sends them to players when they join. Restart the server to apply changes.")):
            g = Adw.PreferencesGroup(title=title, description=desc)
            items = self.data["behavior" if kind == packs.BEHAVIOR else "resource"]
            g.set_header_suffix(self._bulk_button("bedrock", title.title(), items, lambda it: it["uuid"]))
            if not items:
                g.add(self._empty_row(f"No {title.lower()} yet"))
            for it in items:
                ver = ".".join(map(str, it["version"]))
                if it["missing"]:
                    sub = f"Missing: its folder {it['folder']} was deleted. Remove it from the list."
                    row = self._pack_row(it["name"], sub, on_remove=lambda it=it: self._remove_bedrock(it))
                    row.add_css_class("error")
                else:
                    sub = " · ".join(x for x in (it["desc"], f"version {ver}") if x)
                    row = self._pack_row(
                        it["name"], sub, it.get("enabled", True),
                        lambda on, it=it: self._toggle_bedrock(it, on),
                        lambda it=it: self._remove(it["name"], lambda: self._remove_bedrock(it)))
                    self._add_pack(g, row, packs.warning_note(it.get("warning"), it.get("enabled", True), it.get("forced")))
                    continue
                g.add(row)
            if kind == packs.RESOURCE:
                g.add(self._prop_switch("texturepack-required", "Players must accept resource packs",
                                        "Players who decline them can't join."))
            self.page.add(g)

    def _prop_switch(self, key, title, subtitle):
        """A switch row bound to a true/false key in server.properties, saved at once."""
        c = self.ctrl
        val = (c.props.get(key) or "false").strip().lower() == "true"
        row = Adw.SwitchRow(title=title, subtitle=f"{subtitle} ({key} in server.properties)", active=val)

        def changed(r, *_):
            """Save the switch's value to server.properties."""
            try:
                snap = c.call_sync("server.props.save", {"changes": {key: "true" if r.get_active() else "false"}})
            except client.ServiceError as e:
                self.refresh()
                return self.win.toast(f"Could not save: {e}")
            c._props = client.RemoteProps(snap)
            self.win.settings.maybe_reload()
            self._applied_at_start()
        row.connect("notify::active", changed)
        return row

    # ---- actions -----------------------------------------------------------
    # The changes themselves are made by the background service (the packs.* actions); these
    # ask for them and say how they apply.
    def _set_cfg(self, key, val):
        """Save one of the app's per-server settings (the service checks it)."""
        self.win.set_cfg(self.ctrl, key, val)

    def _do(self, name, params):
        """Run a pack action; on refusal show why. Returns its answer, or None. The tab is redrawn
        either way."""
        try:
            return self.ctrl.call_sync(name, params)
        except client.ServiceError as e:
            self.win.toast(str(e))
            return None
        finally:
            self.refresh()

    def _guard(self):
        """True if packs can be changed now; otherwise explain and redraw the tab."""
        if not self.ctrl:
            return False
        if self.ctrl.state == State.BUSY or self._busy:
            self.win.toast("Wait for the current task to finish.")
            self.refresh()
            return False
        return True

    def _applied_at_start(self, what="Saved"):
        """Tell the user a change takes effect at the next start (or restart)."""
        if self.ctrl.is_active():
            self.win.toast(f"{what}. Restart the server to apply it.")
        else:
            self.win.toast(f"{what}. It applies when the server starts.")

    def _datapacks_toast(self, msg, how):
        """Say how a data pack change applies (how: the service's answer)."""
        if how == "reloaded":
            self.win.toast(msg + ". Data packs reloaded.")
        elif how == "later":
            self.win.toast(msg + ". Run reload once the server is up.")
        elif how == "start":
            self.win.toast(msg + ". It applies when the server starts.")
        else:
            self.win.toast(msg + ".")

    def _toggle_datapack(self, item, on):
        """Turn a Java data pack on or off (by moving it in or out of the datapacks folder)."""
        if self._guard():
            how = self._do("packs.datapack.set", {"name": item["name"], "on": on})
            if how:
                self._datapacks_toast(f"Data pack {item['name']} turned {'on' if on else 'off'}", how)

    def _remove(self, name, do):
        """Ask before removing a pack; do() removes it."""
        if self._guard():
            confirm(self.win, f"Remove {name}?", "The pack is moved to the trash.", "Remove", do, destructive=True)

    def _remove_datapack(self, item):
        """Move a data pack to the trash and apply the change."""
        how = self._do("packs.datapack.remove", {"name": item["name"]})
        if how:
            self._datapacks_toast(f"Data pack {item['name']} removed", how)

    def _set_active_rp(self, name):
        """Choose the resource pack sent to Java players ("" = none)."""
        if not self.ctrl or (self.ctrl.cfg.get("rp_active") or "") == name:
            return
        if self._do("packs.rp.active", {"name": name}):
            self._applied_at_start(f"Resource pack set to {name}" if name else "Resource pack turned off")

    def _remove_rp(self, item):
        """Move a Java resource pack to the trash (and stop sending it if it was chosen)."""
        self._do("packs.rp.remove", {"name": item["name"]})

    def _toggle_bedrock(self, item, on):
        """Turn a Bedrock pack on or off in the active world."""
        if self._guard():
            msg = f"{item['name']} turned {'on' if on else 'off'}"
            if self._do("packs.bedrock.set", {"uuid": item["uuid"], "on": on}):
                self._applied_at_start(msg)

    def _remove_bedrock(self, item):
        """Remove a Bedrock pack from the world and move its files to the trash."""
        if self._guard() and self._do("packs.bedrock.remove", {"uuid": item["uuid"]}):
            self._applied_at_start(f"{item['name']} removed")

    # ---- adding packs --------------------------------------------------------
    def _choose(self, folders):
        """Open a file dialog to add pack files (folders=False) or pack folders (folders=True)."""
        dlg = Gtk.FileDialog(title="Add pack folders" if folders else "Add pack files")
        if not folders:
            f = Gtk.FileFilter(name="Packs (.zip, .mcpack, .mcaddon)")
            for ext in ("zip", "mcpack", "mcaddon"):
                f.add_suffix(ext)
            store = Gio.ListStore.new(Gtk.FileFilter)
            store.append(f)
            dlg.set_filters(store)
            dlg.set_default_filter(f)

        def done(d, res):
            """The dialog closed: import what was chosen."""
            try:
                files = d.select_multiple_folders_finish(res) if folders else d.open_multiple_finish(res)
            except GLib.Error:
                return
            self.import_paths([f.get_path() for f in files if f.get_path()])
        if folders:
            dlg.select_multiple_folders(self.win, None, done)
        else:
            dlg.open_multiple(self.win, None, done)

    def _on_drop(self, _target, value, _x, _y):
        """Files were dropped on the tab: import them."""
        self.import_paths([f.get_path() for f in value.get_files() if f.get_path()])
        return True

    def import_paths(self, paths):
        """Add pack files or folders to the server, in the background.

        The service (packs.import) works out what each one is (data pack, resource pack, behavior
        pack, .mcaddon with several), copies it into place and adds Bedrock packs to the world's
        pack lists.
        """
        c = self.ctrl
        if not paths or not self._guard():
            return
        self._busy = True
        self._sync_buttons()
        self.win.toast("Adding packs…")

        def done(ok, res):
            """The service added what it could: say what, and any problems."""
            self._busy = False
            if not ok:
                self._sync_buttons()
                return self.win.toast(f"Adding packs failed: {res}")
            added, problems = res["added"], res["problems"]
            counts = {}
            for kind, _ in added:
                counts[kind] = counts.get(kind, 0) + 1
            parts = [f"{n} {packs.KIND_LABEL[k]}{'s' if n > 1 else ''}" for k, n in counts.items()]
            msg = ("Added " + ", ".join(parts)) if parts else "No packs added"
            if problems:
                msg += f" · {len(problems)} problem{'s' if len(problems) > 1 else ''} (see the Console)"
            if res["reloaded"]:
                msg += " · data packs reloaded"
            elif res["bedrock"] and c.is_active():
                msg += " · restart the server to apply"
            elif counts.get(packs.RESOURCE) and c.is_java:
                msg += " · choose which resource pack to send below"
            self.win.toast(msg)
            if c is self.ctrl:
                self.load(self.ctrl, force=True)
            else:
                self._sync_buttons()
        if not self.win.spool:
            return c.call("packs.import", {"paths": paths}, done)

        # The system service can't read your home folder: copy the files to its incoming folder.
        def staged(copies):
            """Copied: now the service adds them (and then deletes the copies)."""
            c.call("packs.import", {"paths": copies},
                   lambda ok, res: (done(ok, res), ok or shutil.rmtree(os.path.dirname(copies[0]), ignore_errors=True)))
        core.run_async(lambda: client.stage_files(paths, self.win.spool), staged,
                       lambda e: done(False, f"Could not copy the files: {e}"))


# --------------------------------------------------------------------------
# Server resources panel (right of the console)
# --------------------------------------------------------------------------

CPU_COLOR = (0.21, 0.52, 0.89)     # blue
MEM_COLOR = (0.18, 0.76, 0.49)     # green
IN_COLOR = (0.90, 0.47, 0.13)      # orange: received
OUT_COLOR = (0.57, 0.33, 0.80)     # purple: sent
RATE_STEPS = [n * 1024 for n in (1, 10, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 25000, 50000,
                                 100000, 250000, 1000000)]
GiB = 1024 ** 3


def _nice_ceiling(value, steps):
    """The first of steps that is at least value (a round top for a graph's scale)."""
    for s in steps:
        if value <= s:
            return s
    return steps[-1] if steps else value


def _rgba(rgb, alpha=1.0):
    """A Gdk.RGBA from an (r, g, b) tuple of 0–1 floats and an alpha."""
    c = Gdk.RGBA()
    c.red, c.green, c.blue, c.alpha = rgb[0], rgb[1], rgb[2], alpha
    return c


def _rect(x, y, w, h):
    """A Graphene.Rect, with negative sizes clamped to 0."""
    return Graphene.Rect().init(x, y, max(w, 0), max(h, 0))


class Graph(Gtk.Widget):
    """A small graph that scrolls sideways: the newest sample is on the right."""

    def __init__(self, color, fmt, height=64):
        """color: the line colour (r, g, b). fmt(value): text for the value labels. height in
        pixels.
        """
        super().__init__(height_request=height, hexpand=True)
        self.color, self.fmt = color, fmt
        self.points = []      # [(monotonic time, value)]
        self.top = 1          # value at the top of the graph
        self.limit = None     # dashed line (Java maximum memory)
        self.more = []        # other lines: [(color, points)]

    def set_data(self, points, top, limit=None, more=()):
        """Show new samples and redraw.

        points: [(time.monotonic(), value)]; top: the value at the top of the graph; limit: draw
        a dashed line at this value (Java's maximum memory), or None; more: other lines to draw
        over the first, [(color, points)].
        """
        self.points, self.top, self.limit, self.more = points, max(top, 1e-9), limit, list(more)
        self.queue_draw()

    def do_snapshot(self, sn):
        """Draw the graph with GTK's scene graph (Gsk paths, no cairo).

        The last core.STATS_SECONDS seconds fill the width. A filled area under a line is drawn
        for each run of samples; a gap of more than three sample intervals (server stopped)
        breaks the line.
        """
        w, h = self.get_width(), self.get_height()
        if w <= 0 or h <= 0:
            return
        fg = self.get_color()
        fgc = (fg.red, fg.green, fg.blue)
        sn.append_color(_rgba(fgc, 0.06), _rect(0, 0, w, h))
        for frac in (0.25, 0.5, 0.75):
            sn.append_color(_rgba(fgc, 0.12), _rect(0, round(h * frac), w, 1))

        def y(v):
            """The pixel row for a value (0 at the bottom, top at the top)."""
            return h - 1 - min(v / self.top, 1.0) * (h - 4)

        now = time.monotonic()
        span = core.STATS_SECONDS
        line = Gsk.Stroke.new(1.6)
        line.set_line_join(Gsk.LineJoin.ROUND)
        fill = 0.22 if not self.more else 0.12
        for color, points in [(self.color, self.points)] + self.more:
            runs, run, last_t = [], [], None   # a gap (server stopped) breaks the line
            for t, v in points:
                if now - t > span + core.STATS_INTERVAL or v is None:
                    continue
                if last_t is not None and t - last_t > core.STATS_INTERVAL * 3:
                    runs.append(run)
                    run = []
                run.append((w - (now - t) / span * w, y(v)))
                last_t = t
            runs.append(run)
            for run in runs:
                if not run:
                    continue
                if len(run) == 1:
                    x, yy = run[0]
                    sn.append_color(_rgba(color), _rect(x - 1.5, yy - 1.5, 3, 3))
                    continue
                area = Gsk.PathBuilder.new()
                area.move_to(run[0][0], h)
                for x, yy in run:
                    area.line_to(x, yy)
                area.line_to(run[-1][0], h)
                area.close()
                sn.append_fill(area.to_path(), Gsk.FillRule.WINDING, _rgba(color, fill))
                path = Gsk.PathBuilder.new()
                path.move_to(*run[0])
                for x, yy in run[1:]:
                    path.line_to(x, yy)
                sn.append_stroke(path.to_path(), line, _rgba(color))
        if self.limit:
            ly = round(y(self.limit)) + 0.5
            dash = Gsk.Stroke.new(1)
            dash.set_dash([4, 3])
            pb = Gsk.PathBuilder.new()
            pb.move_to(0, ly)
            pb.line_to(w, ly)
            sn.append_stroke(pb.to_path(), dash, _rgba(fgc, 0.6))
        if not self.fmt:
            return
        # scale, top left
        layout = self.create_pango_layout(self.fmt(self.top))
        layout.set_font_description(Pango.FontDescription.from_string("Sans 7.5"))
        sn.save()
        sn.translate(Graphene.Point().init(4, 2))
        sn.append_layout(layout, _rgba(fgc, 0.6))
        sn.restore()


class MemoryBar(Gtk.Widget):
    """The computer's memory: this server, everything else, free."""

    def __init__(self):
        """An empty bar; set_values fills it."""
        super().__init__(height_request=12, hexpand=True)
        self.total = self.used = self.server = 0

    def set_values(self, total, used, server):
        """total, used: the computer's memory in bytes; server: this server's part of used."""
        self.total, self.used, self.server = total, used, min(server, used)
        self.queue_draw()

    def do_snapshot(self, sn):
        """Draw the bar: the server's memory in colour, the rest of used grey, free empty."""
        w, h = self.get_width(), self.get_height()
        if w <= 0 or h <= 0:
            return
        fg = self.get_color()
        fgc = (fg.red, fg.green, fg.blue)
        clip = Gsk.RoundedRect()
        clip.init_from_rect(_rect(0, 0, w, h), 3)
        sn.push_rounded_clip(clip)
        sn.append_color(_rgba(fgc, 0.1), _rect(0, 0, w, h))
        if self.total:
            sw = w * self.server / self.total
            ow = w * (self.used - self.server) / self.total
            sn.append_color(_rgba(MEM_COLOR), _rect(0, 0, sw, h))
            sn.append_color(_rgba(fgc, 0.35), _rect(sw, 0, ow, h))
        sn.pop()


class ResourcePanel(Gtk.ScrolledWindow):
    """CPU, memory, network use and world size of the selected server, beside the console."""

    def __init__(self):
        """Build the CPU, memory and world size sections."""
        super().__init__(hscrollbar_policy=Gtk.PolicyType.NEVER, width_request=290, hexpand=False)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                      margin_start=14, margin_end=14, margin_top=12, margin_bottom=12)
        head = Gtk.Box(spacing=6)
        t = Gtk.Label(label="Server resources", xalign=0, hexpand=True)
        t.add_css_class("heading")
        head.append(t)
        span = Gtk.Label(label=f"last {core.STATS_SECONDS // 60} minutes")
        span.add_css_class("dim-label")
        span.add_css_class("caption")
        head.append(span)
        box.append(head)

        self.cpu_val, self.cpu_sub, cpu_box = self._section(
            box, "CPU", f"Share of the whole computer ({core.CPU_COUNT} cores)")
        self.cpu_graph = Graph(CPU_COLOR, lambda v: f"{v:g}%")
        cpu_box.insert_child_after(self.cpu_graph, cpu_box.get_first_child())
        cpu_box.set_tooltip_text("How busy the server keeps the computer's processor. 100% would mean every "
                                 f"core of all {core.CPU_COUNT} is fully busy.")

        self.mem_val, self.mem_sub, self.mem_box = self._section(box, "Server memory", "")
        self.mem_graph = Graph(MEM_COLOR, None)
        self.mem_box.insert_child_after(self.mem_graph, self.mem_box.get_first_child())

        self.sys_val, self.sys_sub, sys_box = self._section(box, "Computer memory", "")
        self.sys_bar = MemoryBar()
        sys_box.insert_child_after(self.sys_bar, sys_box.get_first_child())
        sys_box.set_tooltip_text("All of this computer's memory. Green: this server. Grey: everything else "
                                 "(other programs and servers). Empty: free.")

        _v, self.net_sub, self.net_box = self._section(box, "Server network", "")
        self.net_graph = Graph(IN_COLOR, netinfo.fmt_rate)
        self.net_box.insert_child_after(self.net_graph, self.net_box.get_first_child())
        self.net_val = RatesLabel(self.net_box, _v)

        _v, self.pc_sub, pc_box = self._section(box, "Computer network", "")
        self.pc_graph = Graph(IN_COLOR, netinfo.fmt_rate)
        pc_box.insert_child_after(self.pc_graph, pc_box.get_first_child())
        self.pc_val = RatesLabel(pc_box, _v)
        pc_box.set_tooltip_text("Everything this computer receives and sends through its network "
                                "connections (Wi-Fi, Ethernet): the servers, but also other programs.")
        legend = Gtk.Box(spacing=12)
        for color, text in ((IN_COLOR, "Received"), (OUT_COLOR, "Sent")):
            dot = Gtk.Label(use_markup=True, label='<span foreground="#%02x%02x%02x">●</span>'
                            % tuple(round(v * 255) for v in color))
            dot.add_css_class("caption")
            lab = Gtk.Label(label=text)
            lab.add_css_class("caption")
            lab.add_css_class("dim-label")
            item = Gtk.Box(spacing=4)
            item.append(dot)
            item.append(lab)
            legend.append(item)
        box.insert_child_after(legend, self.net_box.get_prev_sibling())

        self.size_lbl, self.size_sub, self.size_box = self._section(box, "World size", "")
        self.set_child(box)

    def _section(self, parent, title, sub):
        """Add a section (title, value label, subtitle). Returns (value label, subtitle label, box).
        """
        sec = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        row = Gtk.Box(spacing=6)
        t = Gtk.Label(label=title, xalign=0, hexpand=True)
        t.add_css_class("caption-heading")
        val = Gtk.Label(label="—", xalign=1)
        val.add_css_class("title-4")
        val.add_css_class("numeric")
        row.append(t)
        row.append(val)
        sec.append(row)
        s = Gtk.Label(label=sub, xalign=0, wrap=True)
        s.add_css_class("dim-label")
        s.add_css_class("caption")
        sec.append(s)
        parent.append(sec)
        return val, s, sec

    def update(self, ctrl, net=()):
        """Show a server's statistics (ctrl.stats, sampled by the service and sent to the window)
        and the computer's network use (net: the service's samples, (time, received/s, sent/s,
        received, sent)).

        When the server isn't running the values show "—" but the graphs keep their history.
        """
        if ctrl is None:
            return
        stats = list(ctrl.stats)
        # the samples' times are the service's time.monotonic(), the same clock as ours
        running = ctrl.running and stats and time.monotonic() - stats[-1][0] < core.STATS_INTERVAL * 3
        last = stats[-1] if running else None
        window = [p for p in stats if time.monotonic() - p[0] <= core.STATS_SECONDS + core.STATS_INTERVAL]

        peak_cpu = max((p[1] for p in window), default=0)
        self.cpu_graph.set_data([(p[0], p[1]) for p in window],
                                _nice_ceiling(peak_cpu * 1.15, [5, 10, 25, 50, 100]))
        self.cpu_val.set_text(f"{last[1]:.1f}%" if last else "—")

        peak_mem = max((p[2] for p in window), default=0)
        limit = ctrl.max_memory()
        if limit:
            top = max(limit, peak_mem) * 1.1
            self.mem_sub.set_text(f"Dashed line: Maximum memory ({core.fmt_bytes(limit)})")
            self.mem_box.set_tooltip_text(
                "Memory the server is using. Java servers keep memory once they've taken it, so this "
                "usually climbs toward the Maximum memory setting and stays there. That's normal: it doesn't "
                "mean the world is full. Change the maximum in the Settings tab.")
        else:
            top = _nice_ceiling(peak_mem * 1.2, [n * 1048576 for n in (256, 512, 1024, 2048, 4096, 8192,
                                                                         16384, 32768, 65536)])
            self.mem_sub.set_text("Memory the server is using")
            self.mem_box.set_tooltip_text("Memory the Bedrock server is using. It grows with players and "
                                          "loaded parts of the world, and shrinks again when it can.")
        self.mem_graph.set_data([(p[0], p[2]) for p in window], top, limit)
        self.mem_val.set_text(core.fmt_bytes(last[2]) if last else "—")

        total, used = core.system_memory()
        server = last[2] if last else 0
        self.sys_bar.set_values(total, used, server)
        tg = total / GiB
        self.sys_val.set_text(f"{used / GiB:.1f} of {tg:.1f} GiB" if total else "—")
        self.sys_sub.set_text(f"This server: {core.fmt_bytes(server)} · Everything else: "
                              f"{core.fmt_bytes(max(used - server, 0))}" if last else
                              "In use by all programs. Start the server to see its share.")

        if ctrl.is_java:
            self.net_graph.set_visible(True)
            pts = [p for p in window if len(p) > 4]
            peak = max((v for p in pts for v in p[3:5] if v is not None), default=0)
            self.net_graph.set_data([(p[0], p[3]) for p in pts], _nice_ceiling(peak * 1.2, RATE_STEPS),
                                    more=[(OUT_COLOR, [(p[0], p[4]) for p in pts])])
            has = last and len(last) > 4 and last[3] is not None
            self.net_val.set_rates(*(last[3:5] if has else (None, None)))
            self.net_sub.set_text(
                f"Since it started: {core.fmt_bytes(last[5])} received, {core.fmt_bytes(last[6])} sent"
                if last and len(last) > 6 and last[5] is not None else "Players' connections to the server")
            self.net_box.set_tooltip_text(
                "What the server receives from and sends to players, measured on its game connections "
                "(the last bytes of a very short connection, such as a server-list ping, may be missed).")
        else:
            self.net_graph.set_visible(False)
            self.net_val.set_rates(None, None)
            self.net_sub.set_text("Not available for Bedrock servers: their connections (UDP) aren't "
                                  "counted one by one. The computer's traffic is below.")
            self.net_box.set_tooltip_text(None)

        now = time.monotonic()
        net = [p for p in net if now - p[0] <= core.STATS_SECONDS + core.STATS_INTERVAL]
        peak = max((max(p[1], p[2]) for p in net), default=0)
        self.pc_graph.set_data([(p[0], p[1]) for p in net], _nice_ceiling(peak * 1.2, RATE_STEPS),
                               more=[(OUT_COLOR, [(p[0], p[2]) for p in net])])
        fresh = net and now - net[-1][0] < core.STATS_INTERVAL * 3
        self.pc_val.set_rates(*(net[-1][1:3] if fresh else (None, None)))
        self.pc_sub.set_text(f"Since the computer started: {core.fmt_bytes(net[-1][3])} received, "
                             f"{core.fmt_bytes(net[-1][4])} sent" if fresh else "All of this computer's traffic")


class RatesLabel:
    """Received and sent per second, on their own line under a section's title. Each sits in a
    slot of fixed width, so changing numbers never make the panel wider or narrower."""

    WIDTH = 12        # characters: "↓ 1023 KiB/s" is the longest

    def __init__(self, section, title_value):
        """section: the section's box (from ResourcePanel._section); title_value: its value
        label beside the title, which isn't used (hidden)."""
        title_value.set_visible(False)
        row = Gtk.Box(homogeneous=True)
        self.labels = []
        for tip in ("Received per second", "Sent per second"):
            lab = Gtk.Label(xalign=0, width_chars=self.WIDTH, max_width_chars=self.WIDTH,
                            ellipsize=Pango.EllipsizeMode.END, tooltip_text=tip)
            lab.add_css_class("title-4")
            lab.add_css_class("numeric")
            row.append(lab)
            self.labels.append(lab)
        section.insert_child_after(row, section.get_first_child())

    def set_rates(self, received, sent):
        """Show the rates (None: not known, shown as —)."""
        for lab, arrow, v in zip(self.labels, "↓↑", (received, sent)):
            lab.set_text(f"{arrow} {netinfo.fmt_rate(v)}")


# --------------------------------------------------------------------------
# Main window
# --------------------------------------------------------------------------


class MainWindow(Adw.ApplicationWindow):
    """The app's window.

    Top: the server drop-down, the tabs (Console, Players, Packs, Schedule, Settings) and the
    menu. Below the header: the status card (state, name, players, uptime, Start/Restart/Stop).
    Banners appear for a missing Java and a running restart countdown.

    The servers themselves run in the background service (service.py), which keeps them running
    when the window is closed. The window connects to it (self.client) and has a mirror of each
    server (client.RemoteController, in self.ctrls) and a console text buffer each
    (self.buffers). self.ctrl is the selected one. The mirrors report through _on_ctrl_event.
    A one-second timer (_tick) updates the uptime, world size, resource graphs and tray.
    """
    def __init__(self, app, conn):
        """Build the window for the servers the service has. conn: the client.ServiceClient."""
        super().__init__(application=app, title=APP_NAME, default_width=1150, default_height=780)
        self.client = conn
        conn.on_event, conn.on_lost = self._on_service_event, self._on_service_lost
        self.cfg = client.WindowConfig()
        hello = conn.call_sync("hello")
        self.cfg.data["templates"] = hello["templates"]
        self.servers_dir = hello["servers_dir"]   # where new servers go
        self.spool = hello.get("spool")          # the system service's incoming folder (or None)
        self.net = collections.deque((tuple(x) for x in hello.get("net") or ()),
                                     maxlen=core.STATS_SECONDS // core.STATS_INTERVAL + 5)
        self._switching = False                  # True while remote access is being set up or removed
        self.scheduler = client.RemoteScheduler()
        self.ctrls = {}       # id -> client.RemoteController
        self.cmd_provider = client.CommandProvider(fallback_grammar())
        self.buffers = {}     # id -> Gtk.TextBuffer
        self.ctrl = None
        self._scroll_pending = False
        self._quitting = False
        self._settings_dirty = False
        self._size_busy = False   # a world size scan is running
        self._size_next = 0.0     # when to scan again
        self._stats_next = 0.0    # when to redraw the CPU/memory graphs
        self._panel_shown = None
        self._sched_seen = {}     # server id -> its schedule settings as last drawn (see _cfg_changed)

        self.toasts = Adw.ToastOverlay()
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()

        self.server_model = Gtk.StringList()
        self.server_dd = Gtk.DropDown(model=self.server_model, tooltip_text="Select server")
        self.server_dd.connect("notify::selected", lambda *_: self._on_select())
        hb.pack_start(self.server_dd)
        add = Gtk.Button(icon_name="list-add-symbolic", tooltip_text="Set up a new server")
        add.connect("clicked", lambda *_: NewServerDialog(self).present(self))
        hb.pack_start(add)

        menu = Gio.Menu()
        menu.append("Open Server Folder", "win.open-folder")
        menu.append("Restore a Backup…", "win.restore")
        menu.append("Remote Access…", "win.remote")
        menu.append("Remove Server from List…", "win.remove-server")
        menu.append("Force Kill Server", "win.kill-server")
        bg = Gio.Menu()
        bg.append("Run in Background (System Tray)", "win.tray")
        menu.append_section(None, bg)
        info = Gio.Menu()
        info.append("User Guide", "win.help")
        info.append("About", "win.about")
        menu.append_section(None, info)
        hb.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu))
        for name, cb in (("open-folder", lambda *_: self.ctrl and open_path(self.ctrl.directory)),
                         ("restore", lambda *_: self.open_restore()),
                         ("remote", lambda *_: remote_ui.RemoteAccessDialog(self).present(self)),
                         ("remove-server", lambda *_: self.remove_server()),
                         ("kill-server", lambda *_: self.kill_server()),
                         ("help", lambda *_: open_guide(self)),
                         ("about", lambda *_: self.about())):
            a = Gio.SimpleAction.new(name, None)
            a.connect("activate", cb)
            self.add_action(a)

        # Run in the background: off by default, remembered in the app's config.
        self.tray = None
        self._tray_note_shown = False
        self._tray_summary = None
        self.tray_action = Gio.SimpleAction.new_stateful("tray", None, GLib.Variant.new_boolean(False))
        self.tray_action.connect("change-state", self._on_tray_toggled)
        self.add_action(self.tray_action)
        to_tray = Gio.SimpleAction.new("to-tray", None)  # the title bar's minimize button, while in tray mode
        to_tray.connect("activate", lambda *_: self.hide_to_tray() if self._tray_ready() else self.minimize())
        self.add_action(to_tray)

        self.stack = Adw.ViewStack()
        hb.set_title_widget(Adw.ViewSwitcher(stack=self.stack, policy=Adw.ViewSwitcherPolicy.WIDE))
        tv.add_top_bar(hb)

        # the background service runs older code: it stays until the service is updated, because
        # until then the servers miss this version's features (a passing message was easy to miss)
        self.service_banner = Adw.Banner()
        tv.add_top_bar(self.service_banner)
        # Java-missing banner
        self.banner = Adw.Banner(button_label="Install Java…")
        self.banner.connect("button-clicked", lambda *_: self.install_java())
        tv.add_top_bar(self.banner)
        # restart countdown banner
        self.restart_banner = Adw.Banner(button_label="Cancel Restart")
        self.restart_banner.connect("button-clicked", lambda *_: self._cancel_restart())
        tv.add_top_bar(self.restart_banner)
        # end of play time banner
        self.play_banner = Adw.Banner()
        tv.add_top_bar(self.play_banner)

        # Outer stack: empty state vs. server UI
        self.outer = Gtk.Stack()
        empty = Adw.StatusPage(icon_name="network-server-symbolic", title="No servers yet",
                               description="Set up a vanilla Minecraft Java or Bedrock server. "
                                           "The official server software is downloaded from Mojang.")
        eb = Gtk.Button(label="Set Up a Server", halign=Gtk.Align.CENTER)
        eb.add_css_class("pill")
        eb.add_css_class("suggested-action")
        eb.connect("clicked", lambda *_: NewServerDialog(self).present(self))
        guide_btn = Gtk.Button(label="Read the User Guide", halign=Gtk.Align.CENTER)
        guide_btn.add_css_class("flat")
        guide_btn.connect("clicked", lambda *_: open_guide(self))
        ebox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        ebox.append(eb)
        ebox.append(guide_btn)
        empty.set_child(ebox)
        self.outer.add_named(empty, "empty")

        main = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        main.append(self._build_status_card())
        main.append(Gtk.Separator())
        self.stack.set_vexpand(True)
        main.append(self.stack)
        self.outer.add_named(main, "main")

        self.stack.add_titled_with_icon(self._build_console(), "console", "Console", "utilities-terminal-symbolic")
        self.stack.add_titled_with_icon(self._build_players(), "players", "Players", "system-users-symbolic")
        self.packs_view = PacksView(self)
        self.stack.add_titled_with_icon(self.packs_view, "packs", "Packs", "package-x-generic-symbolic")
        self.schedule_view = schedule_ui.ScheduleView(self)
        self.stack.add_titled_with_icon(self.schedule_view, "schedule", "Schedule", "alarm-symbolic")
        self.playtime_view = playtime_ui.PlayTimeView(self)
        self.stack.add_titled_with_icon(self.playtime_view, "playtime", "Play Time", "preferences-system-time-symbolic")
        self.kits_view = kits_ui.KitsView(self)
        self.stack.add_titled_with_icon(self.kits_view, "kits", "Kits", "view-grid-symbolic")
        self.settings = SettingsView(self)
        self.stack.add_titled_with_icon(self.settings, "settings", "Settings", "emblem-system-symbolic")
        self.stack.connect("notify::visible-child-name", self._on_tab)

        tv.set_content(self.outer)
        self.toasts.set_child(tv)
        self.set_content(self.toasts)
        self.connect("close-request", self._on_close_request)

        for snap in hello["servers"]:
            self._make_ctrl(snap)
        self._reload_server_list(select=self.cfg.data.get("selected"))
        GLib.timeout_add_seconds(1, self._tick)
        if conn.outdated:
            old = f" ({conn.service_version})" if conn.service_version else ""
            if conn.system:
                self.service_banner.set_title(
                    f"Your servers run on an older version of the app{old}, without this version's new "
                    "features. Update the background service to use them.")
                self.service_banner.set_button_label("Update…")
                self.service_banner.connect(
                    "button-clicked", lambda *_: remote_ui.RemoteAccessDialog(self).present(self))
            else:
                self.service_banner.set_title(
                    f"Your servers run on the app's previous version{old}. This version's new features "
                    "start once the servers are stopped and the app is closed and opened again.")
            self.service_banner.set_revealed(True)
        self.connect("map", lambda *_: self._apply_minimize_button())
        self.connect("realize", self._watch_minimized)
        Gtk.Settings.get_default().connect(
            "notify::gtk-decoration-layout", lambda *_: GLib.idle_add(self._apply_minimize_button))
        if self.cfg.data.get("tray"):
            self._enable_tray()

    # ---- building blocks -------------------------------------------------
    def _build_status_card(self):
        """The strip under the header: state, name and details, players, uptime, buttons."""
        card = Gtk.Box(spacing=18)
        card.add_css_class("status-card")

        self.state_lbl = Gtk.Label(label="Stopped", valign=Gtk.Align.CENTER, width_chars=10)
        self.state_lbl.add_css_class("state-pill")
        card.append(self.state_lbl)

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER, hexpand=True)
        self.name_lbl = Gtk.Label(xalign=0, ellipsize=3)
        self.name_lbl.add_css_class("title-2")
        self.detail_lbl = Gtk.Label(xalign=0, ellipsize=3, selectable=True)
        self.detail_lbl.add_css_class("dim-label")
        info.append(self.name_lbl)
        info.append(self.detail_lbl)
        card.append(info)

        pbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER)
        self.count_lbl = Gtk.Label(label="0 / ?")
        self.count_lbl.add_css_class("player-count")
        lbl = Gtk.Label(label="players online")
        lbl.add_css_class("dim-label")
        lbl.add_css_class("caption")
        pbox.append(self.count_lbl)
        pbox.append(lbl)
        card.append(pbox)

        ubox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, valign=Gtk.Align.CENTER)
        self.uptime_lbl = Gtk.Label(label="—", width_chars=9)
        self.uptime_lbl.add_css_class("title-3")
        ul = Gtk.Label(label="uptime")
        ul.add_css_class("dim-label")
        ul.add_css_class("caption")
        ubox.append(self.uptime_lbl)
        ubox.append(ul)
        card.append(ubox)

        btns = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER)
        self.start_btn = self._btn("Start", "media-playback-start-symbolic", "suggested-action",
                                   lambda *_: self.start_server())
        self.restart_btn = self._btn("Restart", "view-refresh-symbolic", None, lambda *_: self.restart_server())
        self.stop_btn = self._btn("Stop", "media-playback-stop-symbolic", "destructive-action",
                                  lambda *_: self.ctrl and self.ctrl.stop())
        for b in (self.start_btn, self.restart_btn, self.stop_btn):
            btns.append(b)
        card.append(btns)
        return card

    def _btn(self, label, icon, css, cb):
        """A button with an icon and label, an optional style class and a click handler."""
        b = Gtk.Button(child=Adw.ButtonContent(label=label, icon_name=icon))
        if css:
            b.add_css_class(css)
        b.connect("clicked", cb)
        return b

    def _build_console(self):
        """The Console tab: the log view, the resources panel beside it and the command bar.

        The auto-scroll and panel buttons float over the log's top right corner.
        """
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        overlay = Gtk.Overlay()
        sw = Gtk.ScrolledWindow(vexpand=True)
        self.console = Gtk.TextView(editable=False, cursor_visible=False, monospace=True,
                                    wrap_mode=Gtk.WrapMode.WORD_CHAR)
        self.console.add_css_class("console-view")
        sw.set_child(self.console)
        self.console_sw = sw
        overlay.set_child(sw)
        self.autoscroll = Gtk.ToggleButton(icon_name="go-bottom-symbolic", active=True,
                                           tooltip_text="Auto-scroll to newest output",
                                           halign=Gtk.Align.END, valign=Gtk.Align.START,
                                           margin_top=8, margin_end=18)
        self.autoscroll.add_css_class("osd")
        self.autoscroll.connect("toggled", lambda b: b.get_active() and self._scroll_end())
        self.autoscroll.set_margin_end(0)
        self.autoscroll.set_margin_top(0)
        self.panel_btn = Gtk.ToggleButton(icon_name="sidebar-show-right-symbolic",
                                          active=self.cfg.data.get("resources_panel", True),
                                          tooltip_text="Show or hide server resources (CPU, memory, network, world size)")
        self.panel_btn.add_css_class("osd")
        self.panel_btn.connect("toggled", self._on_panel_toggled)
        corner = Gtk.Box(spacing=6, halign=Gtk.Align.END, valign=Gtk.Align.START, margin_top=8, margin_end=18)
        corner.append(self.autoscroll)
        corner.append(self.panel_btn)
        overlay.add_overlay(corner)
        overlay.set_hexpand(True)
        self.resources = ResourcePanel()
        self.size_lbl, self.size_box, self.size_sub = (self.resources.size_lbl, self.resources.size_box,
                                                       self.resources.size_sub)
        self.panel_sep = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
        upper = Gtk.Box(vexpand=True)
        upper.append(overlay)
        upper.append(self.panel_sep)
        upper.append(self.resources)
        box.append(upper)
        box.append(Gtk.Separator())
        self.cmdbar = CommandBar(self)
        box.append(self.cmdbar)
        return box

    def _build_players(self):
        """The Players tab: the online players (with Op/Kick/Ban) and how to connect."""
        page = Adw.PreferencesPage()
        self.players_group = Adw.PreferencesGroup(title="Online players")
        refresh = Gtk.Button(child=Adw.ButtonContent(label="Refresh", icon_name="view-refresh-symbolic"))
        refresh.add_css_class("flat")
        refresh.set_tooltip_text("Ask the server for the current player list")
        refresh.connect("clicked", lambda *_: self.ctrl and self.ctrl.send("list"))
        self.players_group.set_header_suffix(refresh)
        page.add(self.players_group)
        self._player_rows = []

        self.connect_group = connect_ui.ConnectGroup(self)
        page.add(self.connect_group)
        return page

    # ---- server list -----------------------------------------------------
    def _make_ctrl(self, snap):
        """Create the mirror and console buffer (with its colour tags) for a server, from what the
        service sent about it (its settings, status, console so far…)."""
        c = client.RemoteController(self.client, snap)
        cfg = c.cfg
        buf = Gtk.TextBuffer()
        # Console colours: warnings, errors, commands typed in the app, and the app's own messages.
        buf.create_tag("warn", foreground="#e5a50a")
        buf.create_tag("error", foreground="#e01b24")
        buf.create_tag("cmd", foreground="#3584e4", weight=700)
        buf.create_tag("sys", foreground="#9141ac", style=2)
        buf.create_mark("end", buf.get_end_iter(), False)
        for text, tag in c.log_lines:
            if tag:
                buf.insert_with_tags_by_name(buf.get_end_iter(), text + "\n", tag)
            else:
                buf.insert(buf.get_end_iter(), text + "\n")
        self.ctrls[cfg["id"]] = c
        self.cfg.servers.append(cfg)
        self.buffers[cfg["id"]] = buf
        c.connect(self._on_ctrl_event)
        return c

    def _reload_server_list(self, select=None):
        """Refill the server drop-down and select a server (by id), or show the empty page."""
        ids = [s["id"] for s in self.cfg.servers]
        self._ids = ids
        self.server_model.splice(0, self.server_model.get_n_items(),
                                 [f"{s['name']}  ({'Java' if s['type'] == 'java' else 'Bedrock'})"
                                  for s in self.cfg.servers])
        if not ids:
            self.outer.set_visible_child_name("empty")
            self.server_dd.set_visible(False)
            self.ctrl = None
            self.settings.load(None)
            self.packs_view.load(None)
            self.schedule_view.load(None)
            self.kits_view.load(None)
            self.playtime_view.load(None)
            self.refresh_java_banner()
            return
        self.server_dd.set_visible(True)
        self.outer.set_visible_child_name("main")
        idx = ids.index(select) if select in ids else 0
        if self.server_dd.get_selected() == idx:
            self._on_select()
        else:
            self.server_dd.set_selected(idx)

    def _on_select(self):
        """A server was selected: point every tab, the console and the status card at it."""
        idx = self.server_dd.get_selected()
        if not getattr(self, "_ids", None) or idx >= len(self._ids):
            return
        sid = self._ids[idx]
        self.ctrl = self.ctrls[sid]
        self.cfg.data["selected"] = sid
        self.cfg.save()
        self.console.set_buffer(self.buffers[sid])
        self.cmdbar.set_edition(self.ctrl.cfg["type"])
        self.settings.load(self.ctrl, force=True)
        self.packs_view.load(self.ctrl, force=True)
        self.schedule_view.load(self.ctrl)
        self.kits_view.load(self.ctrl)
        self.playtime_view.load(self.ctrl)
        self._sched_seen[sid] = self._sched_fingerprint(self.ctrl)
        self.refresh_status()
        self.refresh_players()
        self.refresh_java_banner()
        self._scroll_end()
        self.size_lbl.set_text("—")
        self.refresh_world_size()
        self.refresh_resources()

    def server_added(self, sid):
        """A server this window set up is ready: select it."""
        c = self.ctrls.get(sid)
        if c:
            self._reload_server_list(select=sid)
            self.toast(f"“{c.cfg['name']}” is ready.")

    def _forget_server(self, sid):
        """A server was removed from the list (here or elsewhere): drop its mirror."""
        self.ctrls.pop(sid, None)
        self.buffers.pop(sid, None)
        self.cfg.servers[:] = [s for s in self.cfg.servers if s["id"] != sid]
        keep = self.ctrl.id if self.ctrl and self.ctrl.id in self.ctrls else None
        self._reload_server_list(select=keep)

    def set_cfg(self, ctrl, key, val):
        """Change one of the app's options for a server through the service. True if it took it;
        otherwise the reason is shown and the window goes back to the saved value."""
        if not ctrl:
            return False
        try:
            ctrl.call_sync("server.cfg.set", {"key": key, "value": val})
            ctrl.cfg[key] = val       # the service's own copy arrives shortly too
            return True
        except client.ServiceError as e:
            self.toast(f"Not saved: {e}")
            self.resync(ctrl)
            return False

    def resync(self, ctrl):
        """Fetch a server's settings from the service again (after a change was refused)."""
        try:
            snap = ctrl.call_sync("server.snapshot")
        except client.ServiceError:
            return
        client.merge(ctrl.cfg, snap["cfg"])

    def remove_server(self):
        """Remove the selected server from the app after asking (its files are kept)."""
        c = self.ctrl
        if not c:
            return
        if c.is_active() or c.state == State.BUSY:
            return self.toast("Stop the server first.")

        def do():
            """The user agreed: forget the server (the service tells every window)."""
            try:
                c.call_sync("server.remove")
            except client.ServiceError as e:
                return self.toast(str(e))
            self.toast("Server removed from the list. Its files were kept.")
        confirm(self, f"Remove “{c.cfg['name']}”?",
                f"The server is removed from this app only. Its files and worlds stay in\n{c.directory}",
                "Remove", do, destructive=True)

    def kill_server(self):
        """Force kill the selected server's process after asking."""
        c = self.ctrl
        if c and c.running:
            confirm(self, "Force kill the server?",
                    "The server process is terminated immediately. Unsaved world changes may be lost. "
                    "Use this only if the server is not responding to Stop.",
                    "Force Kill", c.kill, destructive=True)

    def restart_server(self):
        """Restart the selected server, asking first if players are online."""
        c = self.ctrl
        if not c:
            return
        if c.players:
            confirm(self, "Restart the server?",
                    f"{len(c.players)} player(s) are online and will be disconnected.",
                    "Restart", c.restart)
        else:
            c.restart()

    # ---- events ----------------------------------------------------------
    def _on_ctrl_event(self, ctrl, what, data):
        """Handle a report from a server controller (called on the GTK thread).

        what is one of: "log" (data = (text, tag): add a console line), "state", "players",
        "progress" (a download), "info" (settings or version changed) or "joined" (data = player
        name, for join messages). Log lines and joins are handled for every server; the rest only
        matter for the selected one.
        """
        sid = ctrl.cfg["id"]
        if what in ("info", "completion"):
            self.cmd_provider.forget(sid)    # a new version, or the server's own list is ready
            if ctrl is self.ctrl:
                GLib.idle_add(self.kits_view.lists_changed)
        if what == "cfg" and "name" in data:
            keep = self.ctrl.id if self.ctrl else None
            self._reload_server_list(select=keep)
            return
        if what == "log":
            buf = self.buffers.get(sid)
            if buf is None:
                return
            text, tag = data
            it = buf.get_end_iter()
            if tag:
                buf.insert_with_tags_by_name(it, text + "\n", tag)
            else:
                buf.insert(it, text + "\n")
            if buf.get_line_count() > core.ServerController.MAX_LOG + 500:
                buf.delete(buf.get_start_iter(), buf.get_iter_at_line(500)[1])
            if ctrl is self.ctrl:
                self._scroll_end()
            return
        if ctrl is not self.ctrl:
            return
        if what in ("state", "players"):
            self.kits_view.players_changed()
        if what == "state":
            self.refresh_status()
            self.settings._update_buttons()
            if ctrl.state == State.RUNNING:
                self.settings.maybe_reload()
        elif what == "players":
            self.refresh_status()
            self.refresh_players()
        elif what == "progress":
            self.detail_lbl.set_text(f"{ctrl.busy_label or 'Working'}… {data[2]}")
        elif what == "info":
            self.refresh_status()
            self.settings.load(ctrl, force=True)
            self.packs_view.refresh()
            self.refresh_java_banner()
        elif what == "props":
            self.refresh_status()
            self.refresh_players()
            self.settings.maybe_reload()
            self.kits_view.cfg_changed()      # Bedrock: what the tab says about the console setting
        elif what == "cfg":
            self._cfg_changed(ctrl, data)

    def _cfg_changed(self, ctrl, keys):
        """Someone else (another window, the portal, the scheduler) changed this server's settings:
        redraw what shows them, without dropping edits being made."""
        sched_keys = {"schedule", "backup_keep", "backup_dir"}
        if keys & sched_keys:
            fp = self._sched_fingerprint(ctrl)
            if fp != self._sched_seen.get(ctrl.id):
                self._sched_seen[ctrl.id] = fp
                self.schedule_view.rebuild()
        if keys & {"version", "mem_max", "mem_min", "auto_restart", "java_path"} and not self.settings.has_changes():
            self.settings.load(ctrl, force=True)
        if keys & {"rp_mode", "rp_port", "rp_address", "rp_url", "rp_active", "bedrock_packs"}:
            self.packs_view.refresh()
        if keys & {"kits", "kit_claims", "version"}:
            self.kits_view.cfg_changed()
        if "schedule" in keys:
            self.playtime_view.cfg_changed()
        self.refresh_status()

    def _sched_fingerprint(self, ctrl):
        """The schedule settings without the times messages were last sent (which change as they
        are sent and needn't redraw the tab)."""
        import json
        plan = json.loads(json.dumps(schedule.plan(ctrl.cfg)))
        for m in plan.get("messages", []):
            m.pop("last", None)
        plan.pop("seen", None)
        return json.dumps([plan, ctrl.cfg.get("backup_keep"), ctrl.cfg.get("backup_dir")], sort_keys=True)

    # ---- the service ------------------------------------------------------
    def _on_service_event(self, ev):
        """An event from the background service: hand it to the server's mirror (or deal with it)."""
        kind = ev.get("ev")
        c = self.ctrls.get(ev.get("id"))
        if kind == "server" and c:
            c.on_event(ev)
        elif kind == "cfg" and c:
            c.on_cfg(ev["cfg"], ev.get("by") == self.client.session)
        elif kind == "stats" and c:
            c.on_stats(ev["sample"])
        elif kind == "tick":
            n = ev.get("net")
            if n and (not self.net or n[0] > self.net[-1][0]):
                self.net.append(tuple(n))
            for sid, sched in ev["sched"].items():
                if sid in self.ctrls:
                    self.ctrls[sid].on_sched(sched)
        elif kind == "templates":
            client.merge_list(self.cfg.data["templates"], ev["templates"])
            if ev.get("by") != self.client.session:
                self.schedule_view.rebuild()
        elif kind == "servers":
            if "added" in ev and ev["added"]["cfg"]["id"] not in self.ctrls:
                self._make_ctrl(ev["added"])
                keep = self.ctrl.id if self.ctrl else ev["added"]["cfg"]["id"]
                self._reload_server_list(select=keep)
            elif "removed" in ev:
                self._forget_server(ev["removed"])
        elif kind == "notice":
            self.toast(ev["text"])

    def _on_service_lost(self):
        """The connection to the service broke (it crashed or was stopped): offer to reconnect,
        which opens the window again with what the service has then."""
        if self._quitting:
            return self.close()
        if self._switching:
            return
        d = Adw.AlertDialog.new("Lost the connection to the background service",
                                "The servers run in a background service, and the window can no longer reach "
                                "it. Reconnecting starts it again if needed.")
        d.add_response("quit", "Quit")
        d.add_response("ok", "Reconnect")
        d.set_default_response("ok")
        d.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)

        def answer(_d, r):
            """Reconnect (by starting the app again) or quit."""
            if r == "ok":
                os.execv(sys.executable, [sys.executable] + sys.argv)
            self._quitting = True
            self.close()
        d.connect("response", answer)
        d.present(self)

    def _scroll_end(self):
        """Scroll the console to the newest line (if auto-scroll is on), once per idle."""
        if not self.autoscroll.get_active() or self._scroll_pending:
            return
        self._scroll_pending = True

        def do():
            """Scroll now that GTK has laid out the new text."""
            self._scroll_pending = False
            buf = self.console.get_buffer()
            self.console.scroll_to_mark(buf.get_mark("end"), 0, False, 0, 1)
            return False
        GLib.idle_add(do)

    def _on_tab(self, *_):
        """A tab was opened: reload the settings or packs in case files changed."""
        name = self.stack.get_visible_child_name()
        if name == "settings":
            self.settings.maybe_reload()
        elif name == "packs":
            self.packs_view.refresh()  # level-name or the folders may have changed

    def _tick(self):
        """Runs every second: uptime, world size, CPU/memory graphs, banners, Schedule tab, tray.

        The service samples CPU and memory for every server, so switching servers shows a full
        graph.
        """
        c = self.ctrl
        if c and c.started_at and c.state != State.STOPPED:
            self.uptime_lbl.set_text(fmt_duration(time.time() - c.started_at))
        else:
            self.uptime_lbl.set_text("—")
        if time.time() >= self._size_next:
            self.refresh_world_size()
        if time.monotonic() >= self._stats_next:
            self._stats_next = time.monotonic() + core.STATS_INTERVAL
            self.refresh_resources()
        self._update_panel_visibility()
        self._update_restart_banner()
        self._update_play_banner()
        if self.stack.get_visible_child_name() == "schedule" and self.get_visible():
            self.schedule_view.refresh()
        if self.stack.get_visible_child_name() == "playtime" and self.get_visible():
            self.playtime_view.refresh()
        self._update_tray()
        return True

    # ---- schedules (run by the service) -----------------------------------------
    def _update_restart_banner(self):
        """Show the time left while a restart countdown runs for the selected server."""
        left = self.scheduler.countdown_left(self.ctrl) if self.ctrl else None
        if left is None:
            self.restart_banner.set_revealed(False)
            return
        m, sec = divmod(max(0, int(left + 0.5)), 60)
        self.restart_banner.set_title(f"The server restarts in {m}:{sec:02d}. Players are being warned.")
        self.restart_banner.set_revealed(True)

    def _update_play_banner(self):
        """Show the time left while players are warned that play time is ending."""
        left = self.scheduler.play_left(self.ctrl) if self.ctrl else None
        if left is None:
            self.play_banner.set_revealed(False)
            return
        m, sec = divmod(max(0, int(left + 0.5)), 60)
        what = "the server stops" if self.scheduler.play(self.ctrl).get("mode") == "stop" else "players are kicked"
        self.play_banner.set_title(f"Play time ends in {m}:{sec:02d}, then {what}. Players are being warned.")
        self.play_banner.set_revealed(True)

    def start_server(self):
        """The Start button. Outside play time (when play time stops the server), ask first."""
        c = self.ctrl
        if not c:
            return
        info = self.scheduler.play(c)
        if not (info.get("on") and info.get("mode") == "stop" and not info.get("open")):
            return c.start()
        p = schedule.plan(c.cfg)["playtime"]
        end = PT.next_end(p, time.time())
        confirm(self, "Start outside play time?",
                "It's outside this server's play time. If you start it now, it runs until play time ends "
                f"{PT.say_when(end, time.time())}, then stops." if end else
                "It's outside this server's play time, and there's none in the coming week.",
                "Start Anyway", lambda: c.start())

    def _cancel_restart(self):
        """The banner's Cancel button: stop the countdown (players are told)."""
        if self.ctrl:
            self.scheduler.cancel(self.ctrl)
            self.restart_banner.set_revealed(False)
            self.toast("Restart cancelled. Players were told.")

    def open_restore(self):
        """Open the "Restore a Backup" dialog for the selected server."""
        if not self.ctrl:
            return self.toast("Set up a server first.")
        restore_ui.RestoreDialog(self, self.ctrl).present(self)

    def restored(self, ctrl, ok, res):
        """A restore finished: say so, and show the restored world's size and settings."""
        name = ctrl.cfg["name"]
        self.toast(f"{name}: backup restored." if ok else f"{name}: restore failed: {res}")
        if ctrl is self.ctrl:
            self._size_next = 0          # measure the restored world now
            if not self.settings.has_changes():
                self.settings.load(ctrl, force=True)
            self.packs_view.refresh()

    def open_folder(self, path):
        """Open a folder in the file manager."""
        open_path(path)

    def open_backups(self):
        """Open the selected server's backup folder (creating it if needed)."""
        if not self.ctrl:
            return
        d = schedule.backup_dir(self.ctrl.cfg)
        os.makedirs(d, exist_ok=True)
        open_path(d)

    def refresh_resources(self):
        """Update the resources panel, if it's showing."""
        if self.ctrl and self.get_visible() and self._panel_shown:
            self.resources.update(self.ctrl, self.net)

    def _on_panel_toggled(self, btn):
        """The panel button was toggled: remember it and show/hide the panel."""
        self.cfg.data["resources_panel"] = btn.get_active()
        self.cfg.save()
        self._update_panel_visibility()

    def _update_panel_visibility(self):
        """Show the panel if wanted and the window is wide enough for it and the console."""
        show = self.panel_btn.get_active() and (self.get_width() == 0 or self.get_width() >= 980)
        if show != self._panel_shown:
            self._panel_shown = show
            self.resources.set_visible(show)
            self.panel_sep.set_visible(show)
            if show:
                self.refresh_resources()

    def refresh_world_size(self):
        """Measure the active world folder in the background and show the result.

        Rescanned every 5 seconds while the server runs (the world grows as
        players explore) and every 30 seconds otherwise.
        """
        c = self.ctrl
        if not c or self._size_busy:
            return
        self._size_busy = True

        def done(ok, res):
            """Show the size the service measured (unless the user switched servers meanwhile)."""
            self._size_busy = False
            if not ok:
                self._size_next = time.time() + 30
                return
            self._size_next = time.time() + (5 if c.is_active() else 30)
            if c is not self.ctrl:
                self._size_next = 0  # the user switched servers meanwhile: measure the new one now
                return
            exists, size, world, name = res["exists"], res["size"], res["path"], res["name"]
            if exists:
                self.size_lbl.set_text(core.fmt_bytes(size))
                self.size_sub.set_text(f"“{name}”, the active world")
                self.size_box.set_tooltip_text(f"Size of the active world “{name}” ({size:,} bytes)\n{world}")
            else:
                self.size_lbl.set_text("—")
                self.size_sub.set_text(f"“{name}” hasn't been created yet. It appears after the first start.")
                self.size_box.set_tooltip_text(world)
        c.call("server.world_size", on_done=done)

    # ---- refreshers ------------------------------------------------------
    def refresh_status(self):
        """Update the status card and buttons for the selected server's state."""
        c = self.ctrl
        if not c:
            return
        st = c.state
        self.state_lbl.set_text(st)
        for cls in ("state-stopped", "state-running", "state-busy", "success", "warning", "error"):
            self.state_lbl.remove_css_class(cls)
        if st == State.RUNNING:
            self.state_lbl.add_css_class("state-running")
            self.state_lbl.add_css_class("success")
        elif st == State.STOPPED:
            self.state_lbl.add_css_class("state-stopped")
        else:
            self.state_lbl.add_css_class("state-busy")
            self.state_lbl.add_css_class("warning")
        cfg = c.cfg
        self.name_lbl.set_text(cfg["name"])
        ed = "Java Edition" if c.is_java else "Bedrock Edition"
        extra = ""
        if st == State.STOPPED and c.last_exit not in (None, 0):
            extra = f" · last exit code {c.last_exit}"
        self.detail_lbl.set_text(
            f"{ed} {cfg.get('version') or ''} · port {c.port()} ({'TCP' if c.is_java else 'UDP'})"
            f" · {c.directory}{extra}")
        self.count_lbl.set_text(f"{len(c.players)} / {c.max_players or '?'}")
        self.start_btn.set_sensitive(st == State.STOPPED)
        self.stop_btn.set_sensitive(st in (State.STARTING, State.RUNNING, State.RESTARTING))
        self.restart_btn.set_sensitive(st in (State.RUNNING, State.STARTING))
        self.cmdbar.send_btn.set_sensitive(c.running)

    def refresh_players(self):
        """Rebuild the Players tab: a row per online player and the connection help."""
        for r in self._player_rows:
            self.players_group.remove(r)
        self._player_rows = []
        c = self.ctrl
        if not c:
            return
        self.players_group.set_title(f"Online players ({len(c.players)} of {c.max_players or '?'})")
        if not c.players:
            r = Adw.ActionRow(title="No one is online" if c.running else "The server is not running")
            r.add_css_class("dim-label")
            self.players_group.add(r)
            self._player_rows.append(r)
        for name in c.players:
            r = Adw.ActionRow(title=name)
            r.set_use_markup(False)
            r.add_prefix(Gtk.Image(icon_name="avatar-default-symbolic"))
            # Bedrock gamertags can have spaces: quote them (a quote in a name would end the quoting)
            q = f'"{name.replace(chr(34), "")}"' if " " in name else name
            for label, cmd, destructive in (
                    ("Op", f"op {q}", False),
                    ("Kick", f"kick {q}", True),
                    *((("Ban", f"ban {q}", True),) if c.is_java else ())):
                b = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
                if destructive:
                    b.add_css_class("destructive-action" if label == "Ban" else "flat")
                else:
                    b.add_css_class("flat")
                if label == "Ban":
                    b.connect("clicked", lambda _b, n=name, cm=cmd: confirm(
                        self, f"Ban {n}?", f"{n} will not be able to join until pardoned.", "Ban",
                        lambda: self.ctrl.send(cm), destructive=True))
                else:
                    b.connect("clicked", lambda _b, cm=cmd: self.ctrl.send(cm))
                r.add_suffix(b)
            self.players_group.add(r)
            self._player_rows.append(r)
        self.connect_group.refresh(c)

    def refresh_java_banner(self, recheck=False):
        """Show the "Install Java" banner if a Java server needs a newer Java (the service looks
        for it; recheck=True makes it look again rather than use what it found before)."""
        c = self.ctrl
        if not c or not c.is_java:
            self.banner.set_revealed(False)
            return

        def done(ok, res):
            """Show or hide the banner for the Java found."""
            if not ok or c is not self.ctrl:
                return
            exe, major, req = res["exe"], res["major"], res["required"]
            if exe and major and major >= req:
                self.banner.set_revealed(False)
            else:
                found = f" (found Java {major})" if major else ""
                self.banner.set_title(f"This server needs Java {req} or newer, which is not installed{found}.")
                self.banner.set_revealed(True)
        c.call("server.java", {"recheck": recheck}, done)

    def set_settings_dirty(self, dirty):
        """The Settings tab reports whether it has unsaved edits."""
        self._settings_dirty = dirty

    def toast(self, text):
        """Show a short message at the bottom of the window."""
        self.toasts.add_toast(Adw.Toast.new(text))

    # ---- actions ---------------------------------------------------------
    def install_java(self):
        """Install the Java the server needs with apt (pkexec asks for the password)."""
        c = self.ctrl
        if not c:
            return
        pkg = f"openjdk-{c.required_java()}-jre-headless"
        self.banner.set_button_label("")
        c.info(f"Installing {pkg} (you will be asked for your password)…")

        def job():
            """In the background: run apt and copy its output to the console."""
            p = subprocess.Popen(["pkexec", "env", "DEBIAN_FRONTEND=noninteractive",
                                  "apt-get", "install", "-y", pkg],
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                 env=core.host_env())
            for line in p.stdout:
                ui(c.log, line.rstrip(), "sys")
            return p.wait()

        def done(code):
            """apt finished: report and have the service look for Java again."""
            self.banner.set_button_label("Install Java…")
            if code == 0:
                c.info(f"{pkg} installed.")
                self.toast("Java installed.")
            else:
                c.info(f"Java installation failed or was cancelled (exit code {code}). "
                       f"You can install it manually: sudo apt install {pkg}")
            self.refresh_java_banner(recheck=True)

        def fail(e):
            """The installer couldn't be run: tell the user the command."""
            self.banner.set_button_label("Install Java…")
            c.info(f"Could not run the installer: {e}. Run: sudo apt install {pkg}")
        self.stack.set_visible_child_name("console")
        core.run_async(job, done, fail)

    def update_server(self):
        """Download the newest official server over the stopped one, after asking."""
        c = self.ctrl
        if not c:
            return
        if c.state != State.STOPPED:
            return self.toast("Stop the server before updating it.")
        body = ("The newest official server will be downloaded and installed. "
                "Worlds and settings are kept, but a new version can't be undone for an existing world"
                " — make a backup first.")
        self.stack.set_visible_child_name("console")
        confirm(self, "Update server software?", body, "Update",
                lambda: c.call("server.update",
                               on_done=lambda ok, r: self.toast(str(r) if ok else f"Update failed: {r}")))

    def backup_world(self):
        """Back up the stopped server's world and settings now (Settings tab button)."""
        c = self.ctrl
        if not c:
            return
        if c.state != State.STOPPED:
            return self.toast("Stop the server before backing up, so the world is fully saved.")
        self.stack.set_visible_child_name("console")
        c.call("backups.create", {"world": True, "config": True},
               lambda ok, r: self.toast("Backup saved and checked." if ok else f"Backup failed: {r}"))

    def about(self):
        """Show the About dialog: what the app does, what's new, links, credits and the details
        to give when asking for help."""
        d = Adw.AboutDialog(
            application_name=APP_NAME, version=APP_VERSION, application_icon=APP_ID,
            developer_name="NickLeStrange", developers=["NickLeStrange"],
            copyright="© 2026 NickLeStrange", license_type=Gtk.License.AGPL_3_0,
            website=REPO_URL, issue_url=REPO_URL + "/issues",
            comments=(
                "Set up and run your own Minecraft servers, for Java Edition and Bedrock Edition, "
                "without typing commands.\n\n"
                "Pick an edition and a version, and the app downloads the official server from "
                "Mojang and gets it ready. Then start and stop it, follow the console, see who's "
                "online, change the settings, add data packs, resource packs and add-ons, send "
                "scheduled messages and restarts, and make and restore backups.\n\n"
                "Your servers keep running in the background when the window is closed. With "
                "remote access set up, you and the people you choose can also look after them from "
                "a browser on any phone or computer in your home.\n\n"
                + AI_NOTE + "\n\n" + SECURITY_NOTE),
            release_notes_version=APP_VERSION,
            release_notes=_release_notes(),
            debug_info=self._debug_info(), debug_info_filename="overworldly-info.txt")
        d.add_link("User Guide", GLib.filename_to_uri(GUIDE))
        d.add_link("Source Code", version.source_url())
        d.add_credit_section("Written with", ["Claude, an AI model by Anthropic https://www.anthropic.com/claude"])
        d.add_legal_section("How this app is made", None, Gtk.License.CUSTOM,
                            AI_NOTE + "\n\n" + SECURITY_NOTE)
        d.add_acknowledgement_section("Built with", [
            "GTK https://gtk.org", "libadwaita https://gnome.pages.gitlab.gnome.org/libadwaita/",
            "Python https://www.python.org", "Caddy (web portal) https://caddyserver.com"])
        d.add_legal_section(
            "Minecraft", None, Gtk.License.CUSTOM,
            "Not an official Minecraft product. Not approved by or associated with Mojang or "
            "Microsoft. Minecraft is a trademark of Mojang Synergies AB. The server software is "
            "downloaded from Mojang, and its EULA applies. The app's icon is original artwork.")
        d.add_legal_section(
            "License", None, Gtk.License.CUSTOM,
            GLib.markup_escape_text(
                "This app is free software: you can use it, read and change its code, and share "
                "it, changed or not, under the terms of the " + version.LICENSE_NAME + ". If you "
                "share it, or let people use a changed version over a network (such as the web "
                "portal), you must offer them its source code under the same license. The source "
                "code of this version: " + version.source_url() + "\n\n"
                + (version.license_text() or "The LICENSE file is missing. The license is at "
                   "https://www.gnu.org/licenses/agpl-3.0.html"), -1))
        d.present(self)   # the page is built when shown, so the summary is added after this
        _about_summary(d, "Set up and run your own Minecraft servers, for Java Edition and Bedrock "
                          "Edition, without typing commands. Look after them here, or from any "
                          "phone or computer in your home with the web portal.\n\n"
                          "Made by NickLeStrange with Claude, an AI model by Anthropic, with "
                          "security as a first priority. See Details.")

    def _debug_info(self):
        """What to include when asking for help: versions, how the app runs, where the logs are."""
        system = bool(getattr(self.client, "system", False))
        log = ("journalctl -u mc-server-manager" if system else
               os.path.join(GLib.get_user_cache_dir(), "mc-server-manager", "service.log"))
        return "\n".join([
            f"{APP_NAME} {APP_VERSION}",
            "Background service version: " + (getattr(self.client, "service_version", None) or "unknown"),
            "Running from: " + ("AppImage" if os.environ.get("APPIMAGE") else "the app folder"),
            "Background service: " + ("system service (remote access set up)" if system else
                                      "this user's own service"),
            f"Service log: {log}",
            f"Python {sys.version.split()[0]}",
            f"GTK {Gtk.get_major_version()}.{Gtk.get_minor_version()}.{Gtk.get_micro_version()}",
            f"libadwaita {Adw.get_major_version()}.{Adw.get_minor_version()}.{Adw.get_micro_version()}",
            f"Servers: {len(self.ctrls) if hasattr(self, 'ctrls') else '?'}",
        ]) + "\n"

    # ---- running in the system tray ----------------------------------------
    def _tray_ready(self):
        """True when the tray icon is showing, so hiding the window is safe."""
        return bool(self.tray and self.tray._registered)

    def _on_tray_toggled(self, action, value):
        """The "Run in Background" menu item: turn tray mode on (if there's a tray) or off."""
        if value.get_boolean():
            if not tray.tray_available():
                d = Adw.AlertDialog.new(
                    "No system tray found",
                    "Your desktop isn't showing tray icons, so the app can't run there. On Ubuntu, "
                    "turn on “Ubuntu AppIndicators” in the Extensions app, then try again.")
                d.add_response("ok", "OK")
                d.present(self)
                return
            self._enable_tray()
            self.toast("Closing or minimizing the window now keeps the app running in the system tray.")
        else:
            self._disable_tray()
            self.toast("Closing the window quits the app again.")
        self.cfg.data["tray"] = value.get_boolean()
        self.cfg.save()

    def _enable_tray(self):
        """Show the tray icon; closing/minimizing then hides the window instead."""
        if not self.tray:
            self.tray = tray.TrayIcon(APP_ID, APP_NAME, APP_ID, self.toggle_window,
                                      self._tray_menu, on_lost=self._tray_lost, icon_file=ICON_FILE)
            self.tray.start()
        self.tray_action.set_state(GLib.Variant.new_boolean(True))
        self._tray_summary = None
        self._apply_minimize_button()

    def _disable_tray(self):
        """Remove the tray icon and make sure the window is visible."""
        if self.tray:
            self.tray.stop()
            self.tray = None
        self.tray_action.set_state(GLib.Variant.new_boolean(False))
        self._apply_minimize_button()
        if not self.get_visible():
            self.show_window()

    def _tray_lost(self):
        """The tray disappeared: bring the window back so the app isn't unreachable."""
        # The tray went away (e.g. the extension was turned off): never leave the window unreachable.
        if not self.get_visible():
            self.show_window()

    def _apply_minimize_button(self):
        """Point the title bar's minimize button at the tray while tray mode is on."""
        target = "win.to-tray" if self.tray else "window.minimize"

        def walk(w):
            """Find the minimize buttons in the widget tree and re-point them."""
            if isinstance(w, Gtk.Button) and w.get_action_name() in ("window.minimize", "win.to-tray"):
                w.set_action_name(target)
            c = w.get_first_child()
            while c:
                walk(c)
                c = c.get_next_sibling()
        walk(self)
        return False

    def _watch_minimized(self, *_):
        """Once the window exists, watch its minimized state (X11 only reports it)."""
        # X11 desktops report minimizing from outside the app (Wayland doesn't tell apps).
        surface = self.get_surface()
        if isinstance(surface, Gdk.Toplevel):
            surface.connect("notify::state", self._on_surface_state)

    def _on_surface_state(self, surface, _pspec):
        """The window was minimized from outside the app: hide it to the tray."""
        if surface.get_state() & Gdk.ToplevelState.MINIMIZED and self._tray_ready() and self.get_visible():
            self.hide_to_tray()

    def hide_to_tray(self):
        """Hide the window; the first time, a notification says the app is still running."""
        self.set_visible(False)
        if self.tray:
            self.tray.menu_changed()
        if not self._tray_note_shown:
            self._tray_note_shown = True
            n = Gio.Notification.new("Still running in the system tray")
            n.set_body("Your servers keep running. Click the tray icon to open the window again.")
            self.get_application().send_notification("tray", n)

    def show_window(self):
        """Show the window again from the tray."""
        self.set_visible(True)
        self.present()
        self._apply_minimize_button()
        if self.tray:
            self.tray.menu_changed()

    def toggle_window(self):
        """The tray icon was clicked: hide the window if it's in front, else show it."""
        if self.get_visible() and self.is_active():
            self.hide_to_tray()
        else:
            self.show_window()

    def _tray_menu(self):
        """The tray icon's menu: (label, callback, enabled) items, None for a separator.

        Show/Hide, one line per server with its state, and Quit.
        """
        items = [("Hide Window" if self.get_visible() else "Show Window", self.toggle_window, True), None]
        for c in self.ctrls.values():
            line = f"{c.cfg['name']}: {c.state}"
            if c.state == State.RUNNING:
                line += f" · {len(c.players)} online"
            items.append((line, None, False))
        if not self.ctrls:
            items.append(("No servers yet", None, False))
        items += [None, ("Quit", self.request_quit, True)]
        return items

    def _update_tray(self):
        """Update the tray tooltip and menu when the servers' states or players change."""
        if not self.tray:
            return
        running = [c for c in self.ctrls.values() if c.is_active()]
        players = sum(len(c.players) for c in running)
        summary = (f"{len(running)} server{'s' if len(running) != 1 else ''} running, "
                   f"{players} player{'s' if players != 1 else ''} online") if running else "No servers running"
        states = tuple((c.cfg["name"], c.state, len(c.players)) for c in self.ctrls.values())
        if (summary, states) != self._tray_summary:
            self._tray_summary = (summary, states)
            self.tray.set_tooltip(summary)
            self.tray.menu_changed()

    # ---- quitting --------------------------------------------------------
    def _on_close_request(self, *_):
        """The window is closing: hide to the tray if tray mode is on, otherwise quit (after asking
        to stop running servers). Returns True to keep the window open.
        """
        if self._quitting:
            return False
        if self._tray_ready():
            self.hide_to_tray()
            return True
        return self._blocks_quit()

    def request_quit(self):
        """Quit for real (the tray menu's Quit), stopping running servers safely first."""
        self.show_window()
        if not self._blocks_quit():
            self._quitting = True
            self.close()

    def _blocks_quit(self):
        """Return True (and ask) if the window shouldn't just close now.

        The servers run in the background service, so with servers running (or a download or
        backup going) the user chooses: keep them running in the background, or stop them safely
        and quit. With nothing running, the service is told it can quit too.
        """
        running = [c for c in self.ctrls.values() if c.running or c.state == State.BUSY]
        if not running:
            if not self.client.system:    # the system service keeps running for the portal
                try:
                    self.client.call_sync("service.stop", timeout=3)
                except client.ServiceError:
                    pass
            self._quitting = True
            return False
        names = ", ".join(c.cfg["name"] for c in running)
        d = Adw.AlertDialog.new("Keep the servers running?",
                                f"These servers are running or busy: {names}.\n\nThey can keep running in the "
                                "background (open the app again to manage them), or be stopped safely (worlds "
                                "are saved) before the app closes.")
        d.add_response("cancel", "Cancel")
        d.add_response("stop", "Stop Servers & Quit")
        d.add_response("keep", "Keep Running")
        d.set_response_appearance("stop", Adw.ResponseAppearance.DESTRUCTIVE)
        d.set_response_appearance("keep", Adw.ResponseAppearance.SUGGESTED)
        d.set_default_response("keep")
        d.set_close_response("cancel")

        def answer(_d, r):
            """Act on the choice."""
            if r == "keep":
                self._quitting = True
                self.client.close()
                self.close()
            elif r == "stop":
                self._stop_all_and_quit(running)
        d.connect("response", answer)
        d.present(self)
        return True

    def _stop_all_and_quit(self, running):
        """Have the service stop every server safely (and then quit), and close the window when
        they have all exited."""
        self._quitting = True
        if self.client.system:
            for c in running:          # the system service itself keeps running
                c.call("server.stop")
        else:
            self.client.call("service.stop", {"stop_servers": True})
        self.toast("Stopping servers…")
        self.set_sensitive(False)

        def check():
            """Polled every 300 ms: close once every server has exited."""
            if all(not c.running and c.state != State.BUSY for c in running):
                self.close()
                return False
            return True
        GLib.timeout_add(300, check)


class App(Adw.Application):
    """The GTK application: one window, styles and keyboard shortcuts."""
    def __init__(self):
        """Register the application (a second launch just shows the existing window)."""
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.win = None

    def do_startup(self):
        """Load the app's CSS and set up F1 for the user guide."""
        Adw.Application.do_startup(self)
        prov = Gtk.CssProvider()
        prov.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), prov,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.set_accels_for_action("win.help", ["F1"])
        if ICON_FILE:   # so the app finds its icon even when it isn't installed in a theme
            Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(
                os.path.dirname(ICON_FILE))
        Gtk.Window.set_default_icon_name(APP_ID)

    def do_activate(self):
        """Create the window the first time (connecting to the background service, which is
        started if it isn't running), and bring it to the front."""
        if not self.win:
            try:
                conn = client.ServiceClient(on_event=lambda ev: None)
                self.win = MainWindow(self, conn)
            except client.ServiceError as e:
                self.win = Adw.ApplicationWindow(application=self, title=APP_NAME, default_width=560,
                                                 default_height=360)
                tv = Adw.ToolbarView()
                tv.add_top_bar(Adw.HeaderBar())
                tv.set_content(Adw.StatusPage(icon_name="dialog-error-symbolic",
                                              title="Couldn't start the background service",
                                              description=str(e)))
                self.win.set_content(tv)
        self.win.present()


def main():
    """Run the app; returns its exit code."""
    GLib.set_application_name(APP_NAME)
    return App().run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
