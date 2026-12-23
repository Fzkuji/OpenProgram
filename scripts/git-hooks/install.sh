#!/bin/sh
# Copy the versioned hooks into the .git/hooks every worktree shares. Hooks
# live outside the repository, so scripts/local-instances/refresh-dev-instance.sh and
# scripts/publishing/publish-github.sh run this each time; the docs check warns if they lag.
set -eu
force=0
case "${1:-}" in
  --force) force=1 ;;
  "") ;;
  *) echo "usage: install.sh [--force]" >&2; exit 2 ;;
esac
here="$(cd -- "$(dirname -- "$0")" && pwd)"
hooks_dir="$(git -C "$here" rev-parse --path-format=absolute --git-common-dir)/hooks"
mkdir -p "$hooks_dir"
# A deploy from an older commit must not downgrade the guards, unless forced or
# the recorded stamp points to an orphaned commit no ref contains anymore.
stamp="$hooks_dir/.installed-from"
head="$(git -C "$here" rev-parse HEAD)"
if test "$force" -eq 0 && test -f "$stamp"; then
  last="$(cat "$stamp")"
  if git -C "$here" cat-file -e "$last^{commit}" 2>/dev/null \
    && test -n "$(git -C "$here" for-each-ref --contains "$last" 2>/dev/null)" \
    && ! git -C "$here" merge-base --is-ancestor "$last" "$head"; then
    echo "git hooks left as installed: this checkout is not at or ahead of ${last%"${last#??????????}"}" >&2
    exit 0
  fi
fi
for hook in pre-commit commit-msg pre-push post-merge; do
  test -f "$here/$hook" || continue
  # macOS checks every new executable file when it first runs, for up to a second.
  if test -x "$hooks_dir/$hook" && cmp -s "$here/$hook" "$hooks_dir/$hook"; then continue; fi
  incoming="$hooks_dir/.$hook.$$"
  cp "$here/$hook" "$incoming"
  chmod 0755 "$incoming"
  mv -f "$incoming" "$hooks_dir/$hook"
done
printf '%s\n' "$head" > "$stamp"
