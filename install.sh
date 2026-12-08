#!/usr/bin/env bash
# Adds "Minecraft Server Manager" to the Ubuntu app grid for the current user.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
chmod +x "$DIR/app.py"
mkdir -p "$HOME/.local/share/applications"
cat > "$HOME/.local/share/applications/io.github.McServerManager.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=Minecraft Server Manager
Comment=Set up and manage vanilla Minecraft Java and Bedrock servers
Exec=/usr/bin/python3 "$DIR/app.py"
Icon=applications-games
Terminal=false
Categories=Game;Utility;
StartupWMClass=io.github.McServerManager
DESKTOP
update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true
echo "Installed. Find 'Minecraft Server Manager' in your app grid, or run: python3 $DIR/app.py"
