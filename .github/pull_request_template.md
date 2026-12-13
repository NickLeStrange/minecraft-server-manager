<!-- Thanks for contributing! Please read CONTRIBUTING.md first. Security problems: don't use a
     pull request, follow SECURITY.md instead. -->

## What this changes

<!-- What does it do, and why? Link the issue or discussion: "Fixes #123". -->

## How it was tested

<!-- What you ran or tried, on which system and edition (Java, Bedrock). -->

## Checklist

- [ ] The tests pass: `MCSM_USER_SERVICE=1 python3 -m unittest discover tests`
- [ ] New or changed behaviour has tests (security-related changes in `tests/test_security.py`)
- [ ] Anything new in the app works in the web portal too, and the reverse
- [ ] The user guide (`docs/index.html`) is updated, if what users see changed
- [ ] If the app or portal changed: `VERSION` is raised and `CHANGELOG.md` has an entry for it
- [ ] Nothing private (passwords, keys, personal details) is in the change
- [ ] If AI tools helped, I've read and understood every line, and say so above
- [ ] I agree that my contribution is licensed under the AGPL-3.0-or-later, like the project
