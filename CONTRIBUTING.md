# Contributing to Minecraft Server Manager

Thanks for wanting to help! Bug reports, ideas, fixes to the guide and code are all welcome.
This is a hobby project looked after by one maintainer, so replies can take a few days.

Everyone taking part follows the [code of conduct](CODE_OF_CONDUCT.md).

## Ways to help

- **Ask a question or share an idea:** start a
  [discussion](https://github.com/NickLeStrange/minecraft-server-manager/discussions). Ideas are
  easiest to talk through there before anyone writes code.
- **Report a bug:** open an [issue](https://github.com/NickLeStrange/minecraft-server-manager/issues/new/choose)
  with the **Bug report** form. Search the existing issues first, in case it's already known.
- **Suggest a feature:** use the **Feature request** form, and say what you're trying to do, not
  only how. There may be an easier way.
- **Improve the user guide:** it's [`docs/index.html`](docs/index.html). The
  [wiki](https://github.com/NickLeStrange/minecraft-server-manager/wiki) is built from it, so
  change the guide, not the wiki.
- **Fix something or add a feature:** see below. For anything bigger than a small fix, please
  open an issue or discussion first, so you don't spend time on something that can't be merged.

> **Found a security problem?** Don't open an issue or a pull request about it. Report it
> privately, as the [security policy](SECURITY.md) explains.

## Setting up

The app is Python 3 with GTK 4 and libadwaita, and runs from the repository on Ubuntu 24.04 or
newer (or another Linux with those installed):

```bash
git clone https://github.com/NickLeStrange/minecraft-server-manager.git
cd minecraft-server-manager
git config core.hooksPath tools/hooks   # the version check, see "Versions" below
python3 app.py
```

It uses only Python's standard library and the system's GTK bindings (`python3-gi`,
`gir1.2-gtk-4.0`, `gir1.2-adw-1`): please don't add other dependencies. The
[README](README.md#how-the-code-is-organized) explains which file does what.

## Running the tests

```bash
MCSM_USER_SERVICE=1 python3 -m unittest discover tests
```

`MCSM_USER_SERVICE=1` keeps the tests away from a system-wide service, if your computer has one.
The tests also run on GitHub for every pull request, and must pass before it can be merged.

## Making a pull request

1. Fork the repository and make a branch for your change.
2. Keep the change to one thing. Small pull requests are reviewed sooner.
3. Add or update tests for what you changed. Anything to do with sign-in, permissions, files,
   uploads or the system service needs a test in [`tests/test_security.py`](tests/test_security.py).
4. If what users see changes, update the user guide (`docs/index.html`), and the web portal too:
   everything the app can do, the portal must be able to do (`tests/test_parity.py` checks).
5. If the change touches the app or the portal, raise the version (see below).
6. Fill in the pull request form. The maintainer reviews every pull request, and GitHub runs the
   tests once the maintainer has approved running them for first-time contributors.

## Versions

The version in [`VERSION`](VERSION) follows [semantic versioning](https://semver.org). A change
to anything shipped with the app (the Python files, `portal/`, `docs/`, `packaging/`,
`install.sh`, `CHANGELOG.md`, `LICENSE`) raises it: **PATCH** for a fix, **MINOR** for a new
feature, **MAJOR** for something that breaks older set-ups. Add an entry for the new version at
the top of [`CHANGELOG.md`](CHANGELOG.md), written for people who use the app. Changes only to the
README, policies, `.github/`, tests or tools need no new version. The pre-commit hook checks this.

## How the project is written

- **Security first.** The app runs servers and a web portal on people's home networks. Check
  every input, give every part only the access it needs, and never show passwords, keys or
  folder paths to the portal. If you're unsure, ask in your pull request.
- **Plain words.** The app and the guide are written for players, including young ones and
  people new to servers. Say what things do, not how they're built, and avoid jargon.
- **Changes to the computer** (anything that needs root) go through `system.py` and always ask
  for the system password.
- **Style:** follow the code around your change. Functions and modules have a docstring saying
  what they're for. New files start with the license header:

  ```python
  # SPDX-License-Identifier: AGPL-3.0-or-later
  # Copyright (C) 2026 <your name or GitHub user name>
  ```

## Using AI tools

This project is written with the help of Claude, an AI model (see the
[README](README.md#how-this-app-is-made)), and you're welcome to use AI tools too. You're
responsible for what you send: read and understand every line, run the tests, and say in your
pull request that AI helped.

## License

Minecraft Server Manager is free software under the
[GNU Affero General Public License, version 3 or later](LICENSE). By sending a pull request, you
agree that your contribution is licensed under the same terms.
