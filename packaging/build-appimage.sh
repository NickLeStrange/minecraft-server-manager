#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
# Builds dist/Overworldly-x86_64.AppImage: one file that runs the app on any
# x86-64 Linux desktop, with no Python, GTK or libadwaita needed on the computer.
#
# How: conda-forge's Python, PyGObject, GTK 4 and libadwaita are installed into AppDir/usr
# with micromamba. conda-forge builds them to run on old systems too (glibc 2.17/2.28), unlike
# the libraries of the computer doing the build. The app's files go in
# AppDir/usr/share/mc-server-manager, AppRun (the start script) at the top, and appimagetool
# packs the folder into the AppImage.
#
# Needs: bash, curl, tar with bzip2, and an internet connection. The first run downloads
# micromamba, appimagetool and about 150 MB of packages into packaging/.cache (reused later).
#
# Usage:  packaging/build-appimage.sh

set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PKG="$ROOT/packaging"
CACHE="$PKG/.cache"          # downloaded tools and the package cache
WORK="$PKG/.build"           # the AppDir is assembled here
APPDIR="$WORK/AppDir"
U="$APPDIR/usr"
OUT="$ROOT/dist"
APP_ID="io.github.McServerManager"
PY=3.13
export ARCH=x86_64

mkdir -p "$CACHE" "$OUT"

# ---- 1. tools ----------------------------------------------------------------------------
if [ ! -x "$CACHE/micromamba" ]; then
  echo ">> Downloading micromamba"
  curl -fL --retry 3 https://micro.mamba.pm/api/micromamba/linux-64/latest \
    | tar -xj -C "$CACHE" --strip-components=1 bin/micromamba
fi
if [ ! -x "$CACHE/appimagetool" ]; then
  echo ">> Downloading appimagetool"
  curl -fL --retry 3 -o "$CACHE/appimagetool" \
    https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-x86_64.AppImage
  chmod +x "$CACHE/appimagetool"
fi

# ---- 2. Python, GTK 4 and libadwaita -------------------------------------------------------
rm -rf "$WORK"
mkdir -p "$WORK"
echo ">> Installing Python $PY, GTK 4 and libadwaita from conda-forge"
MAMBA_ROOT_PREFIX="$CACHE/mamba" "$CACHE/micromamba" create -y -q -p "$U" \
  -c conda-forge --override-channels \
  "python=$PY" pygobject "gtk4>=4.14" "libadwaita>=1.5" adwaita-icon-theme librsvg ca-certificates

# ---- 3. remove what the app doesn't need (headers, docs, translations, tests, tools) --------
echo ">> Trimming"
rm -rf "$U"/conda-meta "$U"/include "$U"/man "$U"/share/{doc,man,info,gtk-doc,locale,gir-1.0,vala,bash-completion,zsh,gettext,aclocal,pkgconfig,applications,thumbnailers,installed-tests} \
       "$U"/lib/{cmake,pkgconfig} "$U"/ssl/misc
find "$U/lib" -maxdepth 1 -name '*.a' -delete
rm -rf "$U/lib/python$PY"/{test,idlelib,tkinter,turtledemo,ensurepip,lib2to3,pydoc_data,unittest/test,config-*}
find "$U/lib/python$PY/site-packages" -maxdepth 1 \( -name 'pip' -o -name 'pip-*' -o -name 'setuptools*' -o -name 'wheel*' \) -exec rm -rf {} +
find "$U/share/icons" -mindepth 1 -maxdepth 1 ! -name Adwaita ! -name hicolor -exec rm -rf {} +
# GTK's demo programs' AppStream files (they'd fail the AppImage catalogue's checks; the app's
# own is added below), and libgcc_s, which every Linux system has (the AppImage catalogue's
# excludelist): the bundled libraries need nothing newer than GCC 4.8's.
rm -rf "$U/share/metainfo" "$U/share/appdata"
rm -f "$U"/lib/libgcc_s.so "$U"/lib/libgcc_s.so.1 "$U"/lib/libgcc_s_asneeded.so

# ---- 4. the app ------------------------------------------------------------------------
echo ">> Adding the app"
mkdir -p "$U/share/mc-server-manager"
cp "$ROOT"/*.py "$ROOT/VERSION" "$ROOT/CHANGELOG.md" "$ROOT/LICENSE" "$U/share/mc-server-manager/"
cp -r "$ROOT/docs" "$U/share/mc-server-manager/docs"
cp -r "$ROOT/portal" "$U/share/mc-server-manager/portal"
cp "$PKG/AppRun" "$APPDIR/AppRun"
chmod +x "$APPDIR/AppRun"
VERSION="$(cat "$ROOT/VERSION")"
cp "$PKG/$APP_ID.svg" "$APPDIR/"
# the desktop entry, with the version (shown by AppImage tools)
sed "/^\[Desktop Entry\]/a X-AppImage-Version=$VERSION" "$PKG/$APP_ID.desktop" > "$APPDIR/$APP_ID.desktop"
cp "$PKG/$APP_ID.png" "$APPDIR/.DirIcon"     # the picture file managers show for the AppImage
mkdir -p "$U/share/applications" "$U/share/icons/hicolor/scalable/apps" "$U/share/icons/hicolor/256x256/apps"
cp "$APPDIR/$APP_ID.desktop" "$U/share/applications/"
cp "$PKG/$APP_ID.svg" "$U/share/icons/hicolor/scalable/apps/"
cp "$PKG/$APP_ID.png" "$U/share/icons/hicolor/256x256/apps/"
# The AppStream metainfo (description, screenshots, release notes from CHANGELOG.md)
mkdir -p "$U/share/metainfo"
"$U/bin/python3" "$PKG/metainfo.py" "$U/share/metainfo/$APP_ID.appdata.xml"
if command -v appstreamcli >/dev/null; then
  appstreamcli validate-tree --no-net "$U" >/dev/null || { appstreamcli validate-tree --no-net "$U"; exit 1; }
else
  echo "   (appstreamcli isn't installed, so the metainfo wasn't checked)"
fi

# Fonts: use the computer's own fonts and font settings.
mkdir -p "$U/etc/fonts"
cat > "$U/etc/fonts/mcsm-fonts.conf" <<'XML'
<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">
<fontconfig>
  <include ignore_missing="yes">/etc/fonts/fonts.conf</include>
  <dir>/usr/share/fonts</dir>
  <dir>/usr/local/share/fonts</dir>
  <dir prefix="xdg">fonts</dir>
  <cachedir prefix="xdg">fontconfig</cachedir>
</fontconfig>
XML

# GTK's settings schemas must be compiled into one file for GLib to read them.
"$U/bin/glib-compile-schemas" "$U/share/glib-2.0/schemas"
# Programs: keep only Python and the image loader indexer (used by AppRun).
find "$U/bin" -mindepth 1 ! -name "python3" ! -name "python$PY" ! -name gdk-pixbuf-query-loaders -exec rm -rf {} +
# Python's compiled files: the AppImage is read-only, so they can't be written later and
# would otherwise be recompiled at every start.
"$U/bin/python3" -m compileall -q -j 0 "$U/lib/python$PY" "$U/share/mc-server-manager" >/dev/null || true

# ---- 5. check it starts ------------------------------------------------------------------
echo ">> Checking"
"$APPDIR/AppRun" --check

# ---- 6. pack -----------------------------------------------------------------------------
echo ">> Packing"
out="$OUT/Overworldly-x86_64.AppImage"
rm -f "$out"
# --appimage-extract-and-run: run appimagetool without needing FUSE on the build computer
# -u: where AppImageUpdate and app managers find newer versions: the .zsync file each release
# has, which appimagetool writes into the folder it runs in (so it runs in dist/)
UPDATE_INFO="gh-releases-zsync|NickLeStrange|overworldly|latest|Overworldly-x86_64.AppImage.zsync"
rm -f "$out.zsync"
(cd "$OUT" && "$CACHE/appimagetool" --appimage-extract-and-run --no-appstream -u "$UPDATE_INFO" "$APPDIR" "$out")
echo
echo "Built $out: version $VERSION ($(du -h "$out" | cut -f1))"
