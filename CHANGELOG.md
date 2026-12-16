# Changelog

Every version of Overworldly (called Worldkeeper in 1.3, and Minecraft Server Manager before
that), newest first. Versions are MAJOR.MINOR.PATCH:
PATCH goes up for fixes, MINOR for new features, MAJOR for changes that break older set-ups.
The app's About dialog shows the newest entry under What's New.

## 1.10.2 - 2026-12-16

- New in the user guide: **Caddy, the portal's web server**. What Caddy is and does for the
  portal, where it's installed from on each system, every file and setting the app makes for
  it, the `caddy` and `mcserver` system users and how to look at them, what you can safely
  check or change yourself, starting over with a new certificate authority, and what removing
  remote access does. Also in the wiki. Troubleshooting has a new entry for “Bad Gateway”.
- Fixed: on a system where the app can't install Caddy, a Caddy you installed yourself after
  setting up remote access had its settings file replaced without the original being kept.
  The original is now kept, and put back when remote access is removed.
- Fixed: when Caddy's repository couldn't be reached (no internet, say), the set-up said it
  had no packages for the system. It now says it couldn't be reached.

## 1.10.1 - 2026-12-16

Fixes found by testing remote access in virtual machines on Fedora 44, Rocky Linux 10,
openSUSE Tumbleweed and openSUSE Leap 16, all with SELinux and firewalld on. All four now set
up, turn the portal on (on port 8443 and on another port), keep it working after restarts,
turn it off and remove everything again.

- Fixed: on openSUSE, Caddy couldn't be installed (Caddy's own build for openSUSE can't be
  installed there). The app now installs openSUSE's own Caddy package, which also works on
  openSUSE Leap, and checks that it came from openSUSE.
- Fixed: with SELinux on (openSUSE in particular), Caddy didn't start, because it also tried
  to offer HTTP/3, which needs a UDP port that SELinux doesn't let it use. The portal now uses
  HTTP/1.1 and HTTP/2 only (the firewall only ever let the portal's TCP port through anyway).
- Fixed: Caddy could start from an older saved copy of its settings instead of the app's
  (openSUSE starts it that way), so a changed port might not have taken effect. It never saves
  such a copy now.
- Fixed: removing remote access left Caddy's settings and data behind on Fedora, RHEL and
  openSUSE, including the private key of Caddy's own certificate authority. When the set-up
  installed Caddy, they're removed with it now (and on Ubuntu and Debian, its data is too).
- Fixed: running the app from its folder (not the AppImage) on systems with GLib 2.80, such as
  RHEL 10 and Rocky Linux 10, the background service didn't start.

## 1.10.0 - 2026-12-16

- New: setting up remote access now **installs Caddy on Fedora, RHEL (and Rocky Linux,
  AlmaLinux, CentOS Stream and Oracle Linux) and openSUSE Tumbleweed** too, not only on Ubuntu
  and Debian. It uses Caddy's own packages (the ones Caddy's website points to), with their
  signing key's fingerprint checked, and checks afterwards that Caddy came from there. Removing
  remote access removes it again. If Caddy couldn't be installed when remote access was set up,
  turning the web portal on now installs it first. Where Caddy can't be installed
  automatically, the set-up says why.
- New: on those systems, the portal's port is opened to the home network in **firewalld**, as
  it already was in ufw, and with **SELinux** on, Caddy is allowed to reach the portal (a small
  policy module, removed with remote access; a portal port other than 8443 is labelled as a
  web port while it's in use).
- Fixed: the user guide opened from the app (F1, the menu or About) showed a broken picture
  instead of the app's icon, and no pictures at all, in browsers that are installed as Snaps
  (such as Firefox on Ubuntu), because those only get the one file. The app now opens a copy of
  the guide with its pictures inside it.

## 1.9.1 - 2026-12-14

- Fixed: in the app's Remote Access → Users, a portal user couldn't be given the permissions to
  manage kits or change play times (the web portal's own user page had them). The activity log
  in the app now also describes kits, play time countdowns, update checks and check starts in
  words, and the portal describes kit changes too.

## 1.9.0 - 2026-12-14

- New: **updating a server, step by step**, in the app (Settings → Check for Updates…) and in
  the web portal (Settings → Server software). It's always your choice: the app checks whether
  a newer official version is out and says what may stop working (the world can't go back to
  the older version, and the data packs, resource packs or add-ons in use may not work with
  it). It then suggests a backup, and once the backup is saved and checked, you click to go on.
- The world, settings, allowlist and packs stay where they are. Kits are written again for the
  new version by themselves, and packs made for an older version are listed (they're turned
  off when the server starts, and you can turn them on again).
- After updating, **Start and Check** starts the server and lists the errors and warnings it
  printed while starting, so you can see whether everything loaded.
- Bedrock servers set up with a preview version are updated to the newest preview.

## 1.8.2 - 2026-12-14

- Fixed: the Server resources panel grew and shrank as the network numbers changed. Received
  and sent now have their own line under each network title, in places of fixed width.

## 1.8.1 - 2026-12-14

- Fixed: after an update, the message that the background service still runs the older version
  showed only for a moment, so the servers could miss the new features (network traffic, play
  time, kits) without anyone noticing. A bar now stays at the top of the window until the
  service is updated, with an **Update…** button.

## 1.8.0 - 2026-12-14

- New: **how players connect**, clearer and easy to copy. The Players tab shows the server's
  address on your network, the computer's name (like `minecraft-pc.local`), its IPv6 address
  if it has one, and the port, each with a copy button. **Look Up** finds your internet
  address for friends elsewhere (it asks api.ipify.org, only when you click). The web portal's
  Status page shows the same, with Copy buttons.
- New: **network traffic** in Server resources and on the portal's Status page: what the
  server receives and sends (Java servers) and what the whole computer does, each second and
  in all. Bedrock servers use UDP, which the computer doesn't count server by server, so for
  them only the computer's traffic is shown.
- Fixed: the Kits tab didn't update after switching servers or after kits changed elsewhere.

## 1.7.0 - 2026-12-14

- New: **play time**, for example to limit children's playing time. In the new Play Time tab,
  choose the days and hours a server may be played on (several per day if you like, and past
  midnight). Outside play time, either the server is stopped, starting again by itself when
  play time begins, or it keeps running and players are kicked, except the ones you always
  allow. Before play time ends, players get warnings and a countdown, as for a restart.
- Outside play time, the server can still be started from the app (it asks first), but not
  from the web portal. Changing play times is a new permission for portal users.
- When play time stops the server, it can be backed up, and a scheduled restart in the last
  minutes of play time is skipped. The web portal has a Play Time page and shows the
  countdown too.

## 1.6.0 - 2026-12-14

- New: **kits for Bedrock servers** (1.21.90 and newer). Players type the command `/kit` and a
  kit's name, without cheats; `/kit` on its own lists their kits. Kits work as on Java: who may
  claim them, how often, private answers, and the details in the Console. Items can have a name
  and enchantments (up to their usual highest level), and potions and tipped arrows a potion type.
- On Bedrock, kits use a small add-on that the app puts on the server, and the server setting
  `content-log-console-output-enabled`, which lets the app see players typing `/kit`. Before
  turning it on, the app and the web portal explain that warnings and errors from add-ons will
  then show in the Console too, which is normal. It's turned off again when the last kit is
  removed. The server needs one restart before players can use `/kit`.

## 1.5.0 - 2026-12-14

- New: **kits** for Java servers (Minecraft 1.13 and newer). In the new Kits tab, build sets of
  items that players get by typing `!kit` and the kit's name in the chat; `!kit` on its own
  lists the kits a player may have. Pick any block, tool, food or other item the server's
  version has, how many, a name, enchantments at any level, a potion type, and unbreakable.
  Each kit can be for everyone or only for the players you list, and claimed without limit,
  once per player, or once every so many minutes, hours or days.
- Players are answered privately, so the chat doesn't fill up, and what was given to whom is
  written in the Console. Kits can also be given to an online player straight away, from the
  app or the web portal.
- The web portal has a Kits page too, and a new permission for portal users: make and change
  kits, and give them out.
- Fixed: on Minecraft 1.21 and newer, the console's auto-complete suggested a few group names
  (such as curse) as enchantments. The list is made again the next time it's needed.

## 1.4.0 - 2026-12-13

- The app is now called **Overworldly**, because the name Worldkeeper was already taken. The app,
  the web portal, the user guide and the AppImage (`Overworldly-x86_64.AppImage`) all use the new
  name, and the project's GitHub page has moved to the new name (the old address still leads
  there). Your servers, worlds, settings and web portal are not affected.
- If you use the AppImage 1.3.1 to 1.3.3, download 1.4.0 once by hand: those versions look for
  updates under the old file name. From 1.4.0 on, updates are found again.
- Your authenticator app may still list the web portal's code under the old name. The code is
  the same, so there's nothing to change.
- The portal's Caddy settings file and firewall rules are now labelled with the app's ID instead
  of its name, so a future rename can't affect them. Labels from older versions are still
  recognised, and are replaced the next time the portal is updated or turned on.
- The user guide now explains only the AppImage. Running the app from its source folder is
  described in the README.

## 1.3.3 - 2026-12-13

- Fixed: on computers without FUSE, or when the AppImage was started with
  `--appimage-extract-and-run`, the app could stop at "Couldn't start the background service".
  It now starts the service another way when that happens.

## 1.3.2 - 2026-12-13

- The AppStream description now also passes the checks of older systems, such as Ubuntu 22.04.

## 1.3.1 - 2026-12-13

- The AppImage can update itself: AppImageUpdate and app managers such as AppImageLauncher
  find new versions, and download only what changed.
- Software centres and the AppImage catalogue now show Worldkeeper's description, screenshots
  and release notes.
- The AppImage is tidier: it no longer contains files for GTK's demo programs, or a system
  library every computer already has.

## 1.3.0 - 2026-12-13

- Minecraft Server Manager is now called **Worldkeeper**, so it can't be mixed up with other
  apps of the same name. The app, the web portal, the user guide and the AppImage
  (`Worldkeeper-x86_64.AppImage`) all use the new name, and the project lives at
  github.com/NickLeStrange/worldkeeper (old links still work).
- Nothing about your servers changes, and an existing remote access set-up keeps working. Apps
  you added before, such as your authenticator app, may still show the old name.
- The app menu still finds it if you search for "Minecraft Server Manager".

## 1.2.2 - 2026-12-13

- The user guide is now also on the GitHub wiki, one page per topic, with a sidebar and links
  from each page to the next. `tools/build-wiki.py` builds the wiki from the guide, so the two
  always match.

## 1.2.1 - 2026-12-13

- The security policy now lists 1.2.x as the supported version, and a test fails if it falls
  behind the app's version.

## 1.2.0 - 2026-12-13

- Minecraft Server Manager is now free software under the GNU Affero General Public License,
  version 3 or later. You can use it, read and change its code, and share it; shared or
  network-run changed versions must offer their source code under the same license.
- The license is shown in the About dialog (Legal), on the web portal (at the bottom of every
  page, with a link to this version's source code) and in the user guide, and ships with the
  AppImage and the background service.
- Every source file carries an SPDX license identifier.

## 1.1.5 - 2026-12-13

- Repository protection: the maintainer reviews every change (CODEOWNERS), the tests run for
  every pull request and push, and rules for main and the version tags are ready to switch on.
- GitHub Actions may only use GitHub's own actions, pinned to exact commits.

## 1.1.4 - 2026-12-13

- The AppImage is no longer published under GitHub Packages, which suggested a container image;
  download it from the releases instead.

## 1.1.3 - 2026-12-13

- The AppImage is attached to each release, with a SHA-256 checksum to check the download, and
  published under GitHub Packages.
- Releases are built automatically: each version tag runs the tests, builds the AppImage and
  publishes it.

## 1.1.2 - 2026-12-13

- GitHub Discussions for questions, ideas and showing off set-ups, with a welcome post; the
  README links to them.

## 1.1.1 - 2026-12-13

- A security policy (SECURITY.md): which versions get security fixes, how to report a problem
  privately, what to expect and when, coordinated disclosure, scope and safe harbour.
- The user guide now warns never to forward the web portal's port on your router.

## 1.1.0 - 2026-12-13

- Servers run in a background service, so they keep running when the window is closed.
- Remote access: a locked-down system service, set up and removed with your system password.
- A web portal for phones and computers on your home network, with the same features as the
  app, over HTTPS.
- Portal users, each with a password, an authenticator app and their own permissions, and an
  activity log of every sign-in and change.
- Packs made for another Minecraft version are found, switched off and marked with a warning;
  you can still switch them on.
- Remove several packs at once, in the app and in the portal.
- An open portal page refreshes itself after an update.
- A new app icon, shared by the app, the portal and the user guide, and a fuller About dialog.
- A security review of the whole app, with every problem found fixed, and automated security
  tests.
- Version numbers, shown in the app and the portal, and this changelog.

## 1.0.0 - 2026-12-12

- Set up official Java Edition and Bedrock Edition servers, or add a server folder you already
  have.
- Start, stop and restart servers, with a live console, ready-made commands and auto-complete.
- See who's online, and op, kick or ban players.
- Change server.properties in a form, with search.
- Add data packs, resource packs and Bedrock add-ons, and switch them on and off.
- Scheduled messages, join messages and scheduled restarts, with verified backups.
- Restore a backup of the world, the settings or both.
- Resource graphs for CPU and memory, and the world's size.
- An option to keep running in the system tray.
- An illustrated user guide, and an AppImage that runs on any Linux desktop.
