#!/bin/bash
# Saves ../state to the scan-state branch of the store repository as one single commit, so its history never grows.
set -euo pipefail
cd ../state
git add -A
git diff --cached --quiet && exit 0
bot=(-c user.name="store-scan" -c user.email="41898282+github-actions[bot]@users.noreply.github.com")
amend=()
if git rev-parse -q --verify HEAD >/dev/null; then amend=(--amend); fi
git "${bot[@]}" commit -q ${amend[@]+"${amend[@]}"} -m "OSM scan $(date -u +%F)"
git push -qf origin scan-state
