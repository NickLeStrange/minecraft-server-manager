# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The Kits tab: kits of items that players get by typing !kit and a kit's name (Java only).

The kits themselves, and handing them out, are in kits.py and the service; this is the designer.
"""

import copy
import re

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

import client  # noqa: E402
import kits as K  # noqa: E402
import schedule as S  # noqa: E402
from core import State  # noqa: E402

LIMITS = [("none", "No limit"), ("once", "Once per player"), ("every", "Once every…")]
ALLOW = [("everyone", "Everyone"), ("players", "Only the players listed")]
UNITS = [("minutes", "Minutes"), ("hours", "Hours"), ("days", "Days")]
HOW = {"reloaded": "Saved. The server reloaded its data packs, so the kits work now.",
       "later": "Saved. The kits work once the server has started.",
       "start": "Saved. The kits work from the server's next start.",
       "none": "Saved."}


def _old_version(version):
    """True for Java versions before 1.13, which kits don't support."""
    m = re.match(r"1\.(\d+)(?:\D|$)", version or "")
    return bool(m) and int(m.group(1)) < 13


def _flat(icon, tip, cb):
    """A small flat icon button for the end of a row."""
    b = Gtk.Button(icon_name=icon, tooltip_text=tip, valign=Gtk.Align.CENTER)
    b.add_css_class("flat")
    b.connect("clicked", lambda *_: cb())
    return b


def _dialog_frame(dialog, title, ok_label, on_ok):
    """A dialog's header bar (Cancel and the main button) around a preferences page. Returns
    the page."""
    tv = Adw.ToolbarView()
    hb = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
    cancel = Gtk.Button(label="Cancel")
    cancel.connect("clicked", lambda *_: dialog.close())
    hb.pack_start(cancel)
    ok = Gtk.Button(label=ok_label)
    ok.add_css_class("suggested-action")
    ok.connect("clicked", lambda *_: on_ok())
    hb.pack_end(ok)
    tv.add_top_bar(hb)
    page = Adw.PreferencesPage()
    tv.set_content(page)
    dialog.set_child(tv)
    return page


class Picker:
    """Choosing one id from a long list (items, enchantments, potions): a drop-down you can
    search when the server's own list is known, otherwise a text field for the id."""

    def __init__(self, title, names, value, subtitle=None):
        """names: the ids to choose from (None: type the id). value: the id chosen now."""
        self.names = list(names or [])
        if self.names:
            if value and K.short(value) not in self.names:
                self.names.insert(0, K.short(value))
            model = Gtk.StringList.new([f"{K.label(n)}  ({n})" for n in self.names])
            self.row = Adw.ComboRow(title=title, model=model, enable_search=True,
                                    expression=Gtk.PropertyExpression.new(Gtk.StringObject, None, "string"))
            try:   # find "sword" inside "Diamond Sword" too (libadwaita 1.6 and later)
                self.row.set_search_match_mode(Gtk.StringFilterMatchMode.SUBSTRING)
            except AttributeError:
                pass
            if value and K.short(value) in self.names:
                self.row.set_selected(self.names.index(K.short(value)))
        else:
            self.row = Adw.EntryRow(title=title + " (id, such as diamond_sword)", text=K.short(value or ""))
        if subtitle and isinstance(self.row, Adw.ComboRow):
            self.row.set_subtitle(subtitle)

    def get(self):
        """The id chosen ("" if none)."""
        if self.names:
            i = self.row.get_selected()
            return self.names[i] if 0 <= i < len(self.names) else ""
        return self.row.get_text().strip().lower()

    def connect_changed(self, fn):
        """Call fn() when another id is chosen."""
        self.row.connect("notify::selected" if self.names else "changed", lambda *_: fn())


class ItemDialog(Adw.Dialog):
    """Adding or changing one item of a kit: what it is, how many, a name, enchantments, a
    potion type, unbreakable."""

    def __init__(self, editor, item, is_new):
        """editor: the KitDialog. item: the item to change (a new one when is_new)."""
        super().__init__(title="Add an Item" if is_new else "Item", content_width=520, content_height=640)
        self.editor, self.item, self.is_new = editor, item, is_new
        self.enchants = [list(e) for e in item.get("enchants", [])]
        lists = editor.view.lists() or {}
        page = _dialog_frame(self, self.title_text(), "Add" if is_new else "Done", self._save)
        g = Adw.PreferencesGroup()
        self.item_pick = Picker("Item", lists.get("item"), item.get("item", "bread"),
                                "Every block, tool, food and other item this server's version has. Type to search.")
        g.add(self.item_pick.row)
        self.count = Adw.SpinRow.new_with_range(1, K.MAX_COUNT, 1)
        self.count.set_title("How many")
        self.count.set_subtitle("More than a stack is given as several stacks.")
        self.count.set_value(item.get("count", 1))
        g.add(self.count)
        self.name = Adw.EntryRow(title="Name shown on the item (optional)", text=item.get("name", ""))
        g.add(self.name)
        self.unbreakable = Adw.SwitchRow(title="Unbreakable", subtitle="Tools and armour that never wear out",
                                         active=item.get("unbreakable", False))
        g.add(self.unbreakable)
        page.add(g)

        self.potion_group = Adw.PreferencesGroup(title="Potion")
        self.potion_pick = Picker("Potion type", lists.get("potion"), item.get("potion") or "swiftness")
        self.potion_group.add(self.potion_pick.row)
        page.add(self.potion_group)

        self.ench_group = Adw.PreferencesGroup(title="Enchantments")
        page.add(self.ench_group)
        self.ench_pick = Picker("Enchantment", lists.get("enchantment"), "sharpness")
        self.level = Adw.SpinRow.new_with_range(1, K.MAX_LEVEL, 1)
        self.level.set_title("Level")
        self.ench_pick.connect_changed(self._level_hint)
        self._level_hint()
        add = Gtk.Button(label="Add Enchantment", halign=Gtk.Align.CENTER, margin_top=12)
        add.add_css_class("pill")
        add.connect("clicked", lambda *_: self._add_enchant())
        add_g = Adw.PreferencesGroup(title="Add an enchantment")
        add_g.add(self.ench_pick.row)
        add_g.add(self.level)
        add_g.add(add)
        page.add(add_g)
        self._ench_rows = []
        self.item_pick.connect_changed(self._item_changed)
        self._item_changed()
        self._draw_enchants()

    def title_text(self):
        """The dialog's title."""
        return "Add an Item" if self.is_new else "Item"

    def _item_changed(self):
        """Show the potion choice only for potions and tipped arrows, and explain books."""
        item = K.short(self.item_pick.get())
        self.potion_group.set_visible(item in K.POTION_ITEMS)
        self.ench_group.set_description(
            "On an enchanted book, these are stored in the book for use on an anvil." if item == K.BOOK else
            "Any enchantment can go on any item; the usual highest level is filled in for you.")

    def _level_hint(self):
        """Fill in the enchantment's usual highest level."""
        top = K.MAX_LEVELS.get(K.short(self.ench_pick.get()), 1)
        self.level.set_value(top)
        self.level.set_subtitle(f"Usually up to {top}. Levels up to {K.MAX_LEVEL} can be given.")

    def _add_enchant(self):
        """Add (or change the level of) the enchantment chosen below."""
        name = K.short(self.ench_pick.get())
        if not name:
            return
        self.enchants = [e for e in self.enchants if e[0] != name] + [[name, int(self.level.get_value())]]
        self._draw_enchants()

    def _draw_enchants(self):
        """The list of enchantments on the item."""
        for r in self._ench_rows:
            self.ench_group.remove(r)
        self._ench_rows = []
        rows = self.enchants or [None]
        for e in rows:
            if e is None:
                r = Adw.ActionRow(title="No enchantments", subtitle="Choose one below and click Add Enchantment.")
                r.add_css_class("dim-label")
            else:
                r = Adw.ActionRow(title=f"{K.label(e[0])} {K.ROMAN[e[1]] if e[1] < len(K.ROMAN) else e[1]}")
                r.add_suffix(_flat("user-trash-symbolic", "Remove",
                                   lambda e=e: (self.enchants.remove(e), self._draw_enchants())))
            self.ench_group.add(r)
            self._ench_rows.append(r)

    def _save(self):
        """Check the item and hand it to the kit editor."""
        item = K.short(self.item_pick.get())
        new = {"item": item, "count": int(self.count.get_value()), "name": self.name.get_text().strip(),
               "enchants": self.enchants, "unbreakable": self.unbreakable.get_active(),
               "potion": K.short(self.potion_pick.get()) if item in K.POTION_ITEMS else ""}
        try:
            new = K.clean_item(new, self.editor.view.lists())
        except K.KitError as e:
            return self.editor.view.win.toast(str(e))
        self.item.clear()
        self.item.update(new)
        self.editor.item_saved(self.item, self.is_new)
        self.close()


class KitDialog(Adw.Dialog):
    """Making or changing a kit: its name, who may claim it and how often, and its items."""

    def __init__(self, view, kit, is_new):
        """view: the KitsView. kit: a copy of the kit to change (a new one when is_new)."""
        super().__init__(title="New Kit" if is_new else f"Kit “{kit['name']}”", content_width=560,
                         content_height=720)
        self.view, self.kit, self.is_new = view, kit, is_new
        page = _dialog_frame(self, "", "Add" if is_new else "Save", self._save)
        g = Adw.PreferencesGroup(description="Players type !kit and the name in the chat to get the items.")
        self.name = Adw.EntryRow(title="Name (what players type)", text=kit.get("name", ""))
        g.add(self.name)
        self.desc = Adw.EntryRow(title="Description (optional, for you)", text=kit.get("desc", ""))
        g.add(self.desc)
        self.enabled = Adw.SwitchRow(title="Can be claimed", subtitle="Off: players can't get it for now",
                                     active=kit.get("enabled", True))
        g.add(self.enabled)
        page.add(g)

        g = Adw.PreferencesGroup(title="Who and how often")
        self.allow = Adw.ComboRow(title="Who may claim it", model=Gtk.StringList.new([a[1] for a in ALLOW]))
        self.allow.set_selected([a[0] for a in ALLOW].index(kit.get("allow", "everyone")))
        self.allow.connect("notify::selected", lambda *_: self._show_parts())
        g.add(self.allow)
        self.limit = Adw.ComboRow(title="How often", model=Gtk.StringList.new([x[1] for x in LIMITS]))
        self.limit.set_selected([x[0] for x in LIMITS].index(kit.get("limit", "none")))
        self.limit.connect("notify::selected", lambda *_: self._show_parts())
        g.add(self.limit)
        self.every = Adw.SpinRow.new_with_range(1, 100000, 1)
        self.every.set_title("Wait between claims")
        self.every.set_value(kit.get("every", 24))
        g.add(self.every)
        self.unit = Adw.ComboRow(title="In", model=Gtk.StringList.new([u[1] for u in UNITS]))
        self.unit.set_selected([u[0] for u in UNITS].index(kit.get("unit", "hours")))
        g.add(self.unit)
        page.add(g)

        known = sorted(S.plan(view.ctrl.cfg).get("seen") or [], key=str.lower)
        self.players = list(kit.get("players", []))
        self.add_player = Adw.EntryRow(title="Add a player (press Enter)", show_apply_button=True)
        self.add_player.connect("apply", lambda *_: self._add_player())
        self.add_player.connect("entry-activated", lambda *_: self._add_player())
        self.players_group = Adw.PreferencesGroup(
            title="Players who may claim it",
            description=("Players who've joined: " + ", ".join(known[:40]) + ("…" if len(known) > 40 else ""))
            if known else None)
        self.players_group.add(self.add_player)
        self._player_rows = []
        page.add(self.players_group)

        add = Gtk.Button(valign=Gtk.Align.CENTER, child=Adw.ButtonContent(icon_name="list-add-symbolic", label="Add"))
        add.add_css_class("flat")
        add.connect("clicked", lambda *_: ItemDialog(self, {"item": "bread", "count": 1}, True).present(self))
        self.items_group = Adw.PreferencesGroup(title="Items", header_suffix=add)
        self._item_rows = []
        page.add(self.items_group)

        if not is_new:
            g = Adw.PreferencesGroup()
            n = len((view.ctrl.cfg.get("kit_claims") or {}).get(kit["id"]) or {})
            if n:
                reset = Gtk.Button(label=f"Let Everyone Claim It Again ({n} claimed)", halign=Gtk.Align.CENTER)
                reset.connect("clicked", lambda *_: view.reset(kit))
                g.add(reset)
            rm = Gtk.Button(label="Remove This Kit", halign=Gtk.Align.CENTER, margin_top=6)
            rm.add_css_class("destructive-action")
            rm.connect("clicked", lambda *_: view.remove(kit, self))
            g.add(rm)
            page.add(g)
        self._draw_players()
        self._draw_items()
        self._show_parts()

    def _show_parts(self):
        """Show the parts that the choices above need."""
        every = LIMITS[self.limit.get_selected()][0] == "every"
        self.every.set_visible(every)
        self.unit.set_visible(every)
        self.players_group.set_visible(ALLOW[self.allow.get_selected()][0] == "players")

    def _add_player(self):
        """Add the name typed to the list of players."""
        name = self.add_player.get_text().strip()
        if not name:
            return
        if not K.PLAYER_RE.fullmatch(name):
            return self.view.win.toast(f"“{name}” isn't a Java player name (letters, digits and _, up to 16).")
        if name.lower() not in {p.lower() for p in self.players}:
            self.players.append(name)
        self.add_player.set_text("")
        self._draw_players()

    def _draw_players(self):
        """The players listed."""
        for r in self._player_rows:
            self.players_group.remove(r)
        self._player_rows = []
        for p in self.players:
            r = Adw.ActionRow(title=p)
            r.add_suffix(_flat("user-trash-symbolic", "Remove", lambda p=p: (self.players.remove(p), self._draw_players())))
            self.players_group.add(r)
            self._player_rows.append(r)

    def _draw_items(self):
        """The kit's items."""
        for r in self._item_rows:
            self.items_group.remove(r)
        self._item_rows = []
        items = self.kit.setdefault("items", [])
        if not items:
            r = Adw.ActionRow(title="No items yet", subtitle="Click Add to put something in the kit.")
            r.add_css_class("dim-label")
            self.items_group.add(r)
            self._item_rows.append(r)
        for i, it in enumerate(items):
            r = Adw.ActionRow(title=K.describe_item(it), title_lines=2, use_markup=False)
            r.add_suffix(_flat("go-up-symbolic", "Move up", lambda i=i: self._move(i, -1)))
            r.add_suffix(_flat("document-edit-symbolic", "Change",
                               lambda it=it: ItemDialog(self, it, False).present(self)))
            r.add_suffix(_flat("user-trash-symbolic", "Remove", lambda it=it: (items.remove(it), self._draw_items())))
            self.items_group.add(r)
            self._item_rows.append(r)

    def _move(self, i, d):
        """Move an item up the list (the order they're given in)."""
        items = self.kit["items"]
        j = i + d
        if 0 <= j < len(items):
            items[i], items[j] = items[j], items[i]
            self._draw_items()

    def item_saved(self, item, is_new):
        """An item was added or changed in its dialog."""
        if is_new:
            self.kit.setdefault("items", []).append(item)
        self._draw_items()

    def _save(self):
        """Check the kit and save all of the server's kits."""
        self.kit.update(name=self.name.get_text().strip().lower(), desc=self.desc.get_text().strip(),
                        enabled=self.enabled.get_active(), allow=ALLOW[self.allow.get_selected()][0],
                        players=self.players, limit=LIMITS[self.limit.get_selected()][0],
                        every=int(self.every.get_value()), unit=UNITS[self.unit.get_selected()][0])
        if self.kit["allow"] == "players" and not self.players:
            return self.view.win.toast("Add the players who may claim it, or choose Everyone.")
        if self.view.save_kit(self.kit, self.is_new):
            self.close()


class KitsView(Gtk.Box):
    """The Kits tab for the selected server."""

    def __init__(self, win):
        """win: the main window."""
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.win = win
        self.ctrl = None
        self.page = None
        self._seen = None

    def lists(self):
        """The server's own item, enchantment and potion names, or None until they're known."""
        if not self.ctrl or not self.ctrl.is_java:
            return None
        cmds = self.win.cmd_provider.get(self.ctrl, on_ready=lambda: GLib.idle_add(self._lists_ready))
        return cmds.lists if cmds is not None and cmds.exact else None

    def _lists_ready(self):
        """The server's lists arrived: show them (unless a dialog is open)."""
        if self.win.get_visible_dialog() is None:
            self.rebuild()
        return False

    def lists_changed(self):
        """The server's own lists are ready (or its version changed): ask for them again."""
        self.lists()
        return self._lists_ready()

    def players_changed(self):
        """Players came or went, or the server started or stopped: the Give buttons change."""
        if self.ctrl is not None:
            self._lists_ready()

    def load(self, ctrl):
        """Show the kits of this server (None when there are no servers)."""
        self.ctrl = ctrl
        self.rebuild()

    def fingerprint(self):
        """The kits as shown, to redraw only when they change (not on every claim)."""
        import json
        cfg = self.ctrl.cfg if self.ctrl else {}
        return json.dumps([cfg.get("kits"), {k: len(v) for k, v in (cfg.get("kit_claims") or {}).items()}],
                          sort_keys=True)

    def cfg_changed(self):
        """Someone changed this server's settings: redraw if the kits changed."""
        fp = self.fingerprint() + str(self.ctrl.cfg.get("version") if self.ctrl else "")
        if fp != self._seen and self.win.get_visible_dialog() is None:
            self.rebuild()

    def rebuild(self):
        """Build the page again from the settings."""
        if self.page is not None:
            self.remove(self.page)
        self.page = Adw.PreferencesPage(vexpand=True)
        self.append(self.page)
        c = self.ctrl
        if not c:
            return
        self._seen = self.fingerprint() + str(c.cfg.get("version"))
        if not c.is_java or _old_version(c.cfg.get("version")):
            self.remove(self.page)
            self.page = Adw.StatusPage(
                icon_name="view-grid-symbolic", title="Kits need Java Edition 1.13 or newer",
                description=("The Bedrock server doesn't show the chat in its console, so the app can't "
                             "see players asking for a kit." if not c.is_java else
                             "Minecraft versions before 1.13 write items in a way kits don't support."),
                vexpand=True)
            self.append(self.page)
            return
        add = Gtk.Button(valign=Gtk.Align.CENTER, child=Adw.ButtonContent(icon_name="list-add-symbolic", label="Add"))
        add.add_css_class("flat")
        add.connect("clicked", lambda *_: KitDialog(self, {"id": K.new_id(), "items": []}, True).present(self.win))
        g = Adw.PreferencesGroup(title="Kits", header_suffix=add, description=(
            "Players type !kit and a kit's name in the chat to get its items, and !kit on its own to "
            "see their kits. Only they see the answer; the details are written to the console."))
        if (c.props.get("online-mode") or "true").strip().lower() == "false":
            warn = Adw.ActionRow(title="Anyone can use any name on this server",
                                 subtitle="Online mode is off in Settings, so players aren't checked with "
                                          "Minecraft accounts: lists of players can't be trusted.",
                                 icon_name="dialog-warning-symbolic")
            g.add(warn)
        kits = c.cfg.get("kits") or []
        if not kits:
            r = Adw.ActionRow(title="No kits yet", subtitle="Click Add to make a kit: a starter set, "
                                                            "a daily reward, gear for your helpers…")
            r.add_css_class("dim-label")
            g.add(r)
        claims = c.cfg.get("kit_claims") or {}
        for k in kits:
            who = "everyone" if k.get("allow") != "players" else \
                ", ".join(k.get("players", [])[:3]) + ("…" if len(k.get("players", [])) > 3 else "")
            n = len(claims.get(k["id"]) or {})
            bits = [f"{len(k.get('items', []))} item{'' if len(k.get('items', [])) == 1 else 's'}",
                    f"for {who}", K.describe_limit(k)]
            if n:
                bits.append(f"claimed by {n}")
            title = f"!kit {k['name']}" + (f" — {k['desc']}" if k.get("desc") else "")
            row = Adw.ActionRow(title=title, subtitle=" · ".join(bits), subtitle_lines=2, use_markup=False)
            row.add_suffix(self._give_button(k))
            row.add_suffix(_flat("document-edit-symbolic", "Change",
                                 lambda k=k: KitDialog(self, copy.deepcopy(k), False).present(self.win)))
            sw = Gtk.Switch(active=k.get("enabled", True), valign=Gtk.Align.CENTER, tooltip_text="Can be claimed")
            sw.connect("notify::active", lambda s, _p, k=k: self._toggle(k, s.get_active()))
            row.add_suffix(sw)
            g.add(row)
        self.page.add(g)
        if self.lists() is None:
            g2 = Adw.PreferencesGroup()
            note = Gtk.Label(wrap=True, xalign=0, label=(
                "The list of this version's items is being made (the first time takes a minute). "
                "Until then, type items' ids, such as diamond_sword."))
            note.add_css_class("dim-label")
            note.add_css_class("caption")
            g2.add(note)
            self.page.add(g2)

    def _give_button(self, kit):
        """A button that gives the kit to an online player now."""
        players = list(self.ctrl.players) if self.ctrl.state == State.RUNNING else []
        mb = Gtk.MenuButton(icon_name="mail-send-symbolic", valign=Gtk.Align.CENTER,
                            tooltip_text="Give it to a player now" if players else "Give it to a player (nobody is online)")
        mb.add_css_class("flat")
        mb.set_sensitive(bool(players) and kit.get("enabled", True) and bool(kit.get("items")))
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.append(Gtk.Label(label="Give it now to:", xalign=0, margin_bottom=4))
        pop = Gtk.Popover(child=box)
        for p in players:
            b = Gtk.Button(label=p)
            b.add_css_class("flat")
            b.connect("clicked", lambda _b, p=p: (pop.popdown(), self.give(kit, p)))
            box.append(b)
        mb.set_popover(pop)
        return mb

    # ---- changes -----------------------------------------------------------
    def _send(self, kits_list):
        """Send the whole list to the service. Returns True if it was saved."""
        try:
            how = self.ctrl.call_sync("kits.set", {"kits": kits_list})
        except client.ServiceError as e:
            self.win.toast(f"Not saved: {e}")
            return False
        self.win.toast(HOW.get(how, "Saved."))
        return True

    def save_kit(self, kit, is_new):
        """Save a kit made or changed in its dialog."""
        kits = copy.deepcopy(self.ctrl.cfg.get("kits") or [])
        if is_new:
            kits.append(kit)
        else:
            kits = [kit if k["id"] == kit["id"] else k for k in kits]
        return self._send(kits)

    def _toggle(self, kit, on):
        """Turn a kit on or off."""
        if kit.get("enabled", True) == on:
            return
        kits = copy.deepcopy(self.ctrl.cfg.get("kits") or [])
        for k in kits:
            if k["id"] == kit["id"]:
                k["enabled"] = on
        if not self._send(kits):
            GLib.idle_add(lambda: (self.rebuild(), False)[1])

    def remove(self, kit, dialog):
        """Remove a kit (after asking)."""
        def go():
            """Asked: remove it."""
            if self._send([k for k in self.ctrl.cfg.get("kits") or [] if k["id"] != kit["id"]]):
                dialog.close()
        d = Adw.AlertDialog(heading=f"Remove kit “{kit['name']}”?",
                            body="Players won't be able to claim it any more.")
        d.add_response("cancel", "Cancel")
        d.add_response("ok", "Remove")
        d.set_response_appearance("ok", Adw.ResponseAppearance.DESTRUCTIVE)
        d.connect("response", lambda _d, r: go() if r == "ok" else None)
        d.present(dialog)

    def reset(self, kit):
        """Let everyone claim a kit again."""
        try:
            self.ctrl.call_sync("kits.reset", {"id": kit["id"]})
            self.win.toast(f"Everyone can claim {kit['name']} again.")
        except client.ServiceError as e:
            self.win.toast(str(e))

    def give(self, kit, player):
        """Give a kit to an online player now."""
        def done(ok, res):
            """The service answered."""
            self.win.toast(f"Gave {kit['name']} to {player}." if ok and res else
                           f"Not given: {res}" if not ok else "Not given: the server isn't running.")
        self.ctrl.call("kits.give", {"id": kit["id"], "player": player}, on_done=done)
