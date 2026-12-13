#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""Writes the app's AppStream metainfo: what software centres and the AppImage catalogue show
(name, summary, description, screenshots, links, license and release notes).

    python3 packaging/metainfo.py OUTFILE

The release notes come from CHANGELOG.md, and the screenshots are the user guide's, linked at
this version's tag, so they always match the version described. build-appimage.sh puts the file
in the AppImage as usr/share/metainfo/io.github.McServerManager.appdata.xml (the AppImage
catalogue's checker only looks for the .appdata.xml name).
"""

import os
import re
import sys
from xml.sax.saxutils import escape

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import version  # noqa: E402

APP_ID = "io.github.McServerManager"
RELEASES = 10          # how many versions the release notes go back
# Link types that the AppStream of the AppImage catalogue's test system (Ubuntu 22.04,
# appstreamcli 0.15) knows: newer ones such as vcs-browser and contribute are warnings there, and
# any warning fails the catalogue's lint.
URL_TYPES = {"homepage", "bugtracker", "faq", "help", "donation", "translate", "contact"}
SCREENSHOTS = [        # (file in docs/img, caption)
    ("console.png", "Follow a running server's console, players and resource use"),
    ("new-server.png", "Set up a Java or Bedrock server in a few clicks"),
    ("players.png", "See who's online, and make players operators, kick or ban them"),
    ("packs-java.png", "Add data packs and resource packs, and switch them on and off"),
    ("schedule.png", "Schedule chat messages, restarts and backups"),
    ("settings.png", "Change the server's settings, with every setting explained"),
]


def inline(text):
    """A changelog line as AppStream description text: `code` stays code, **bold** is dropped."""
    out, pos = [], 0
    for m in re.finditer(r"`([^`]+)`", text):
        out.append(escape(text[pos:m.start()]))
        out.append(f"<code>{escape(m.group(1))}</code>")
        pos = m.end()
    out.append(escape(text[pos:]))
    return "".join(out).replace("**", "")


def build():
    repo = version.SOURCE_URL
    raw = repo.replace("https://github.com/", "https://raw.githubusercontent.com/")
    tag = f"v{version.VERSION}"
    shots = []
    for i, (name, caption) in enumerate(SCREENSHOTS):
        kind = ' type="default"' if i == 0 else ""
        shots.append(f"""    <screenshot{kind}>
      <image>{raw}/{tag}/docs/img/{name}</image>
      <caption>{escape(caption)}</caption>
    </screenshot>""")
    releases = []
    for v, date, changes in version.changelog()[:RELEASES]:
        items = "\n".join(f"          <li>{inline(c)}</li>" for c in changes)
        releases.append(f"""    <release version="{v}" date="{date}">
      <url type="details">{repo}/releases/tag/v{v}</url>
      <description>
        <ul>
{items}
        </ul>
      </description>
    </release>""")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!-- SPDX-License-Identifier: CC0-1.0
     Written by packaging/metainfo.py; don't edit by hand. -->
<component type="desktop-application">
  <id>{APP_ID}</id>
  <metadata_license>CC0-1.0</metadata_license>
  <project_license>{version.LICENSE_SPDX}</project_license>
  <name>Worldkeeper</name>
  <summary>Run your own Minecraft servers at home</summary>
  <developer id="io.github.nicklestrange">
    <name>NickLeStrange</name>
  </developer>
  <description>
    <p>
      Worldkeeper sets up and runs the official Minecraft servers, for Java Edition and Bedrock
      Edition, without typing commands. Pick an edition and a version, and it downloads the
      server from Mojang and gets it ready.
    </p>
    <ul>
      <li>Start, stop and restart servers, follow the console and send commands with auto-complete</li>
      <li>See who's online, with graphs of CPU and memory use</li>
      <li>Change every server setting, each one explained in plain words</li>
      <li>Add data packs, resource packs and Bedrock add-ons, with a check for the server's version</li>
      <li>Schedule chat messages, restarts with warnings, and checked backups, and restore them</li>
      <li>Keep servers running in the background when the window is closed</li>
      <li>Optionally, a web portal for looking after the servers from any phone or computer at home, with sign-in by password and authenticator app</li>
    </ul>
    <p>
      Worldkeeper is not an official Minecraft product, and is not approved by or associated
      with Mojang or Microsoft.
    </p>
  </description>
  <launchable type="desktop-id">{APP_ID}.desktop</launchable>
  <url type="homepage">{repo}</url>
  <url type="bugtracker">{repo}/issues</url>
  <url type="help">{repo}/wiki</url>
  <screenshots>
{chr(10).join(shots)}
  </screenshots>
  <categories>
    <category>Game</category>
  </categories>
  <keywords>
    <keyword>Minecraft</keyword>
    <keyword>server</keyword>
    <keyword>Java</keyword>
    <keyword>Bedrock</keyword>
  </keywords>
  <branding>
    <color type="primary" scheme_preference="light">#86cf5a</color>
    <color type="primary" scheme_preference="dark">#3f8526</color>
  </branding>
  <requires>
    <display_length compare="ge">768</display_length>
  </requires>
  <supports>
    <control>pointing</control>
    <control>keyboard</control>
  </supports>
  <content_rating type="oars-1.1"/>
  <releases>
{chr(10).join(releases)}
  </releases>
</component>
"""


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    with open(sys.argv[1], "w", encoding="utf-8") as f:
        f.write(build())
