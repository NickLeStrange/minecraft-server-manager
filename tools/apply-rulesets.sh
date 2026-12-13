#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
# Switches on (or updates) the repository's rulesets from .github/rulesets/*.json:
#   main.json          main can't be deleted or rewritten; changes from anyone but the repo's
#                      admins need a pull request approved by the code owner, with the tests passing
#   version-tags.json  only admins can create, move or delete version tags (they start releases)
# Admins (the maintainer) can still push directly. Needs a public repository, or GitHub Pro for a
# private one, and a token with the repository "Administration" permission.
set -euo pipefail
cd "$(dirname "$0")/.."
repo="$(gh repo view --json nameWithOwner -q .nameWithOwner)"
for f in .github/rulesets/*.json; do
  name="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["name"])' "$f")"
  id="$(gh api "repos/$repo/rulesets" --jq ".[] | select(.name == \"$name\") | .id")"
  if [ -n "$id" ]; then
    gh api -X PUT "repos/$repo/rulesets/$id" --input "$f" >/dev/null
    echo "Updated: $name"
  else
    gh api -X POST "repos/$repo/rulesets" --input "$f" >/dev/null
    echo "Switched on: $name"
  fi
done
