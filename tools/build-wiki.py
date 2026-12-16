#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""Builds the GitHub wiki from the user guide (docs/index.html), so the two never disagree.

    python3 tools/build-wiki.py OUTDIR

Writes one Markdown page per section of the guide (the Welcome section becomes Home), a sidebar
with every page in reading order, a footer, and the guide's pictures in OUTDIR/images. Each page
ends with links to the previous and next page, so the wiki can be read from start to finish.
The guide's interactive parts (the settings list, the file-type and version helpers) become
tables. OUTDIR is usually a clone of the wiki's git repository; see README.md, "The wiki".

Only the standard library is used.
"""

import html
import json
import os
import re
import shutil
import sys
from html.parser import HTMLParser

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GUIDE = os.path.join(ROOT, "docs", "index.html")
IMAGES = os.path.join(ROOT, "docs", "img")
REPO = "https://github.com/NickLeStrange/overworldly"

# The guide's sections, in reading order: section id -> wiki page name (the file name, which
# GitHub shows as the title, with dashes as spaces).
PAGES = {
    "welcome": "Home",
    "requirements": "What-You-Need",
    "install": "Installing-the-App",
    "first-server": "Your-First-Server",
    "running": "Running-Your-Server",
    "friends": "Letting-Friends-Join",
    "schedule": "Messages-Restarts-and-Backups",
    "playtime": "Play-Time",
    "kits": "Kits",
    "settings": "Settings",
    "all-settings": "Every-Setting-Explained",
    "packs-explained": "What-Packs-Are",
    "get-packs": "Getting-Packs",
    "add-packs": "Adding-Packs",
    "pack-checklist": "Making-Packs-Work",
    "versions": "Older-Versions",
    "backups": "Backups-and-Updates",
    "restore": "Restoring-a-Backup",
    "web-portal": "The-Web-Portal",
    "caddy": "Caddy-the-Portals-Web-Server",
    "faq": "Troubleshooting",
    "glossary": "Words-Explained",
}
# The sidebar's groups: (heading, first section id of the group).
GROUPS = [("🚀 Getting started", "welcome"), ("▶️ Running servers", "running"),
          ("⚙️ Settings", "settings"), ("🧩 Packs", "packs-explained"),
          ("💾 Versions and backups", "versions"), ("🌐 Web portal", "web-portal"),
          ("🛠️ Help", "faq")]
CHIP = {"java": "🟧", "bedrock": "🟦"}
CALLOUT = {"note": "ℹ️", "tip": "💡", "warn": "⚠️"}
# Words written for the guide's web page that don't fit the wiki: (old, new), applied to the
# Markdown. Each must still match: build() fails if the guide's wording changed.
REWORDS = [
    (" Use the **Show help for** buttons on the left to hide the help for the edition you don't use.",
     " Help that's only for one edition is marked 🟧 **Java** or 🟦 **Bedrock**."),
    ("Tick these off as you check them. Your ticks are saved in this page.\n\n", ""),
    (" Click any picture to make it bigger.", ""),
    (" Pick a version range to see what works:", " Here's what works with each version:"),
    ("**Help** opens this guide.", "**Help** opens the user guide, which has the same help as this wiki."),
]
VOID = {"input", "img", "br", "meta", "link", "hr", "source"}
INLINE = {"b", "strong", "i", "em", "u", "s", "code", "kbd", "a", "span", "br", "img", "input",
          "button", "select", "label", "mark"}


# ---- reading the guide -----------------------------------------------------------------
class Node:
    def __init__(self, tag, attrs, parent=None):
        self.tag, self.attrs, self.parent, self.children = tag, dict(attrs), parent, []

    @property
    def classes(self):
        return (self.attrs.get("class") or "").split()

    def find_all(self, pred):
        for c in self.children:
            if isinstance(c, Node):
                if pred(c):
                    yield c
                yield from c.find_all(pred)

    def find(self, pred):
        return next(self.find_all(pred), None)

    def text(self):
        return "".join(c if isinstance(c, str) else c.text() for c in self.children)


class TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = self.cur = Node("root", {})

    def handle_starttag(self, tag, attrs):
        node = Node(tag, attrs, self.cur)
        self.cur.children.append(node)
        if tag not in VOID:
            self.cur = node

    def handle_startendtag(self, tag, attrs):
        self.cur.children.append(Node(tag, attrs, self.cur))

    def handle_endtag(self, tag):
        n = self.cur
        while n is not self.root and n.tag != tag:
            n = n.parent
        if n is not self.root:
            self.cur = n.parent

    def handle_data(self, data):
        self.cur.children.append(data)


def parse(text):
    b = TreeBuilder()
    b.feed(text)
    b.close()
    return b.root


# ---- the guide's script: the settings list and the helpers --------------------------------
def js_block(script, name):
    """The text of `const NAME = {...};` in the guide's script."""
    m = re.search(r"const " + name + r" = (\{.*?\n  \});", script, re.S)
    if not m:
        raise SystemExit(f"build-wiki: the guide's script has no {name}")
    return m.group(1)


def script_data(script):
    groups = dict(re.findall(r'(\w+): "([^"]*)"', js_block(script, "GROUPS")))
    settings = {}
    block = js_block(script, "SETTINGS")
    for ed in ("java", "bedrock"):
        part = re.search(ed + r": \[\n(.*?)\n    \],", block, re.S).group(1)
        settings[ed] = [json.loads(line.strip().rstrip(",")) for line in part.splitlines() if line.strip()]
    files = dict(re.findall(r"(\w+): `(.*?)`,", js_block(script, "FILES"), re.S))
    vers = js_block(script, "VERS")
    vers = re.sub(r'yes\("([^"]*)"\)', r'"✔ \1"', vers)
    vers = re.sub(r'no\("([^"]*)"\)', r'"✘ \1"', vers)
    vers = vers.replace('" + "<br>" + "', "<br>")
    vers = re.sub(r",\s*([\]}])", r"\1", vers)
    vers = json.loads(vers)
    return groups, settings, files, vers


# ---- Markdown ------------------------------------------------------------------------------
def gh_anchor(heading):
    """The anchor GitHub gives a Markdown heading."""
    text = re.sub(r"<[^>]+>", "", heading).lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def esc(text):
    """Plain text made safe for Markdown (no HTML, no accidental emphasis)."""
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return re.sub(r"([*_`\\])", r"\\\1", text)


def wrap(mark, inner, close=None):
    """**inner**, with the spaces around inner moved outside the marks."""
    if not inner.strip():
        return inner
    lead = inner[:len(inner) - len(inner.lstrip())]
    trail = inner[len(inner.rstrip()):]
    return f"{lead}{mark}{inner.strip()}{close or mark}{trail}"


class Page:
    def __init__(self, sid):
        self.sid, self.name = sid, PAGES[sid]
        self.anchor = ""   # the last heading written, for links to ids inside the page


class Converter:
    def __init__(self, data):
        self.groups, self.settings, self.files, self.vers = data
        self.ids = {}          # element id -> (page name, heading anchor)
        self.page = None
        self.images = set()

    # -- inline content --
    def inline(self, nodes, table=False):
        out = []
        nodes = list(nodes)
        for i, n in enumerate(nodes):
            if isinstance(n, str):
                out.append(esc(re.sub(r"\s+", " ", n)))
                continue
            self.note_id(n)
            t, c = n.tag, n.classes
            if t in ("b", "strong"):
                out.append(wrap("**", self.inline(n.children, table)))
            elif t in ("i", "em"):
                out.append(wrap("*", self.inline(n.children, table)))
            elif t == "u":
                out.append(wrap("<ins>", self.inline(n.children, table), "</ins>"))
            elif t == "s":
                out.append(wrap("~~", self.inline(n.children, table)))
            elif t == "code":
                code = re.sub(r"\s+", " ", n.text())
                out.append(f"`{code}`" if "`" not in code else f"`` {code} ``")
            elif t == "kbd":
                out.append(f"<kbd>{html.escape(n.text())}</kbd>")
            elif t == "a":
                out.append(f"[{self.inline(n.children, table).strip()}]({self.href(n.attrs.get('href', ''))})")
            elif t == "br":
                out.append("<br>")
            elif t == "img":
                out.append(self.image(n))
            elif t == "span" and "chip" in c:
                out.append(self.chip(n, nodes[i + 1:]))
            elif t == "span" and "emo" in c:
                pass
            elif t == "span" and "ed" in c and out and "".join(out).strip():
                # a sentence for one edition, after some text: on a line of its own
                out.append("<br>" + self.inline(n.children, table).lstrip())
            elif t in ("input", "button", "select"):
                pass
            elif t in INLINE:
                out.append(self.inline(n.children, table))
            else:   # a block inside inline content (only in table cells and the like)
                out.append(" " + self.inline(n.children, table) + " ")
        text = "".join(out)
        text = re.sub(r"[ \t]+", " ", text)
        if table:
            text = text.replace("|", "\\|")
        return text

    def chip(self, n, following):
        ed = "java" if "java" in n.classes else "bedrock"
        word = n.text().strip()
        rest = "".join(x if isinstance(x, str) else x.text() for x in following).strip()
        if not rest:
            return f"{CHIP[ed]} **{word}**"
        if rest.startswith(word):         # "Java Edition settings": the word is already there
            return f"{CHIP[ed]}"
        return f"{CHIP[ed]} **{word}:**"

    def href(self, href):
        if href.startswith("#"):
            return f"@@LINK:{href[1:]}@@"
        if href == "../LICENSE":
            return f"{REPO}/blob/main/LICENSE"
        return href

    def image(self, n):
        src = n.attrs.get("src", "")
        name = os.path.basename(src)
        self.images.add(name)
        return f"![{esc(n.attrs.get('alt', ''))}](images/{name})"

    def note_id(self, n):
        i = n.attrs.get("id")
        if i and self.page and i not in self.ids:
            self.ids[i] = (self.page.name, self.page.anchor)

    # -- blocks --
    def blocks(self, nodes, depth=0):
        """Markdown blocks for a list of nodes (inline runs become paragraphs)."""
        out, run = [], []

        def flush():
            text = self.inline(run).strip()
            if text:
                out.append(text)
            run.clear()

        for n in nodes:
            if isinstance(n, str) or n.tag in INLINE and not ("ed" in n.classes and n.tag == "div"):
                run.append(n)
                continue
            flush()
            out.extend(self.block(n, depth))
        flush()
        return out

    def heading(self, level, text):
        text = text.replace("**", "")     # headings are bold already
        self.page.anchor = gh_anchor(text)
        return "#" * level + " " + text

    def block(self, n, depth):
        self.note_id(n)
        t, c = n.tag, n.classes
        if t in ("script", "style", "nav", "noscript") or set(c) & {"xp", "xp-label", "set-bar", "set-empty"} \
                or n.attrs.get("id") == "no-results":
            return []
        if t == "h2":
            return []                     # the page title comes from its file name
        if t == "h3":
            return [self.heading(2, self.inline(n.children).strip())]
        if t == "p":
            text = self.inline(n.children).strip()
            if "font-size" in n.attrs.get("style", ""):
                text = f"*{text}*"
            return [text] if text else []
        if t in ("ul", "ol"):
            return [self.list(n, depth)]
        if t == "table":
            return [self.table(n)]
        if t == "figure":
            img = n.find(lambda x: x.tag == "img")
            cap = n.find(lambda x: x.tag == "figcaption")
            return [self.image(img) + ("\n" + wrap("*", self.inline(cap.children).strip()) if cap else "")]
        if t == "details":
            summary = n.find(lambda x: x.tag == "summary")
            rest = [x for x in n.children if x is not summary]
            return [self.heading(2, self.inline(summary.children).strip())] + self.blocks(rest, depth)
        if "callout" in c:
            return [self.callout(n, depth)]
        if "cmd" in c:
            pre = n.find(lambda x: x.tag == "pre")
            return ["```bash\n" + pre.text().strip() + "\n```"]
        if "helper" in c:
            return self.helper(n)
        if "set-list" in c:
            return self.settings_list(n.attrs["data-ed"])
        if "legend" in c:
            items = []
            for s in n.children:
                if isinstance(s, Node):
                    badge = s.find(lambda x: "badge" in x.classes)
                    rest = [x for x in s.children if x is not badge]
                    items.append(f"- **{esc(badge.text())}**: {self.inline(rest).strip()}")
            return ["\n".join(items)]
        out = self.blocks(n.children, depth)
        if "ed" in c and not n.find(lambda x: "chip" in x.classes):
            ed = "java" if "java" in c else "bedrock"
            out.insert(0, f"{CHIP[ed]} **{ed.title()}**")
        return out

    def list(self, n, depth):
        ordered, lines, num = n.tag == "ol", [], 0
        for li in n.children:
            if not isinstance(li, Node) or li.tag != "li":
                continue
            self.note_id(li)
            num += 1
            marker = f"{num}. " if ordered else "- "
            parts = self.blocks(li.children, depth + 1)
            if "ed" in li.classes and not li.find(lambda x: "chip" in x.classes):
                ed = "java" if "java" in li.classes else "bedrock"
                parts[0] = f"{CHIP[ed]} **{ed.title()}:** " + parts[0]
            pad = " " * len(marker)
            body = "\n\n".join(parts).split("\n")
            lines.append(marker + body[0])
            lines.extend((pad + line) if line else "" for line in body[1:])
        return "\n".join(lines)

    def table(self, n):
        rows = [r for r in n.find_all(lambda x: x.tag == "tr")]
        grid = []
        for r in rows:
            self.note_id(r)
            cells = [x for x in r.children if isinstance(x, Node) and x.tag in ("td", "th")]
            grid.append([self.inline(x.children, table=True).strip() or " " for x in cells])
        return self.grid(grid)

    @staticmethod
    def grid(grid):
        width = max(len(r) for r in grid)
        grid = [r + [" "] * (width - len(r)) for r in grid]
        lines = ["| " + " | ".join(grid[0]) + " |", "|" + "---|" * width]
        lines += ["| " + " | ".join(r) + " |" for r in grid[1:]]
        return "\n".join(lines)

    def callout(self, n, depth):
        kind = next((k for k in CALLOUT if k in n.classes), "note")
        title = n.find(lambda x: "t" in x.classes)
        rest = [x for x in n.children if x is not title]
        # the title is bold, so any bold inside it (an edition's name) is made plain
        head = f"**{CALLOUT[kind]} {self.inline(title.children).strip().replace('**', '')}**" if title else ""
        body = "\n\n".join(([head] if head else []) + self.blocks(rest, depth)).split("\n")
        return "\n".join("> " + line if line else ">" for line in body)

    def fragment(self, text):
        """Markdown for a piece of HTML from the guide's script."""
        return "\n\n".join(self.blocks(parse(text).children))

    def helper(self, n):
        if n.find(lambda x: x.attrs.get("id") == "filetype"):
            labels = {b.attrs["data-k"]: b.text() for b in n.find_all(lambda x: x.tag == "button")}
            grid = [["File", "What it is and what to do"]]
            for k, label in labels.items():
                cell = re.sub(r"\n+- ", "<br>• ", self.fragment(self.files[k]))
                cell = cell.replace("\n\n", "<br>").replace("\n", " ")
                grid.append([f"**{esc(label)}**", cell.replace("|", "\\|")])
            return [self.heading(2, "🔎 What kind of file do I have?"), self.grid(grid)]
        if n.find(lambda x: x.attrs.get("id") == "ver"):
            opts = [(o.attrs["value"], o.text()) for o in n.find_all(lambda x: x.tag == "option") if o.attrs.get("value")]
            grid = [["Server version", "Java needed", "Data packs", "Resource pack", "Note"]]
            for value, label in opts:
                v = self.vers[value]
                if not v[0]:
                    grid.append([f"**{esc(label)}**", "Not recommended. Versions this old are very different and "
                                 "aren't supported by this app's pack features.", " ", " ", " "])
                    continue
                grid.append([f"**{esc(label)}**", f"**{esc(v[0])}** or newer"]
                            + [self.fragment(x).replace("\n", " ") for x in v[1:]])
            return [self.grid(grid), "The app checks which Java your server needs and tells you. "
                    "A newer Java usually works too."]
        return []

    def settings_list(self, ed):
        badge = {"pop": "⭐ Popular", "some": "Sometimes", "leave": "🔒 Leave as is", "app": "🤖 The app sets this"}
        out = []
        for g, title in self.groups.items():
            rows = [r for r in self.settings[ed] if r[3] == g]
            if not rows:
                continue
            out.append(self.heading(3, f"{title} ({'Java' if ed == 'java' else 'Bedrock'})"))
            grid = [["Setting", "What it does", "Values"]]
            for key, label, lvl, _g, desc, vals in rows:
                grid.append([f"**{esc(label)}**<br>`{key}`<br>{badge[lvl]}",
                             self.fragment(desc).replace("\n", " ").replace("|", "\\|"),
                             self.fragment(vals or " ").replace("\n", " ").replace("|", "\\|") or " "])
            out.append(self.grid(grid))
        return out

    # -- pages --
    def section(self, sec):
        self.page = Page(sec.attrs["id"])
        self.note_id(sec)
        return "\n\n".join(self.blocks(sec.children))


def build(outdir):
    with open(GUIDE, encoding="utf-8") as f:
        source = f.read()
    tree = parse(source)
    script = "\n".join(s.text() for s in tree.find_all(lambda x: x.tag == "script"))
    conv = Converter(script_data(script))
    sections = {s.attrs["id"]: s for s in tree.find_all(lambda x: x.tag == "section")}
    missing = set(PAGES) ^ set(sections)
    if missing:
        raise SystemExit(f"build-wiki: sections and PAGES differ: {sorted(missing)}")
    titles = {sid: sections[sid].attrs["data-title"] for sid in PAGES}
    bodies = {sid: conv.section(sections[sid]) for sid in PAGES}

    hero = tree.find(lambda x: x.tag == "header")
    tagline = conv.inline(hero.find(lambda x: x.tag == "p").children).strip()
    footer = tree.find(lambda x: x.tag == "footer")
    conv.page = None
    footer_md = "\n\n".join(conv.blocks(footer.children))

    order = list(PAGES)
    pages = {}
    for i, sid in enumerate(order):
        body = bodies[sid]
        if sid == "welcome":
            body = home(tagline, titles) + "\n\n## 👋 Welcome\n\n" + body
        nav = []
        if i > 0:
            nav.append(f"⬅️ Previous: [{plain(titles[order[i - 1]])}]({PAGES[order[i - 1]]})")
        if i + 1 < len(order):
            nav.append(f"Next: [{plain(titles[order[i + 1]])}]({PAGES[order[i + 1]]}) ➡️")
        body += "\n\n---\n\n" + " · ".join(nav)
        pages[PAGES[sid]] = body

    # links to parts of the guide: wiki pages and headings
    def link(m):
        target = m.group(1)
        if target not in conv.ids:
            raise SystemExit(f"build-wiki: link to #{target}, which the guide doesn't have")
        page, anchor = conv.ids[target]
        if target in PAGES:
            anchor = ""
        return page + (f"#{anchor}" if anchor else "")
    used = set()
    for name in pages:
        text = re.sub(r"@@LINK:([\w-]+)@@", link, pages[name])
        for old, new in REWORDS:
            if old in text:
                used.add(old)
                text = text.replace(old, new)
        pages[name] = text.strip() + "\n"
    for old, _new in REWORDS:
        if old not in used:
            raise SystemExit(f"build-wiki: the guide's wording changed, update REWORDS: {old!r}")

    sidebar = ["### 📘 [User guide](Home)", ""]
    starts = dict((sid, title) for title, sid in GROUPS)
    for sid in order:
        if sid in starts:
            sidebar += ["", f"**{starts[sid]}**", ""]
        sidebar.append(f"- [{plain(titles[sid]) if sid != 'welcome' else 'Welcome'}]({PAGES[sid]})")
    sidebar += ["", "**🔗 Links**", "",
                f"- [Download the app]({REPO}/releases/latest)",
                f"- [Report a problem]({REPO}/issues)",
                f"- [Ask a question]({REPO}/discussions)",
                f"- [Report a security problem]({REPO}/security/policy)"]

    os.makedirs(os.path.join(outdir, "images"), exist_ok=True)
    for name, text in pages.items():
        write(os.path.join(outdir, name + ".md"), text)
    write(os.path.join(outdir, "_Sidebar.md"), "\n".join(sidebar).replace("\n\n\n", "\n\n") + "\n")
    write(os.path.join(outdir, "_Footer.md"),
          footer_md + f"\n\nThis wiki is made from the user guide that comes with the app "
          f"(☰ → User Guide, or <kbd>F1</kbd>). Something wrong or unclear? "
          f"[Tell us]({REPO}/issues).\n")
    for name in sorted(conv.images | {"icon.svg"}):
        shutil.copyfile(os.path.join(IMAGES, name), os.path.join(outdir, "images", name))
    return pages


def plain(title):
    """A section title without its leading emoji: "🎒 What you need" -> "What you need"."""
    return title.split(" ", 1)[1] if not title[0].isalnum() else title


def home(tagline, titles):
    def ln(sid):
        return f"[{plain(titles[sid])}]({PAGES[sid]})"
    return "\n".join([
        '<p align="center"><img src="images/icon.svg" width="96" alt=""></p>',
        "",
        f'<p align="center"><b>{html.escape(html.unescape(tagline.replace(chr(92), "")))}</b></p>',
        "",
        "## 🗺️ New here? Start with these",
        "",
        f"1. {ln('requirements')}: check your computer is ready.",
        f"2. {ln('install')}: download the app and start it.",
        f"3. {ln('first-server')}: make a world in a few clicks.",
        f"4. {ln('friends')}: invite people to play.",
        "",
        "Then read on whenever you need to: every page ends with a link to the next one, and the "
        "list on the right (or at the bottom on a phone) has them all. Stuck? Try "
        f"{ln('faq')}.",
    ])


def write(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    made = build(sys.argv[1])
    print(f"Wrote {len(made)} pages to {sys.argv[1]}")
