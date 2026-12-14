# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""Command auto-complete for the console.

Java: the server jar can export its own complete command tree and registries (items, entities,
effects…) with its data generator. That's done once per server version in the background and
cached. Bedrock has no such export, so its commands come from the grammar below, and item,
block and entity names are read from the server's own resource files.

Both editions end up as the same tree (the format of Java's commands.json), and the same code
works out suggestions and a usage hint for what has been typed so far.
"""

import glob
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import zipfile

from gi.repository import GLib

import core

CACHE_DIR = os.path.join(GLib.get_user_cache_dir(), "mc-server-manager", "commands")
# 2: tags (such as #minecraft:curse) are no longer mixed into the lists of real names
CACHE_FORMAT = 2

# arguments that take more than one word, and arguments that take the rest of the line
WIDTH = {"minecraft:block_pos": 3, "minecraft:vec3": 3, "minecraft:vec2": 2, "minecraft:rotation": 2,
         "minecraft:column_pos": 2, "mcsm:pos": 3, "mcsm:pos2": 2}
REST = {"minecraft:message", "minecraft:component", "mcsm:text"}

# Target selectors: @a all players, @p nearest, @r random, @s yourself, @e all entities, @n nearest
# entity.
SELECTORS_PLAYERS = ["@a", "@p", "@r", "@s"]
SELECTORS_ALL = ["@a", "@e", "@p", "@r", "@s", "@n"]
COLORS = ["black", "dark_blue", "dark_green", "dark_aqua", "dark_red", "dark_purple", "gold", "gray",
          "dark_gray", "blue", "green", "aqua", "red", "light_purple", "yellow", "white", "reset"]
# Java argument types ("parsers") with a small fixed set of values.
FIXED = {
    "brigadier:bool": ["true", "false"],
    "minecraft:gamemode": ["survival", "creative", "adventure", "spectator"],
    "minecraft:team_color": COLORS,
    "minecraft:entity_anchor": ["eyes", "feet"],
    "minecraft:heightmap": ["world_surface", "motion_blocking", "motion_blocking_no_leaves", "ocean_floor"],
    "minecraft:template_mirror": ["none", "front_back", "left_right"],
    "minecraft:template_rotation": ["none", "clockwise_90", "counterclockwise_90", "180"],
    "minecraft:swizzle": ["x", "y", "z", "xy", "xz", "yz", "xyz"],
    "minecraft:operation": ["=", "+=", "-=", "*=", "/=", "%=", "<", ">", "><"],
    "minecraft:scoreboard_slot": ["list", "sidebar", "below_name"] + [f"sidebar.team.{c}" for c in COLORS[:-1]],
    "minecraft:objective_criteria": ["dummy", "trigger", "deathCount", "playerKillCount", "totalKillCount",
                                     "health", "xp", "level", "food", "air", "armor"],
    "minecraft:dimension": ["overworld", "the_nether", "the_end"],
}
# Java parsers whose values are a registry
REGISTRY_OF = {"minecraft:item_stack": "item", "minecraft:item_predicate": "item",
               "minecraft:block_state": "block", "minecraft:block_predicate": "block",
               "minecraft:particle": "particle_type"}


def _label(key):
    """An argument's name as shown (the grammar may store "name#2" for a second meaning)."""
    return key.split("#")[0]


def _short(name):
    """Drop the "minecraft:" namespace (both forms work in commands; the short one is easier to
    read).
    """
    return name[10:] if name.startswith("minecraft:") else name


# --------------------------------------------------------------------------
# Words of a command line
# --------------------------------------------------------------------------

def tokenize(text):
    """Split into words, keeping [..], {..} and "..." together. Returns [(start, word)]."""
    words, i, n = [], 0, len(text)
    while i < n:
        if text[i] == " ":
            i += 1
            continue
        start, depth, quote = i, 0, None
        while i < n:
            ch = text[i]
            if quote:
                if ch == "\\":
                    i += 1
                elif ch == quote:
                    quote = None
            elif ch in "\"'":
                quote = ch
            elif ch in "[{(":
                depth += 1
            elif ch in "]})":
                depth = max(depth - 1, 0)
            elif ch == " " and depth == 0:
                break
            i += 1
        words.append((start, text[start:i]))
    return words


# Patterns for deciding whether a typed word fits a number or coordinate argument.
NUM = re.compile(r"^-?\d+(\.\d+)?$|^-?\.\d+$")
INT = re.compile(r"^-?\d+$")
COORD = re.compile(r"^[~^]?(-?\d*\.?\d*)$")


def _accepts(node, word):
    """Could this argument node take this (complete) word?"""
    p = node.get("parser", "")
    if p == "brigadier:integer":
        return bool(INT.match(word))
    if p in ("brigadier:float", "brigadier:double"):
        return bool(NUM.match(word))
    if p == "brigadier:bool":
        return word in ("true", "false")
    if p in WIDTH:
        return bool(COORD.match(word))
    if p == "minecraft:gamemode":
        return word in FIXED[p]
    if p == "mcsm:choice":
        vals = node.get("properties", {}).get("values")
        return vals is None or word in vals
    return bool(word)


# --------------------------------------------------------------------------
# Command data for one server
# --------------------------------------------------------------------------

class Commands:
    """A command tree, the name lists its arguments draw from, and the completion logic."""

    def __init__(self, tree, lists, exact):
        """tree: the command tree in the format of Java's commands.json (nodes with "type",
        "children", "executable", "parser", "properties", "redirect"). lists: name lists for
        argument values (items, blocks, effects…). exact: True if the tree came from the server
        itself.
        """
        self.tree = tree
        self.lists = lists
        self.exact = exact          # True when it came from the server itself
        self.lists["command"] = sorted(tree.get("children", {}))

    # ---- walking the tree --------------------------------------------------
    def _resolve(self, path):
        """The node at a path of child names from the root (used for "redirect")."""
        node = self.tree
        for p in path:
            node = node.get("children", {}).get(p)
            if node is None:
                return self.tree
        return node

    def _children(self, node):
        """What can follow this node.

        A "redirect" node continues like the node it points at (e.g. "execute as @a" goes back to
        the "execute" options). A node with no children that can't run on its own, like "execute
        … run", is followed by a whole new command, so its children are the root's.
        """
        if "redirect" in node:
            return self._resolve(node["redirect"]).get("children", {})
        if not node.get("children") and not node.get("executable") and node is not self.tree:
            return self.tree.get("children", {})     # e.g. "execute … run": a whole new command
        return node.get("children", {})

    def _advance(self, words):
        """All the places in the tree the complete words could lead to: [(node, used words)]."""
        result = []
        pending = [(self.tree, 0, [])]
        while pending:
            node, i, path = pending.pop()
            if i >= len(words):
                result.append((node, path))
                continue
            for name, child in self._children(node).items():
                if child.get("type") == "literal":
                    if words[i] == name:
                        pending.append((child, i + 1, path + [name]))
                    continue
                p = child.get("parser", "")
                if p in REST or (p == "brigadier:string" and child.get("properties", {}).get("type") == "greedy"):
                    result.append((child, path + [f"<{_label(name)}>"]))   # swallows the rest of the line
                    continue
                w = WIDTH.get(p, 1)
                if i + w <= len(words) and all(_accepts(child, x) for x in words[i:i + w]):
                    pending.append((child, i + w, path + [f"<{_label(name)}>"]))
                elif i + w > len(words) and all(_accepts(child, x) for x in words[i:]):
                    # a multi-word argument that's only partly typed: stay inside it
                    result.append(({"_inside": child}, path + [f"<{_label(name)}>"]))
            if len(pending) > 400:   # guard against odd input exploding
                break
        return result

    # ---- values for an argument -------------------------------------------
    def values(self, name, node, players):
        """Example values for an argument, for the suggestion list.

        name is the argument's name in the tree, node its tree node, players the online players.
        Player arguments get online names plus @ selectors; others get the matching list (items,
        blocks, effects…) or fixed choices. Free text and numbers get nothing.
        """
        p = node.get("parser", "")
        props = node.get("properties", {})
        if p in ("minecraft:entity", "minecraft:score_holder", "minecraft:game_profile", "mcsm:target"):
            if p == "minecraft:game_profile" or props.get("type") == "players":
                return list(players) + SELECTORS_PLAYERS
            return list(players) + SELECTORS_ALL
        if p in FIXED:
            return FIXED[p]
        if p in REGISTRY_OF:
            return self.lists.get(REGISTRY_OF[p], [])
        if p == "minecraft:resource_location":
            return {"sound": self.lists.get("sound_event", []),
                    "timemarker": ["day", "noon", "night", "midnight"]}.get(_label(name), [])
        if p.startswith("minecraft:resource"):
            return self.lists.get(_short(props.get("registry", "")), [])
        if p in WIDTH:
            return ["~", "^"]
        if p == "mcsm:choice":
            return props.get("values") or self.lists.get(props.get("list"), [])
        return []

    # ---- the public part ---------------------------------------------------
    def complete(self, text, players=()):
        """Suggestions for the end of `text`: (start of the word to replace, [suggestions], usage)."""
        offset = len(text) - len(text.lstrip())
        if text[offset:offset + 1] == "/":
            offset += 1
        words = tokenize(text[offset:])
        partial_start = len(text)
        if words and not text.endswith(" "):
            s, w = words.pop()
            partial_start, partial = offset + s, w
        else:
            partial = ""
        done = [w for _, w in words]
        places = self._advance(done)

        found, seen = [], set()

        def add(v, kind):
            """Add a suggestion once. kind is "literal" for a command word, else the argument name.
            """
            if v not in seen:
                seen.add(v)
                found.append((v, kind))

        usage_parts = []
        for node, path in places:
            if "_inside" in node:
                add("~", "coordinate")
                usage_parts.append((path, None))
                continue
            if node.get("type") == "argument" and (node.get("parser") in REST or
                                                   node.get("properties", {}).get("type") == "greedy"):
                usage_parts.append((path, None))
                continue
            usage_parts.append((path, node))
            for name, child in sorted(self._children(node).items(), key=lambda kv: kv[0]):
                if child.get("type") == "literal":
                    add(name, "literal")
                else:
                    if child.get("parser") in WIDTH:
                        n = WIDTH[child["parser"]]
                        add(" ".join(["~"] * n), "coordinates")
                    for v in self.values(name, child, players):
                        add(v, name)

        pl = partial.lower()
        pls = _short(pl)
        starts = [s for s in found if s[0].lower().startswith(pl) or (pls != pl and s[0].lower().startswith(pls))]
        contains = [s for s in found if s not in starts and len(pls) >= 2 and pls in s[0].lower()]
        sugg = [s for s in starts + contains if s[0] != partial and
                not (s[0].startswith("minecraft:") and s[0][10:] in seen)]
        return partial_start, sugg, self._usage(usage_parts, done)

    def _usage(self, parts, done):
        """How the command goes on, e.g. "give <targets> <item> [<count>]"."""
        if not done or not parts:
            return ""
        path, node = parts[0]
        head = " ".join(path)
        if node is None:
            return head
        return (head + " " + self._describe(node, depth=4)).strip()

    def _describe(self, node, depth):
        """Describe what can follow node, up to depth words deep, for the usage line.

        One possibility is written out and followed further; several are shown as (a | b | <c>),
        and optional parts (when the command could already be run here) are put in [ ].
        """
        kids = self._children(node)
        if not kids or depth == 0:
            return ""
        if kids is self.tree.get("children"):
            return "<command>"
        lits = [k for k, c in kids.items() if c.get("type") == "literal"]
        args = list(dict.fromkeys(f"<{_label(k)}>" for k, c in kids.items() if c.get("type") != "literal"))
        opts = lits[:5] + (["…"] if len(lits) > 5 else []) + args[:3]
        if len(kids) == 1:
            only = next(iter(kids.values()))
            text = (opts[0] + " " + self._describe(only, depth - 1)).strip()
        else:
            text = "(" + " | ".join(opts) + ")"
        if node.get("executable"):
            text = "[" + text + "]"
        return text


# --------------------------------------------------------------------------
# Java: the server's own data
# --------------------------------------------------------------------------

def _strip(node):
    """Keep only the parts of a commands.json node we use (makes the cache much smaller)."""
    out = {k: v for k, v in node.items() if k in ("type", "executable", "parser", "properties", "redirect")}
    if node.get("children"):
        out["children"] = {k: _strip(c) for k, c in node["children"].items()}
    return out


def _jar_key(jar):
    """Size and date of the server jar, so the cache is redone when the jar changes."""
    st = os.stat(jar)
    return f"{st.st_size}-{int(st.st_mtime)}"


def java_cache_path(version, jar):
    """The cache file for this Java version and jar."""
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", version or "unknown")
    return os.path.join(CACHE_DIR, f"java-{safe}-{_jar_key(jar)}.json")


def _data_lists(jar_path):
    """Data-driven registries (enchantments, biomes, structures…) listed from the server jar."""
    found = {}
    try:
        with zipfile.ZipFile(jar_path) as z:
            for n in z.namelist():
                m = re.match(r"data/minecraft/([a-z_/]+)/([a-z0-9_/.-]+)\.json$", n)
                if m:
                    reg, name = m.groups()
                    if reg.startswith("datapacks/"):    # built-in optional packs, not the game's own
                        continue
                    # tags/enchantment holds groups (#minecraft:curse), not enchantments: only
                    # under its full name, so "enchantment" lists real enchantments only
                    keys = (reg,) if reg.startswith("tags/") else (reg, reg.split("/")[-1])
                    for key in keys:
                        found.setdefault(key, set()).add(name)
    except (OSError, zipfile.BadZipFile):
        pass
    return {k: sorted(v) for k, v in found.items()}


def generate_java(jar, version, java):
    """Run the server's data generator and cache its command tree. Returns the cache file or None."""
    out = java_cache_path(version, jar)
    tmp = tempfile.mkdtemp(prefix="mcsm-datagen-")
    try:
        with zipfile.ZipFile(jar) as z:
            bundled = "META-INF/versions.list" in z.namelist()
        if bundled:   # 1.18 and later
            cmd = [java, "-DbundlerMainClass=net.minecraft.data.Main", "-jar", jar]
        else:         # 1.13 – 1.17
            cmd = [java, "-cp", jar, "net.minecraft.data.Main"]
        cmd += ["--reports", "--output", os.path.join(tmp, "out")]
        # run in an empty folder: the generator writes logs/ and libraries/ where it runs
        subprocess.run(cmd, cwd=tmp, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       stdin=subprocess.DEVNULL, timeout=300, env=core.host_env())
        reports = os.path.join(tmp, "out", "reports")
        with open(os.path.join(reports, "commands.json")) as f:
            tree = _strip(json.load(f))
        lists = {}
        try:
            with open(os.path.join(reports, "registries.json")) as f:
                for reg, body in json.load(f).items():
                    lists[_short(reg)] = sorted(_short(e) for e in body.get("entries", {}))
        except (OSError, ValueError):
            pass
        inner = glob.glob(os.path.join(tmp, "versions", "*", "*.jar"))
        for k, v in _data_lists(inner[0] if inner else jar).items():
            lists.setdefault(k, v)
        lists.setdefault("dimension", ["overworld", "the_nether", "the_end"])
        os.makedirs(CACHE_DIR, exist_ok=True)
        # older caches of this version (for a jar that has since been replaced)
        prefix = os.path.basename(out).rsplit("-", 2)[0]   # "java-<version>"
        mine = re.compile(re.escape(prefix) + r"-\d+-\d+\.json")
        for f in os.listdir(CACHE_DIR):
            if mine.fullmatch(f) and f != os.path.basename(out):
                os.remove(os.path.join(CACHE_DIR, f))
        with open(out + ".tmp", "w") as f:
            json.dump({"format": CACHE_FORMAT, "tree": tree, "lists": lists}, f)
        os.replace(out + ".tmp", out)
        return out
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, zipfile.BadZipFile):
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def load_java_cache(version, jar):
    """The cached Commands for this Java version, or None if it hasn't been exported yet."""
    try:
        with open(java_cache_path(version, jar)) as f:
            data = json.load(f)
        if data.get("format") == CACHE_FORMAT:
            return Commands(data["tree"], data["lists"], exact=True)
    except (OSError, ValueError):
        pass
    return None


# --------------------------------------------------------------------------
# A small grammar, for Bedrock (and for Java servers that can't export theirs)
#   word        a word typed as is          a|b|c        one of these words
#   <name:type> something to fill in        [name:type]  the same, but optional
#   @execute    carries on with "execute"   @root        a whole new command follows
# types: target, int, float, bool, string, text (rest of the line), json (rest), pos (x y z),
#        pos2 (two numbers), a|b|c (one of these), or a list name: item, block, entity,
#        effect, enchant, gamerule, gamemode, difficulty, dimension, command
# --------------------------------------------------------------------------

BEDROCK_GRAMMAR = """
aimassist <players:target> clear
aimassist <players:target> set [x_angle:float] [y_angle:float] [max_distance:float] [target_mode:angle|distance] [preset_id:string]
allowlist add|remove <name:string>
allowlist list|on|off|reload
alwaysday [lock:bool]
camera <players:target> clear
camera <players:target> fade [options:text]
camera <players:target> set <preset:string> [options:text]
camerashake add <player:target> [intensity:float] [seconds:float] [shakeType:positional|rotational]
camerashake stop [player:target]
changesetting allow-cheats <value:bool>
changesetting difficulty <difficulty:difficulty>
clear [player:target] [itemName:item] [data:int] [maxCount:int]
clearspawnpoint [player:target]
clone <begin:pos> <end:pos> <destination:pos> [maskMode:replace|masked] [cloneMode:normal|force|move]
clone <begin:pos> <end:pos> <destination:pos> filtered <cloneMode:normal|force|move> <tileName:block>
damage <target:target> <amount:int> [cause:string] [entity:entity|projectile]
daylock [lock:bool]
deop <player:target>
dialogue open <npc:target> <player:target> [sceneName:string]
dialogue change <npc:target> <sceneName:string> [players:target]
difficulty <difficulty:difficulty>
effect <player:target> clear [effect:effect]
effect <player:target> <effect:effect> [seconds:int] [amplifier:int] [hideParticles:bool]
effect <player:target> <effect:effect> infinite [amplifier:int] [hideParticles:bool]
enchant <player:target> <enchantmentName:enchant> [level:int]
event entity <target:target> <eventName:string>
execute as|at <origin:target> @execute
execute align <axes:string> @execute
execute anchored <anchor:eyes|feet> @execute
execute facing <position:pos> @execute
execute facing entity <origin:target> <anchor:eyes|feet> @execute
execute in <dimension:dimension> @execute
execute positioned <position:pos> @execute
execute positioned as <origin:target> @execute
execute rotated <rotation:pos2> @execute
execute rotated as <origin:target> @execute
execute if|unless block <position:pos> <block:block> @execute
execute if|unless blocks <begin:pos> <end:pos> <destination:pos> all|masked @execute
execute if|unless entity <target:target> @execute
execute if|unless score <target:target> <objective:string> matches <range:string> @execute
execute if|unless score <target:target> <objective:string> =|<|<=|>|>= <source:target> <sourceObjective:string> @execute
execute run @root
fill <from:pos> <to:pos> <tileName:block> [mode:destroy|hollow|keep|outline|replace]
fill <from:pos> <to:pos> <tileName:block> replace [replaceTileName:block]
fog <victim:target> push <fogId:string> <userProvidedId:string>
fog <victim:target> pop|remove <userProvidedId:string>
function <name:string>
gamemode <gameMode:gamemode> [player:target]
gamerule [rule:gamerule] [value:string]
give <player:target> <itemName:item> [amount:int] [data:int] [components:json]
help [command:command]
hud <target:target> hide|reset [element:all|paperdoll|armor|tooltips|touch_controls|crosshair|hotbar|health|progress_bar|hunger|air_bubbles|horse_health|status_effects|item_text]
inputpermission query <targets:target> <permission:inputpermission> [state:enabled|disabled]
inputpermission set <targets:target> <permission:inputpermission> <state:enabled|disabled>
kick <name:target> [reason:text]
kill [target:target]
list
locate biome <biome:string>
locate structure <structure:structure> [useNewChunksOnly:bool]
loot give <players:target> loot <loot_table:string>
loot give <players:target> kill <target:target>
loot spawn <position:pos> loot <loot_table:string>
loot spawn <position:pos> kill <target:target>
me <message:text>
mobevent <event:minecraft:pillager_patrols_event|minecraft:wandering_trader_event|minecraft:ender_dragon_event|events_enabled> [value:bool]
msg|tell|w <target:target> <message:text>
music play|queue <trackName:string> [volume:float] [fadeSeconds:float] [repeatMode:play_once|loop]
music stop [fadeSeconds:float]
music volume <volume:float>
op <player:target>
particle <effect:string> [position:pos]
permission list [player:target]
permission reload
place feature|featurerule <name:string> [position:pos]
place jigsaw <pool:string> <target:string> <max_depth:int> [position:pos]
place structure <structure:string> [position:pos]
playanimation <entity:target> <animation:string> [next_state:string] [blend_out_time:float] [stop_expression:string] [controller:string]
playsound <sound:string> [player:target] [position:pos] [volume:float] [pitch:float] [minimumVolume:float]
recipe give|take <player:target> <recipe:string>
reload [all]
replaceitem block <position:pos> slot.container <slotId:int> <itemName:item> [amount:int] [data:int] [components:json]
replaceitem entity <target:target> <slotType:slot> <slotId:int> <itemName:item> [amount:int] [data:int] [components:json]
ride <riders:target> start_riding <ride:target> [teleportRules:teleport_ride|teleport_rider] [howToFill:if_group_fits|until_full]
ride <riders:target> stop_riding|evict_riders
ride <riders:target> summon_rider <entityType:entity> [spawnEvent:string] [nameTag:string]
ride <riders:target> summon_ride <entityType:entity> [rideRules:skip_riders|no_ride_change|reassign_rides] [spawnEvent:string] [nameTag:string]
save hold|query|resume
say <message:text>
schedule on_area_loaded add <from:pos> <to:pos> <function:string>
schedule on_area_loaded add circle <center:pos> <radius:int> <function:string>
schedule on_area_loaded add tickingarea <name:string> <function:string>
scoreboard objectives add <objective:string> dummy [displayName:text]
scoreboard objectives list
scoreboard objectives remove <objective:string>
scoreboard objectives setdisplay list|sidebar [objective:string] [order:ascending|descending]
scoreboard objectives setdisplay belowname [objective:string]
scoreboard players list [playername:target]
scoreboard players reset <player:target> [objective:string]
scoreboard players test <player:target> <objective:string> <min:string> [max:string]
scoreboard players add|remove|set <player:target> <objective:string> <count:int>
scoreboard players random <player:target> <objective:string> <min:int> <max:int>
scoreboard players operation <targetName:target> <targetObjective:string> <operation:=|+=|-=|*=|/=|%=|<|>|><> <selector:target> <objective:string>
scriptevent <messageId:string> <message:text>
setblock <position:pos> <tileName:block> [mode:destroy|keep|replace]
setmaxplayers <maxPlayers:int>
setworldspawn [spawnPoint:pos]
spawnpoint [player:target] [spawnPos:pos]
spreadplayers <x:float> <z:float> <spreadDistance:float> <maxRange:float> <victim:target> [maxHeight:float]
stop
stopsound <player:target> [sound:string]
structure save <name:string> <from:pos> <to:pos> [includeEntities:bool] [saveMode:disk|memory] [includeBlocks:bool]
structure load <name:string> <to:pos> [rotation:0_degrees|90_degrees|180_degrees|270_degrees] [mirror:none|x|z|xz] [includeEntities:bool] [includeBlocks:bool] [waterlogged:bool] [integrity:float] [seed:string]
structure delete <name:string>
summon <entityType:entity> [spawnPos:pos] [spawnEvent:string] [nameTag:string]
summon <entityType:entity> <nameTag:string> [spawnPos:pos]
tag <entity:target> add|remove <name:string>
tag <entity:target> list
teleport|tp <destination:target>
teleport|tp <destination:pos> [checkForBlocks:bool]
teleport|tp <victim:target> <destination:target> [checkForBlocks:bool]
teleport|tp <victim:target> <destination:pos> [checkForBlocks:bool]
tellraw <target:target> <message:json>
testfor <victim:target>
testforblock <position:pos> <tileName:block>
testforblocks <begin:pos> <end:pos> <destination:pos> [mode:all|masked]
tickingarea add <from:pos> <to:pos> [name:string] [preload:bool]
tickingarea add circle <center:pos> <radius:int> [name:string] [preload:bool]
tickingarea remove <name:string>
tickingarea remove_all
tickingarea list [all-dimensions]
tickingarea preload <name:string> [preload:bool]
time add <amount:int>
time query daytime|gametime|day
time set <time:day|night|noon|midnight|sunrise|sunset>
time set <amount:int>
title <player:target> clear|reset
title <player:target> title|subtitle|actionbar <titleText:text>
title <player:target> times <fadeIn:int> <stay:int> <fadeOut:int>
titleraw <player:target> clear|reset
titleraw <player:target> title|subtitle|actionbar <raw json titleText:json>
titleraw <player:target> times <fadeIn:int> <stay:int> <fadeOut:int>
toggledownfall
transfer <player:target> <serverAddress:string> [port:int]
weather clear|rain|thunder [duration:int]
weather query
whitelist add|remove <name:string>
whitelist list|on|off|reload
xp <amount:int> [player:target]
"""

# Name lists used by the Bedrock grammar's argument types.
BEDROCK_LISTS = {
    "gamemode": ["survival", "creative", "adventure", "spectator", "default"],
    "difficulty": ["peaceful", "easy", "normal", "hard"],
    "dimension": ["overworld", "nether", "the_end"],
    "gamerule": sorted("""commandblockoutput commandblocksenabled dodaylightcycle doentitydrops dofiretick
        doimmediaterespawn doinsomnia dolimitedcrafting domobloot domobspawning dotiledrops doweathercycle
        drowningdamage falldamage firedamage freezedamage functioncommandlimit keepinventory
        locatorbar maxcommandchainlength mobgriefing naturalregeneration playerssleepingpercentage
        projectilescanbreakblocks pvp randomtickspeed recipesunlock respawnblocksexplode
        sendcommandfeedback showbordereffect showcoordinates showdaysplayed showdeathmessages
        showrecipemessages showtags spawnradius tntexplodes tntexplosiondropdecay""".split()),
    "effect": sorted("""speed slowness haste mining_fatigue strength instant_health instant_damage
        jump_boost nausea regeneration resistance fire_resistance water_breathing invisibility blindness
        night_vision hunger weakness poison wither health_boost absorption saturation levitation
        fatal_poison conduit_power slow_falling bad_omen village_hero darkness trial_omen wind_charged
        weaving oozing infested raid_omen""".split()),
    "enchant": sorted("""protection fire_protection feather_falling blast_protection projectile_protection
        thorns respiration depth_strider aqua_affinity sharpness smite bane_of_arthropods knockback
        fire_aspect looting efficiency silk_touch unbreaking fortune power punch flame infinity
        luck_of_the_sea lure frost_walker mending binding vanishing impaling riptide loyalty channeling
        multishot piercing quick_charge soul_speed swift_sneak wind_burst density breach""".split()),
    "structure": sorted("""ancient_city bastion_remnant buried_treasure end_city fortress mansion
        mineshaft monument pillager_outpost ruined_portal ruins shipwreck stronghold trail_ruins
        trial_chambers village desert_pyramid jungle_temple swamp_hut igloo""".split()),
    "inputpermission": ["camera", "movement", "lateral_movement", "sneak", "jump", "mount", "dismount",
                        "move_forward", "move_backward", "move_left", "move_right"],
    "slot": ["slot.weapon.mainhand", "slot.weapon.offhand", "slot.armor.head", "slot.armor.chest",
             "slot.armor.legs", "slot.armor.feet", "slot.armor.body", "slot.hotbar", "slot.inventory",
             "slot.enderchest", "slot.saddle", "slot.armor", "slot.chest", "slot.equippable"],
}

# Grammar type -> (parser, properties) of the tree node it becomes.
TYPE_PARSER = {"target": ("mcsm:target", None), "int": ("brigadier:integer", None),
               "float": ("brigadier:float", None), "bool": ("brigadier:bool", None),
               "string": ("brigadier:string", {"type": "word"}), "text": ("mcsm:text", None),
               "json": ("mcsm:text", None), "pos": ("mcsm:pos", None), "pos2": ("mcsm:pos2", None)}


def _arg_node(type_):
    """A tree node for an argument of the given grammar type (see the grammar notes above)."""
    if type_ in TYPE_PARSER:
        p, props = TYPE_PARSER[type_]
        node = {"type": "argument", "parser": p}
        if props:
            node["properties"] = dict(props)
        return node
    if "|" in type_:
        return {"type": "argument", "parser": "mcsm:choice", "properties": {"values": type_.split("|")}}
    return {"type": "argument", "parser": "mcsm:choice", "properties": {"list": type_}}


def build_tree(grammar):
    """Turn a grammar text (one usage per line) into a command tree like Java's commands.json."""
    root = {"type": "root", "children": {}}

    def add(node, parts):
        """Add the rest of a usage line (parts) below node.

        Optional arguments ([...]) make the node before them executable, since the command can
        end there. An argument name used again with a different type (like "destination" as a
        player or as coordinates) is stored as "name#2", so both stay possible.
        """
        if not parts:
            node["executable"] = True
            return
        tok, rest = parts[0], parts[1:]
        if tok in ("@execute", "@root"):
            node["redirect"] = ["execute"] if tok == "@execute" else []
            if tok == "@root":
                node.pop("redirect")   # no children, not executable: a whole command follows
            return
        kids = node.setdefault("children", {})
        if tok[0] in "<[":
            if tok[0] == "[":
                node["executable"] = True
            name, _, type_ = tok[1:-1].partition(":")
            key, n = name, 1
            while key in kids and kids[key].get("_t") != type_:
                n += 1
                key = f"{name}#{n}"
            child = kids.setdefault(key, dict(_arg_node(type_), _t=type_))
            add(child, rest)
            return
        for word in tok.split("|"):
            add(kids.setdefault(word, {"type": "literal"}), rest)

    for line in grammar.strip().splitlines():
        if line.strip():
            add(root, line.split())

    def clean(n):
        """Remove the temporary type markers used while building."""
        n.pop("_t", None)
        for c in n.get("children", {}).values():
            clean(c)
    clean(root)
    return root


def _bedrock_names(server_dir):
    """Item, block and entity names from the Bedrock server's own resource files."""
    items, blocks, entities = set(), set(), set()
    lang = os.path.join(server_dir, "resource_packs", "vanilla", "texts", "en_US.lang")
    try:
        with open(lang, encoding="utf-8", errors="replace") as f:
            for line in f:
                m = re.match(r"(item|tile|entity)\.([a-z0-9_]+)\.name=", line)
                if m:
                    {"item": items, "tile": blocks, "entity": entities}[m.group(1)].add(m.group(2))
    except OSError:
        pass
    arch = os.path.join(server_dir, "behavior_packs", "vanilla", "__brarchive")
    for name, target in (("recipes", items), ("item_catalog", items), ("entities", entities)):
        try:
            with open(os.path.join(arch, name + ".brarchive"), "rb") as f:
                data = f.read().decode("utf-8", "replace")
            if name == "entities":
                found = re.findall(r'"identifier"\s*:\s*"minecraft:([a-z0-9_]+)"', data)
            else:   # not "identifier", which names the recipe rather than an item
                found = re.findall(r'"(?:item|output|input|reagent)"\s*:\s*"minecraft:([a-z0-9_]+)"', data)
            target.update(found)
        except OSError:
            pass
    items |= blocks
    return sorted(items), sorted(blocks), sorted(entities)


_bedrock_cache = {}


def bedrock_commands(server_dir):
    """The Commands for a Bedrock server (built once per server folder and kept)."""
    key = server_dir
    if key not in _bedrock_cache:
        items, blocks, entities = _bedrock_names(server_dir)
        lists = dict(BEDROCK_LISTS, item=items, block=blocks, entity=entities)
        _bedrock_cache[key] = Commands(build_tree(BEDROCK_GRAMMAR), lists, exact=False)
    return _bedrock_cache[key]


def fallback_java(grammar):
    """Commands for a Java server whose own list isn't available (yet), from the app's command list.
    """
    return Commands(build_tree(grammar), dict(BEDROCK_LISTS, dimension=FIXED["minecraft:dimension"],
                                              gamemode=FIXED["minecraft:gamemode"]), exact=False)


# --------------------------------------------------------------------------
# Getting the commands for a server
# --------------------------------------------------------------------------

class Provider:
    """Hands out Commands for servers, exporting Java command trees in the background."""

    def __init__(self, java_fallback_grammar):
        """java_fallback_grammar: the grammar text used for Java servers until their own list is
        ready.
        """
        self._fallback = fallback_java(java_fallback_grammar)
        self._java = {}       # cache file -> Commands
        self._running = set()

    def get(self, ctrl, on_ready=None):
        """The Commands for a server. Never waits: for a Java server whose list hasn't been exported
        yet, the export is started in a background thread, the fallback is returned for now, and
        on_ready() is called when the exact list is ready.
        """
        cfg = ctrl.cfg
        if cfg["type"] == "bedrock":
            return bedrock_commands(cfg["dir"])
        jar = os.path.join(cfg["dir"], "server.jar")
        if not os.path.isfile(jar):
            return self._fallback
        key = java_cache_path(cfg.get("version"), jar)
        if key in self._java:
            return self._java[key]
        cmds = load_java_cache(cfg.get("version"), jar)
        if cmds:
            self._java[key] = cmds
            return cmds
        if key not in self._running:
            java = ctrl.java()[0]
            if java:
                self._running.add(key)

                def work():
                    """Background thread: run the server's data generator."""
                    ok = generate_java(jar, cfg.get("version"), java)

                    def done():
                        """Back on the main loop: remember the outcome and tell the caller."""
                        self._running.discard(key)
                        if not ok:
                            self._java[key] = self._fallback   # don't keep retrying this session
                        elif on_ready:
                            on_ready()
                        return False
                    GLib.idle_add(done)
                threading.Thread(target=work, daemon=True).start()
        return self._fallback
