# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""Kits: sets of items that players get by typing  !kit <name>  in the chat (Java Edition) or
/kit <name>  (Bedrock Edition).

Each server has its own kits in its settings (cfg["kits"]), and the times players claimed them
in cfg["kit_claims"] ({kit id: {player name in lower case: time}}). A kit is

    {"id", "name" (what players type), "desc", "enabled",
     "allow": "everyone" | "players", "players": [names],
     "limit": "none" | "once" | "every", "every", "unit" (minutes, hours or days),
     "items": [{"item", "count", "name" (custom name), "enchants": [[id, level]], "potion",
                "unbreakable"}]}

The items are given by a small data pack the app writes into the world (PACK, one function per
kit), so a kit is one console command whatever its size: operators see a single "[Server: …]"
line in their chat instead of one for every item, and nobody else sees anything. The player is
told privately (tellraw) what happened; the details go to the console.

How an item is written depends on the Minecraft version: item components since 1.20.5 (with a
simpler enchantment list since 1.21.5), NBT tags from 1.13 to 1.20.4. The version is told by the
server's data pack format. Kits need 1.13 or newer.

Bedrock Edition doesn't show the chat in its console, so there the app writes a small behavior
pack with a script instead (BEDROCK_PACK): it adds a /kit command that any player may use and
prints each request in the console, where the app reads it. That needs the server setting
content-log-console-output-enabled (CONTENT_LOG), which also lets other add-ons' warnings and
errors show in the console; the user is asked before it's turned on. The script's lines carry a
secret token (cfg["kit_token"]), so another add-on can't pose as a player. The app answers as it
does on Java, and gives the items through the script (scriptevent from the console: names and
enchantments), or with /give for potions and tipped arrows, which scripts can't make yet.
Bedrock kits need 1.21.90 or newer (custom commands in @minecraft/server 2.0.0).

Nothing here imports the rest of the app, so it can be tested alone.
"""

import json
import os
import re
import shutil
import time
import uuid

# The data pack (a folder in <world>/datapacks) and its namespace. Named after the app's internal
# name, not its public one, so a rename of the app can't affect them.
PACK = "mcsm-kits"
NAMESPACE = "mcsm_kits"
UNITS = {"minutes": 60, "hours": 3600, "days": 86400}
MAX_KITS = 100
MAX_ITEMS = 54           # a double chest
MAX_COUNT = 2304         # a full inventory of 64-item stacks
MAX_ENCHANTS = 20
MAX_PLAYERS = 500
MAX_LEVEL = 255
STACK = 64               # each give line hands out at most this many (fits any item's limit)
RESERVED = {"list", "help"}   # !kit list and !kit help show the kits
THROTTLE = 2.0           # seconds a player must wait between two !kit requests
POTION_ITEMS = {"potion", "splash_potion", "lingering_potion", "tipped_arrow"}
BOOK = "enchanted_book"

# Data pack formats where the way of writing things changed.
FMT_COMPONENTS = 41      # 1.20.5: item components instead of NBT tags
FMT_FUNCTION_DIR = 45    # 1.21: data/<ns>/function instead of .../functions
FMT_ENCHANT_MAP = 71     # 1.21.5: enchantments={id:level} (no "levels"), text as SNBT
FMT_MIN_MAX = 82         # 1.21.9: pack.mcmeta has min_format and max_format
FMT_OLDEST = 4           # 1.13 and 1.14 (1.13's server.jar doesn't say its format)

NAME_RE = re.compile(r"[a-z0-9_-]{1,32}")
ID_RE = re.compile(r"(?:[a-z0-9_.-]+:)?[a-z0-9_./-]{1,100}")
PLAYER_RE = re.compile(r"[A-Za-z0-9_]{1,16}")
KIT_ID_RE = re.compile(r"[a-z0-9]{1,40}")

# "!kit starter" in the chat. Anchored to the server's own log prefix, then "<name>" (or "[Not
# Secure] <name>" when the message isn't signed), so the text of a chat message can't pose as
# another player: a player can only ever ask for themselves.
RE_REQUEST = re.compile(r"^\[\d{2}:\d{2}:\d{2}\] \[[^\]<>]+/INFO\]: (?:\[Not Secure\] )?"
                        r"<([A-Za-z0-9_]{1,16})> !kits?(?:\s+(\S{1,40}))?\s*$", re.IGNORECASE)
# The server couldn't load one of the kits (when it starts or reloads its data packs), for
# example because an item in it doesn't exist in its version. Running such a kit later prints
# nothing at all, so the kits that failed are remembered and refused.
# Anchored to the server's own ERROR line, so a player typing the words in the chat can't block a kit.
RE_FAILED = re.compile(r"^\[\d{2}:\d{2}:\d{2}\] \[[^\]<>]+/ERROR\]: Failed to load function "
                       + NAMESPACE + r":kit/([a-z0-9]+)$")
# The server is loading its data packs again (each load reports its failures again).
RE_RELOADING = re.compile(r"^\[\d{2}:\d{2}:\d{2}\] \[[^\]<>]+/INFO\]: (?:System chat: )?Reloading!$")

# ---- Bedrock Edition ----
BEDROCK_PACK = PACK          # <server>/behavior_packs/mcsm-kits
SCRIPT_API = "2.0.0"         # @minecraft/server: the first with custom commands outside beta
BEDROCK_MIN = (1, 21, 90)    # the first server version with it
CONTENT_LOG = "content-log-console-output-enabled"
SCRIPTEVENT_MAX = 2048       # the longest message scriptevent passes on (tried on 1.26.70)
TOKEN_RE = re.compile(r"[0-9a-f]{16}")
# A line the kit script prints: "[2026-12-14 19:50:33:383 WARN] [Scripting] [mcsm-kits <token>] {…}"
# The server's answer to each scriptevent the app sends: not shown.
RE_SENT = re.compile(r"^\[[\d: -]+ INFO\] Script event mcsm:kits has been sent$")
RE_BEDROCK = re.compile(r"^\[[\d: -]+ WARN\] \[Scripting\] \[mcsm-kits ([0-9a-f]{16})\] (\{.*\})$")
BEDROCK_PLAYER_RE = re.compile(r"[A-Za-z0-9 _#-]{1,32}")
BEDROCK_POTION_ITEMS = {"potion", "splash_potion", "lingering_potion", "arrow"}
# Potion types and their data values for /give (a tipped arrow's is one more), as the server
# 1.26.70 itself reports them.
BEDROCK_POTIONS = {n: i for i, n in enumerate("""water mundane long_mundane thick awkward night_vision
    long_night_vision invisibility long_invisibility leaping long_leaping strong_leaping fire_resistance
    long_fire_resistance swiftness long_swiftness strong_swiftness slowness long_slowness water_breathing
    long_water_breathing healing strong_healing harming strong_harming poison long_poison strong_poison
    regeneration long_regeneration strong_regeneration strength long_strength strong_strength weakness
    long_weakness wither turtle_master long_turtle_master strong_turtle_master slow_falling
    long_slow_falling strong_slowness wind_charged weaving oozing infested""".split())}
# Bedrock's enchantments and their highest level (a script can't give more).
BEDROCK_ENCHANTS = {
    "protection": 4, "fire_protection": 4, "feather_falling": 4, "blast_protection": 4,
    "projectile_protection": 4, "thorns": 3, "respiration": 3, "depth_strider": 3, "aqua_affinity": 1,
    "sharpness": 5, "smite": 5, "bane_of_arthropods": 5, "knockback": 2, "fire_aspect": 2, "looting": 3,
    "efficiency": 5, "silk_touch": 1, "unbreaking": 3, "fortune": 3, "power": 5, "punch": 2, "flame": 1,
    "infinity": 1, "luck_of_the_sea": 3, "lure": 3, "frost_walker": 2, "mending": 1, "binding": 1,
    "vanishing": 1, "impaling": 5, "riptide": 3, "loyalty": 3, "channeling": 1, "multishot": 1,
    "piercing": 4, "quick_charge": 3, "soul_speed": 3, "swift_sneak": 3, "wind_burst": 3, "density": 5,
    "breach": 4, "lunge": 3,
}

# Enchantments' usual highest level (shown as a hint; any level from 1 to 255 can be given).
MAX_LEVELS = {
    "protection": 4, "fire_protection": 4, "feather_falling": 4, "blast_protection": 4,
    "projectile_protection": 4, "respiration": 3, "aqua_affinity": 1, "thorns": 3, "depth_strider": 3,
    "frost_walker": 2, "binding_curse": 1, "soul_speed": 3, "swift_sneak": 3, "sharpness": 5,
    "smite": 5, "bane_of_arthropods": 5, "knockback": 2, "fire_aspect": 2, "looting": 3,
    "sweeping": 3, "sweeping_edge": 3, "efficiency": 5, "silk_touch": 1, "unbreaking": 3,
    "fortune": 3, "power": 5, "punch": 2, "flame": 1, "infinity": 1, "luck_of_the_sea": 3, "lure": 3,
    "loyalty": 3, "impaling": 5, "riptide": 3, "channeling": 1, "multishot": 1, "quick_charge": 3,
    "piercing": 4, "density": 5, "breach": 4, "wind_burst": 3, "lunge": 3, "mending": 1,
    "vanishing_curse": 1,
}


def is_bedrock(ctrl_or_cfg):
    """True for a Bedrock server (given its controller or its settings)."""
    cfg = getattr(ctrl_or_cfg, "cfg", ctrl_or_cfg)
    return cfg.get("type") == "bedrock"


def command(bedrock):
    """What players type: "/kit" on Bedrock, "!kit" on Java."""
    return "/kit" if bedrock else "!kit"


def bedrock_supported(version):
    """True if a Bedrock server of this version can run the kit script (or its version isn't known)."""
    have = [int(x) for x in re.findall(r"\d+", version or "")[:3]]
    return len(have) < 3 or tuple(have) >= BEDROCK_MIN


class KitError(ValueError):
    """A kit that can't be saved, with the reason in plain words."""


def new_id():
    """A short random id for a new kit."""
    return uuid.uuid4().hex[:10]


def short(name):
    """An id without the "minecraft:" in front."""
    return name[10:] if name.startswith("minecraft:") else name


def full(name):
    """An id with its namespace ("minecraft:" if it has none)."""
    return name if ":" in name else "minecraft:" + name


def label(name):
    """An id as words: "minecraft:diamond_sword" -> "Diamond Sword"."""
    return short(name).replace("/", " ").replace("_", " ").title()


ROMAN = ["", "I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X"]


def describe_item(it):
    """One item as words, for the console and lists: "2 × Diamond Sword (Sharpness V)"."""
    extra = [f"{label(e)} {ROMAN[lvl] if lvl < len(ROMAN) else lvl}" for e, lvl in it.get("enchants", [])]
    if it.get("potion"):
        extra.append(label(it["potion"]))
    if it.get("unbreakable"):
        extra.append("unbreakable")
    text = f"{it['count']} × {label(it['item'])}"
    if it.get("name"):
        text += f" “{it['name']}”"
    return text + (f" ({', '.join(extra)})" if extra else "")


def describe_limit(kit):
    """How often a kit can be claimed, as words."""
    if kit.get("limit") == "once":
        return "once per player"
    if kit.get("limit") == "every":
        n, unit = kit.get("every", 1), kit.get("unit", "hours")
        if n == 1:
            return "once an hour" if unit == "hours" else f"once a {unit[:-1]}"
        return f"once every {n} {unit}"
    return "no limit"


def say_wait(seconds):
    """A wait as words: "3 h 20 min", "5 min", "40 s"."""
    s = max(0, int(seconds))
    d, rem = divmod(s, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return f"{d} d {h} h" if h else f"{d} d"
    if h:
        return f"{h} h {m} min" if m else f"{h} h"
    return f"{m} min" if m else f"{s} s"


# --------------------------------------------------------------------------
# Checking kits
# --------------------------------------------------------------------------

def _text(v, maxlen, what):
    """A short text without line breaks or formatting codes."""
    if v is None:
        return ""
    if not isinstance(v, str) or len(v) > maxlen:
        raise KitError(f"The {what} must be a text of up to {maxlen} characters.")
    return re.sub(r"[\x00-\x1f\x7f§]", "", v).strip()


def _whole(v, lo, hi, what):
    """A whole number from lo to hi."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or int(v) != v or not lo <= v <= hi:
        raise KitError(f"The {what} must be a whole number from {lo} to {hi}.")
    return int(v)


def _known(name, lists, key, what):
    """An id, checked: well formed, and in the server's own list of them if it's known."""
    if not isinstance(name, str) or not ID_RE.fullmatch(name.strip().lower()):
        raise KitError(f"“{name}” isn't a valid {what} id.")
    name = name.strip().lower()
    known = (lists or {}).get(key)
    if known and short(name) not in known and name not in known:
        raise KitError(f"This server's Minecraft version has no {what} called “{short(name)}”.")
    return short(name)


def clean_item(it, lists=None, bedrock=False):
    """One item of a kit, checked. lists: the server's own lists ("item", "enchantment",
    "potion") when known, so only things its version has are accepted. bedrock: for a Bedrock
    server, whose enchantments and potions have their own names and limits."""
    if not isinstance(it, dict):
        raise KitError("Each item must be an object.")
    if bedrock:
        lists = dict(lists or {}, enchantment=BEDROCK_ENCHANTS, potion=BEDROCK_POTIONS)
    item = _known(it.get("item"), lists, "item", "item")
    if item in ("air", "minecraft:air"):
        raise KitError("Air can't be given.")
    out = {"item": item, "count": _whole(it.get("count", 1), 1, MAX_COUNT, "number of items"),
           "name": _text(it.get("name"), 50, "item's name"), "enchants": [], "potion": "",
           "unbreakable": it.get("unbreakable") is True}
    if bedrock and out["unbreakable"]:
        raise KitError("Bedrock Edition has no unbreakable items.")
    enchants = it.get("enchants") or []
    if not isinstance(enchants, list) or len(enchants) > MAX_ENCHANTS:
        raise KitError(f"An item can have up to {MAX_ENCHANTS} enchantments.")
    seen = set()
    for e in enchants:
        if not isinstance(e, (list, tuple)) or len(e) != 2:
            raise KitError("Each enchantment needs a name and a level.")
        name = _known(e[0], lists, "enchantment", "enchantment")
        if name in seen:
            continue
        seen.add(name)
        top = BEDROCK_ENCHANTS.get(name, MAX_LEVEL) if bedrock else MAX_LEVEL
        if bedrock and _whole(e[1], 1, MAX_LEVEL, "enchantment level") > top:
            raise KitError(f"On Bedrock, {label(name)} goes up to level {top}.")
        out["enchants"].append([name, _whole(e[1], 1, top, "enchantment level")])
    potion_items = BEDROCK_POTION_ITEMS if bedrock else POTION_ITEMS
    if bedrock and short(item) == "tipped_arrow":
        raise KitError("On Bedrock, a tipped arrow is an Arrow with a potion type.")
    if it.get("potion"):
        if short(item) not in potion_items:
            what = "potions and arrows" if bedrock else "potions and tipped arrows"
            raise KitError(f"Only {what} can have a potion type, not {label(item)}.")
        out["potion"] = _known(it["potion"], lists, "potion", "potion")
        if bedrock and (out["name"] or out["enchants"]):
            raise KitError("On Bedrock, potions and tipped arrows can't have a name or enchantments.")
    return out


def clean_kit(k, lists=None, bedrock=False):
    """A kit, checked (KitError says what's wrong)."""
    if not isinstance(k, dict):
        raise KitError("A kit must be an object.")
    kid = k.get("id") or new_id()
    if not isinstance(kid, str) or not KIT_ID_RE.fullmatch(kid):
        raise KitError("A kit has a bad id.")
    name = k.get("name")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name.strip().lower()):
        raise KitError(f"A kit's name is what players type after {command(bedrock)}: 1 to 32 letters, "
                       "digits, - or _, without spaces.")
    if name.strip().lower() in RESERVED:
        raise KitError(f"A kit can't be called “{name.strip().lower()}”: {command(bedrock)} "
                       f"{name.strip().lower()} lists the kits.")
    players = k.get("players") or []
    if not isinstance(players, list) or len(players) > MAX_PLAYERS:
        raise KitError(f"A kit can list up to {MAX_PLAYERS} players.")
    names = []
    for p in players:
        if bedrock:
            if not isinstance(p, str) or not BEDROCK_PLAYER_RE.fullmatch(p.strip()):
                raise KitError(f"“{p}” isn't a Bedrock gamertag (letters, digits and spaces, up to 32).")
        elif not isinstance(p, str) or not PLAYER_RE.fullmatch(p.strip()):
            raise KitError(f"“{p}” isn't a Java player name (letters, digits and _, up to 16).")
        if p.strip().lower() not in {n.lower() for n in names}:
            names.append(p.strip())
    items = k.get("items") or []
    if not isinstance(items, list) or len(items) > MAX_ITEMS:
        raise KitError(f"A kit can have up to {MAX_ITEMS} items.")
    limit = k.get("limit", "none")
    if limit not in ("none", "once", "every"):
        raise KitError("A kit's limit must be none, once or every.")
    unit = k.get("unit", "hours")
    if unit not in UNITS:
        raise KitError("The time must be in minutes, hours or days.")
    allow = k.get("allow", "everyone")
    if allow not in ("everyone", "players"):
        raise KitError("A kit is for everyone, or for the players listed.")
    return {"id": kid, "name": name.strip().lower(), "desc": _text(k.get("desc"), 100, "description"),
            "enabled": k.get("enabled", True) is not False, "allow": allow, "players": names,
            "limit": limit, "every": _whole(k.get("every", 24), 1, 100000, "waiting time"), "unit": unit,
            "items": [clean_item(it, lists, bedrock) for it in items]}


def clean_kits(kits, lists=None, bedrock=False):
    """A server's whole list of kits, checked: names must differ."""
    if not isinstance(kits, list) or len(kits) > MAX_KITS:
        raise KitError(f"A server can have up to {MAX_KITS} kits.")
    out, names, ids = [], set(), set()
    for k in kits:
        k = clean_kit(k, lists, bedrock)
        if k["name"] in names:
            raise KitError(f"Two kits are called “{k['name']}”: players couldn't choose between them.")
        if k["id"] in ids:
            k["id"] = new_id()
        names.add(k["name"])
        ids.add(k["id"])
        out.append(k)
    return out


# --------------------------------------------------------------------------
# Writing items as commands
# --------------------------------------------------------------------------

def _snbt_str(s):
    """A text as a double-quoted SNBT string."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _quoted_json(value):
    """JSON inside a single-quoted SNBT string (for text before 1.21.5)."""
    return "'" + json.dumps(value, ensure_ascii=False).replace("\\", "\\\\").replace("'", "\\'") + "'"


def item_stack(it, fmt):
    """The item as the <item> argument of /give, for a server with this data pack format."""
    item = full(it["item"])
    book = short(it["item"]) == BOOK
    enchants = [(full(e), lvl) for e, lvl in it.get("enchants", [])]
    if fmt >= FMT_COMPONENTS:
        parts = []
        if enchants:
            levels = "{" + ",".join(f"{_snbt_str(e)}:{lvl}" for e, lvl in enchants) + "}"
            if fmt < FMT_ENCHANT_MAP:
                levels = "{levels:" + levels + "}"
            parts.append(("stored_enchantments=" if book else "enchantments=") + levels)
        if it.get("name"):
            parts.append("custom_name=" + (_snbt_str(it["name"]) if fmt >= FMT_ENCHANT_MAP
                                           else _quoted_json(it["name"])))
        if it.get("potion"):
            parts.append("potion_contents={potion:" + _snbt_str(full(it["potion"])) + "}")
        if it.get("unbreakable"):
            parts.append("unbreakable={}")
        return item + ("[" + ",".join(parts) + "]" if parts else "")
    tags = []
    if enchants:
        lst = ",".join(f"{{id:{_snbt_str(e)},lvl:{lvl}s}}" for e, lvl in enchants)
        tags.append(("StoredEnchantments" if book else "Enchantments") + ":[" + lst + "]")
    if it.get("name"):
        tags.append("display:{Name:" + _quoted_json(it["name"]) + "}")
    if it.get("potion"):
        tags.append("Potion:" + _snbt_str(full(it["potion"])))
    if it.get("unbreakable"):
        tags.append("Unbreakable:1b")
    return item + ("{" + ",".join(tags) + "}" if tags else "")


def give_lines(it, fmt, target="@s"):
    """The /give commands for one item of a kit: at most STACK at a time."""
    stack, left, out = item_stack(it, fmt), it["count"], []
    while left > 0:
        n = min(left, STACK)
        out.append(f"give {target} {stack} {n}")
        left -= n
    return out


def function_text(kit, fmt):
    """The function that gives a kit to the player running it (@s)."""
    lines = [f"# Kit “{kit['name']}”, made by the app. Changes made here are overwritten."]
    for it in kit["items"]:
        lines += give_lines(it, fmt)
    return "\n".join(lines) + "\n"


def pack_files(kits, fmt):
    """The data pack's files ({relative path: text}) for these kits, or {} if there's nothing
    to give (then the pack is removed)."""
    live = [k for k in kits if k.get("enabled", True) and k.get("items")]
    if not live:
        return {}
    major, minor = fmt if isinstance(fmt, tuple) else (fmt, 0)
    pack = {"description": "Kits for !kit, made by the app. Changes made here are overwritten."}
    if major >= FMT_MIN_MAX:
        pack.update(min_format=[major, minor], max_format=[major, minor])
    else:
        pack["pack_format"] = major
    files = {"pack.mcmeta": json.dumps({"pack": pack}, indent=2) + "\n"}
    folder = "function" if major >= FMT_FUNCTION_DIR else "functions"
    for k in live:
        files[f"data/{NAMESPACE}/{folder}/kit/{k['id']}.mcfunction"] = function_text(k, major)
    return files


def write_pack(datapacks_dir, kits, fmt):
    """Bring the kit data pack in datapacks_dir up to date. fmt: the server's data pack format
    (major, minor), or None for 1.13. Returns True if anything changed (the server then needs
    /reload, or the change applies at its next start)."""
    return _write_folder(datapacks_dir, PACK, pack_files(kits, fmt or (FMT_OLDEST, 0)))


def _same(path, files):
    """True if the pack folder holds exactly these files with this text."""
    found = {}
    for root, _dirs, names in os.walk(path):
        for n in names:
            p = os.path.join(root, n)
            try:
                with open(p, encoding="utf-8") as f:
                    found[os.path.relpath(p, path)] = f.read()
            except (OSError, UnicodeDecodeError):
                return False
    return found == files


# --------------------------------------------------------------------------
# Bedrock Edition: the kit script
# --------------------------------------------------------------------------

# The script in the behavior pack. %TOKEN% is the server's secret token. It registers /kit (any
# player, cheats not needed), prints each request for the app, and gives the items the app sends
# with  scriptevent mcsm:kits {json}  from the console (a player or command block can't send one
# that's accepted: they aren't the server, and don't know the token).
SCRIPT = """// Kits for /kit, made by the app that runs this server. Changes made here are overwritten.
import { system, world, ItemStack, EnchantmentTypes, ScriptEventSource, CommandPermissionLevel,
  CustomCommandParamType, CustomCommandStatus } from "@minecraft/server";

const TOKEN = "%TOKEN%";
const say = (o) => console.warn("[mcsm-kits " + TOKEN + "] " + JSON.stringify(o));

system.beforeEvents.startup.subscribe((ev) => {
  ev.customCommandRegistry.registerCommand({
    name: "mcsm:kit", description: "Claim a kit (type /kit on its own to see yours)",
    permissionLevel: CommandPermissionLevel.Any, cheatsRequired: false,
    optionalParameters: [{ name: "kit", type: CustomCommandParamType.String }],
  }, (origin, kit) => {
    const p = origin.sourceEntity;
    if (!p || p.typeId !== "minecraft:player") {
      return { status: CustomCommandStatus.Failure, message: "Only players can claim kits." };
    }
    say({ r: "ask", p: p.name, k: kit === undefined ? null : String(kit).slice(0, 40) });
    return { status: CustomCommandStatus.Success };
  });
  say({ r: "ready" });
});

function give(m) {
  const player = world.getPlayers({ name: m.p })[0];
  if (!player) return say({ r: "bad", p: m.p, i: m.i, why: "offline" });
  const problems = new Set();
  let left = m.n;
  while (left > 0) {
    let stack;
    try { stack = new ItemStack(m.i, 1); } catch (e) { return say({ r: "bad", p: m.p, i: m.i, why: "item" }); }
    const n = Math.min(left, stack.maxAmount);
    stack.amount = n;
    if (m.name) stack.nameTag = m.name;
    if (m.e && m.e.length) {
      const ench = stack.getComponent("minecraft:enchantable");
      for (const [id, level] of m.e) {
        const type = EnchantmentTypes.get(id);
        try {
          if (!ench || !type) throw new Error("no");
          ench.addEnchantment({ type, level: Math.min(level, type.maxLevel) });
        } catch (e) { problems.add(id); }
      }
    }
    const rest = player.getComponent("minecraft:inventory").container.addItem(stack);
    if (rest) player.dimension.spawnItem(rest, player.location);
    left -= n;
  }
  if (problems.size) say({ r: "bad", p: m.p, i: m.i, why: "enchant", e: [...problems] });
}

system.afterEvents.scriptEventReceive.subscribe((ev) => {
  if (ev.id !== "mcsm:kits" || ev.sourceType !== ScriptEventSource.Server) return;
  let m;
  try { m = JSON.parse(ev.message); } catch (e) { return; }
  if (!m || m.t !== TOKEN || typeof m.p !== "string" || typeof m.i !== "string") return;
  try { give(m); } catch (e) { say({ r: "bad", p: m.p, i: m.i, why: "error" }); }
});
"""


def new_token():
    """A secret token for a server's kit script."""
    return uuid.uuid4().hex[:16]


def bedrock_pack_uuids(server_id):
    """The kit pack's header and module uuids: fixed for each server."""
    base = f"io.github.McServerManager/kits/{server_id}"
    return (str(uuid.uuid5(uuid.NAMESPACE_URL, base)), str(uuid.uuid5(uuid.NAMESPACE_URL, base + "/script")))


def bedrock_pack_files(server_id, token):
    """The kit behavior pack's files ({relative path: text})."""
    head, module = bedrock_pack_uuids(server_id)
    manifest = {
        "format_version": 2,
        "header": {"name": "Kits", "description": "/kit for this server, made by the app. Changes made "
                   "here are overwritten.", "uuid": head, "version": [1, 0, 0], "min_engine_version": [1, 21, 90]},
        "modules": [{"type": "script", "language": "javascript", "uuid": module, "version": [1, 0, 0],
                     "entry": "scripts/main.js"}],
        "dependencies": [{"module_name": "@minecraft/server", "version": SCRIPT_API}],
    }
    return {"manifest.json": json.dumps(manifest, indent=2) + "\n",
            "scripts/main.js": SCRIPT.replace("%TOKEN%", token)}


def _write_folder(parent, name, files):
    """Make parent/name hold exactly these files (written beside it, then moved into place).
    Returns True if anything changed; files {} removes the folder."""
    path = os.path.join(parent, name)
    if not files:
        if os.path.lexists(path):
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                os.remove(path)
            return True
        return False
    if os.path.isdir(path) and not os.path.islink(path) and _same(path, files):
        return False
    tmp = os.path.join(parent, f".{name}.part")
    shutil.rmtree(tmp, ignore_errors=True)
    for rel, text in files.items():
        p = os.path.join(tmp, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
    if os.path.islink(path) or os.path.isfile(path):
        os.remove(path)
    elif os.path.isdir(path):
        shutil.rmtree(path)
    os.replace(tmp, path)
    return True


def _set_world_entry(world_dir, head, on):
    """Add the kit pack to the world's world_behavior_packs.json, or take it out. Returns True if
    the file changed. Every other entry is kept as it was."""
    path = os.path.join(world_dir, "world_behavior_packs.json")
    current = []
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                current = json.load(f)
        except (OSError, ValueError):
            current = None
        if not isinstance(current, list):
            raise OSError("world_behavior_packs.json in the world folder can't be read, so the kit "
                          "pack couldn't be added to it.")
    others = [e for e in current if not (isinstance(e, dict) and str(e.get("pack_id", "")).lower() == head)]
    new = others + ([{"pack_id": head, "version": [1, 0, 0]}] if on else [])
    if new == current or (not on and not os.path.isfile(path)):
        return False
    os.makedirs(world_dir, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(new, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)
    return True


def live(kits):
    """The kits players can claim: turned on, with items."""
    return [k for k in kits if k.get("enabled", True) and k.get("items")]


def write_bedrock(server_dir, world_dir, cfg):
    """Bring a Bedrock server's kit pack (and its entry in the world's pack list) up to date: there
    while it has kits to claim, gone when it hasn't. Makes cfg["kit_token"] if needed (the caller
    saves the settings). Returns True if anything changed (the server then needs a restart)."""
    on = bool(live(cfg.get("kits") or []))
    if on and not TOKEN_RE.fullmatch(str(cfg.get("kit_token") or "")):
        cfg["kit_token"] = new_token()
    files = bedrock_pack_files(cfg["id"], cfg["kit_token"]) if on else {}
    parent = os.path.join(server_dir, "behavior_packs")
    if on:
        os.makedirs(parent, exist_ok=True)
    changed = _write_folder(parent, BEDROCK_PACK, files) if os.path.isdir(parent) else False
    head = bedrock_pack_uuids(cfg["id"])[0]
    return _set_world_entry(world_dir, head, on) or changed


def bedrock_lines(kit, player, token):
    """The console commands that give a kit to a player on Bedrock: a scriptevent for each item
    (the script makes it, with its name and enchantments), or /give for potions and tipped arrows
    (data value: the potion type)."""
    target = '"' + player.replace('"', "") + '"'
    out = []
    for it in kit["items"]:
        item = full(it["item"])
        if it.get("potion"):
            data = BEDROCK_POTIONS.get(short(it["potion"]), 0) + (short(item) == "arrow")
            left = it["count"]
            while left > 0:
                n = min(left, STACK)
                out.append(f"give {target} {item} {n} {data}")
                left -= n
            continue
        msg = {"t": token, "p": player, "i": item, "n": it["count"]}
        if it.get("name"):
            msg["name"] = it["name"]
        if it.get("enchants"):
            msg["e"] = [[short(e), lvl] for e, lvl in it["enchants"]]
        text = json.dumps(msg, ensure_ascii=False, separators=(",", ":"))
        out.append("scriptevent mcsm:kits " + text[:SCRIPTEVENT_MAX])
    return out


def match_bedrock(line, token):
    """The message the kit script printed (a dict) if the line is one, with this server's token;
    None for anything else."""
    m = RE_BEDROCK.match(line)
    if not m or not token or m.group(1) != token:
        return None
    try:
        msg = json.loads(m.group(2))
    except ValueError:
        return None
    return msg if isinstance(msg, dict) else None


# --------------------------------------------------------------------------
# Players asking for kits
# --------------------------------------------------------------------------

def allowed(kit, player):
    """True if the player may claim this kit."""
    if kit.get("allow") != "players":
        return True
    return player.lower() in {p.lower() for p in kit.get("players", [])}


def wait_left(kit, claims, player, now):
    """Seconds before the player may claim the kit again: 0 if they may now, None if never
    again (a kit for once only that they've had)."""
    last = (claims.get(kit["id"]) or {}).get(player.lower())
    if last is None or kit.get("limit", "none") == "none":
        return 0
    if kit["limit"] == "once":
        return None
    due = last + int(kit.get("every", 24)) * UNITS.get(kit.get("unit"), 3600)
    return max(0, due - now)


def _tell(text, color="gray", extra=None):
    """A private message component: the app's "[Kits]" tag, then the text."""
    parts = [{"text": "[Kits] ", "color": "gold"}, {"text": text, "color": color}]
    return json.dumps({"text": "", "extra": parts + (extra or [])}, ensure_ascii=False)


# Java colour names as Bedrock's § codes.
_CODES = {"gold": "6", "gray": "7", "green": "a", "dark_gray": "8", "red": "c", "white": "f"}


def _tell_bedrock(text, color="gray", extra=None):
    """The same message as Bedrock rawtext."""
    parts = [{"text": "[Kits] ", "color": "gold"}, {"text": text, "color": color}] + (extra or [])
    flat = "".join("§" + _CODES.get(p.get("color"), "7") + p["text"].replace("§", "") for p in parts)
    return json.dumps({"rawtext": [{"text": flat + "§r"}]}, ensure_ascii=False)


class Kits:
    """Answers !kit requests on the servers. save() saves the settings (after a claim)."""

    def __init__(self, save, clock=time.time):
        """See the class text. clock: the time now (changed by tests)."""
        self.save = save
        self.clock = clock
        self._last = {}       # (server id, player in lower case) -> when they last asked
        self._broken = {}     # server id -> ids of the kits the server couldn't load
        self._ready = set()   # Bedrock servers whose kit script has said it's running

    @staticmethod
    def kits(ctrl):
        """The server's kits."""
        return ctrl.cfg.get("kits") or []

    @staticmethod
    def claims(ctrl):
        """When each player last claimed each kit."""
        return ctrl.cfg.setdefault("kit_claims", {})

    def tell(self, ctrl, player, text, color="gray", extra=None):
        """A private message to one player."""
        if is_bedrock(ctrl):
            target = '"' + player.replace('"', "") + '"'
            ctrl.send(f"tellraw {target} {_tell_bedrock(text, color, extra)}", echo=False)
        else:
            ctrl.send(f"tellraw {player} {_tell(text, color, extra)}", echo=False)

    def request(self, ctrl, player, arg):
        """A player typed !kit (arg None) or !kit <arg> in the chat (/kit on Bedrock)."""
        now = self.clock()
        key = (ctrl.cfg.get("id"), player.lower())
        if now - self._last.get(key, -THROTTLE) < THROTTLE:
            return            # asking again and again: ignored, so the console can't be flooded
        self._last[key] = now
        if player not in ctrl.players:
            ctrl.log(f"[Kits] {player} asked for a kit but isn't in the list of online players, so it wasn't given.", "sys")
            return
        kits = live(self.kits(ctrl))
        cmd = command(is_bedrock(ctrl))
        if not arg or arg.lower() in ("list", "help"):
            return self._list(ctrl, player, kits, now)
        kit = next((k for k in kits if k["name"] == arg.lower()), None)
        if kit is None or not allowed(kit, player):
            ctrl.log(f"[Kits] {player} asked for kit “{arg}”: "
                     f"{'not one of their kits' if kit else 'there is no such kit'}.", "sys")
            return self.tell(ctrl, player, f"There's no kit called “{arg}” for you. Type {cmd} to see your kits.")
        if kit["id"] in self._broken.get(ctrl.cfg.get("id"), ()):
            ctrl.log(f"[Kits] {player} asked for kit “{kit['name']}”, but the server couldn't load it.", "warn")
            return self.tell(ctrl, player, f"Sorry, the {kit['name']} kit can't be given right now. "
                                           "The server's owner can see why.", "red")
        left = wait_left(kit, self.claims(ctrl), player, now)
        if left is None:
            ctrl.log(f"[Kits] {player} asked for kit “{kit['name']}” again: it's once per player.", "sys")
            return self.tell(ctrl, player, f"You've already had the {kit['name']} kit. It can be claimed once.")
        if left > 0:
            ctrl.log(f"[Kits] {player} asked for kit “{kit['name']}” too soon ({say_wait(left)} to go).", "sys")
            return self.tell(ctrl, player, f"You can claim the {kit['name']} kit again in {say_wait(left)}.")
        self.give(ctrl, player, kit, claim=True)

    def _list(self, ctrl, player, kits, now):
        """Tell a player which kits they may claim, and when."""
        mine = [k for k in kits if allowed(k, player)]
        if not mine:
            return self.tell(ctrl, player, "There are no kits for you on this server.")
        parts = []
        for k in mine:
            left = wait_left(k, self.claims(ctrl), player, now)
            when = "ready" if left == 0 else "claimed" if left is None else f"in {say_wait(left)}"
            if parts:
                parts.append({"text": ", ", "color": "gray"})
            parts.append({"text": k["name"], "color": "green" if left == 0 else "dark_gray"})
            parts.append({"text": f" ({when})", "color": "gray"})
        parts.append({"text": f". Type {command(is_bedrock(ctrl))} and a name to claim one.", "color": "gray"})
        self.tell(ctrl, player, "Your kits: ", extra=parts)

    def give(self, ctrl, player, kit, claim=False):
        """Give a kit to an online player now. claim=True: counts as their claim (from !kit);
        otherwise it was given from the app and doesn't. Returns False if it couldn't be sent."""
        if kit["id"] in self._broken.get(ctrl.cfg.get("id"), ()):
            return False
        if is_bedrock(ctrl):
            if not self.ready(ctrl):
                return False
            lines = bedrock_lines(kit, player, ctrl.cfg.get("kit_token"))
        else:
            lines = [f"execute as {player} run function {NAMESPACE}:kit/{kit['id']}"]
        if not all(ctrl.send(line, echo=False) for line in lines):
            return False
        what = "; ".join(describe_item(it) for it in kit["items"])
        how = "claimed" if claim else "was given"
        ctrl.log(f"[Kits] {player} {how} kit “{kit['name']}”: {what}.", "sys")
        if claim:
            self.claims(ctrl).setdefault(kit["id"], {})[player.lower()] = self.clock()
            self.save()
        self.tell(ctrl, player, f"You got the {kit['name']} kit.", "green")
        return True

    def broken(self, ctrl):
        """The ids of the kits the server couldn't load (since it last loaded its data packs)."""
        return set(self._broken.get(ctrl.cfg.get("id"), ()))

    def loading(self, ctrl):
        """The server is starting or reloading its data packs: what failed before may load now
        (and a Bedrock server's kit script hasn't started yet)."""
        self._broken.pop(ctrl.cfg.get("id"), None)
        self._ready.discard(ctrl.cfg.get("id"))

    def ready(self, ctrl):
        """True if a Bedrock server's kit script is running (it has said so since the server started)."""
        return ctrl.cfg.get("id") in self._ready

    def started(self, ctrl):
        """A Bedrock server has finished starting: say in the console if its kits can't work."""
        if not is_bedrock(ctrl) or not live(self.kits(ctrl)) or self.ready(ctrl):
            return
        if (ctrl.props.get(CONTENT_LOG) or "").strip().lower() != "true":
            ctrl.log(f"[Kits] Players can't claim kits: the server setting {CONTENT_LOG} is off, so the "
                     "app can't see them typing /kit. Save the kits again in the Kits tab to turn it "
                     "back on, then restart the server.", "warn")
        else:
            ctrl.log("[Kits] The kit add-on didn't start, so players can't claim kits. Restart the "
                     "server; if that doesn't help, look for script errors above.", "warn")

    def on_script(self, ctrl, msg):
        """A message from a Bedrock server's kit script (see SCRIPT)."""
        what = msg.get("r")
        player = msg.get("p")
        if what == "ready":
            self._ready.add(ctrl.cfg.get("id"))
            n = len(live(self.kits(ctrl)))
            ctrl.log(f"[Kits] Players can claim kits with /kit ({n} kit{'' if n == 1 else 's'}).", "sys")
        elif what == "ask" and isinstance(player, str) and BEDROCK_PLAYER_RE.fullmatch(player):
            arg = msg.get("k")
            arg = arg.strip()[:40] if isinstance(arg, str) else None
            self.request(ctrl, player, arg or None)
        elif what == "bad" and isinstance(player, str):
            item = label(str(msg.get("i") or "item")[:100])
            why = msg.get("why")
            if why == "item":
                text = f"this server's Minecraft version has no item called “{item}”"
            elif why == "enchant":
                names = ", ".join(label(str(e)[:40]) for e in (msg.get("e") or [])[:MAX_ENCHANTS])
                text = f"{item} was given without {names}, which can't go on it"
            elif why == "offline":
                return ctrl.log(f"[Kits] {item} wasn't given to {player[:32]}: they left.", "warn")
            else:
                text = f"{item} couldn't be given"
            ctrl.log(f"[Kits] Giving a kit to {player[:32]}: {text}. Change the kit in the Kits tab.", "warn")
            if why != "offline" and player in ctrl.players:
                self.tell(ctrl, player, "Part of the kit couldn't be given. The server's owner can see why.", "red")

    def on_line(self, ctrl, line):
        """A console line that says the server couldn't load a kit: remember it (players asking
        for it are told it can't be given), and say which kit in the console. Returns True if
        the line was about a kit."""
        m = RE_FAILED.match(line)
        if not m:
            return False
        kid = m.group(1)
        self._broken.setdefault(ctrl.cfg.get("id"), set()).add(kid)
        kit = next((k for k in self.kits(ctrl) if k["id"] == kid), None)
        name = kit["name"] if kit else kid
        ctrl.log(f"[Kits] The server couldn't load kit “{name}”: something in it doesn't exist in this "
                 "Minecraft version (the lines below say what). Change the kit in the Kits tab.", "warn")
        return True


def match_request(line):
    """(player, what they asked for or None) if the line is a player typing !kit, else None."""
    m = RE_REQUEST.match(line)
    return (m.group(1), m.group(2)) if m else None
