#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
# Adds "Worldkeeper" to the Ubuntu app grid for the current user.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
chmod +x "$DIR/app.py"
mkdir -p "$HOME/.local/share/applications" "$HOME/.local/share/icons/hicolor/scalable/apps"
cp "$DIR/packaging/io.github.McServerManager.svg" "$HOME/.local/share/icons/hicolor/scalable/apps/"
touch "$HOME/.local/share/icons/hicolor"   # tells the desktop the icons changed
cat > "$HOME/.local/share/applications/io.github.McServerManager.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=Worldkeeper
GenericName=Minecraft Server Manager
Keywords=Minecraft;server;Java;Bedrock;
Comment=Set up and manage vanilla Minecraft Java and Bedrock servers
Exec=/usr/bin/python3 "$DIR/app.py"
Icon=io.github.McServerManager
Terminal=false
Categories=Game;Utility;
StartupWMClass=io.github.McServerManager
DESKTOP
update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true
echo "Installed. Find 'Worldkeeper' in your app grid, or run: python3 $DIR/app.py"
