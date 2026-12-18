#!/usr/bin/env bash
# Install what package-lock.json names into this checkout, without package scripts.
#
# A worktree may link its node_modules to another checkout's. npm empties a
# node_modules it installs into, and through a link it would empty the other
# checkout's, so the links go first and the packages land here.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
unset npm_config_workspace npm_config_workspaces
for linked in node_modules apps/*/node_modules; do
  if test -L "$linked"; then
    printf '%s is a link to %s; installing here instead\n' "$linked" "$(readlink "$linked")"
    rm -- "$linked"
  fi
done
npm ci --ignore-scripts
