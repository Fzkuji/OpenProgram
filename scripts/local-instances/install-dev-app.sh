#!/usr/bin/env bash
set -euo pipefail

# Install "/Applications/OpenProgram Dev.app": the Desktop shell of this
# checkout over the development instance (profile `dev`, port 18200,
# ~/.openprogram-dev). It carries no runtime of its own; the worker runs from
# the runtime scripts/local-instances/refresh-dev-instance.sh keeps under
# ~/.openprogram-dev/runtime, and Resources/instance.json points the shell at
# it (apps/desktop/main/instance.js). The shell is built whole from this
# checkout (scripts/release/build-desktop-shell.sh), Electron included, so a
# new Electron runs here before a release brings it to the stable App. The
# stable App, its runtime and its worker are never touched.
#
#   install-dev-app.sh            all of the below in turn
#   install-dev-app.sh prepare    build, name and sign the App beside the
#                                 installed one, when its shell changed
#   install-dev-app.sh swap       close the App and replace it by the prepared one
#   install-dev-app.sh restore    bring the replaced App back
#   install-dev-app.sh reopen     open the App again if a swap closed it
#
# An App whose shell did not change is not signed, replaced or closed. What a
# swap closed and replaced is on disk (desktop-shell/reopen, swapped), so a
# deploy that was interrupted between two of these is completed by the next.

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
dev_app="/Applications/OpenProgram Dev.app"
dev_name="OpenProgram Dev"
dev_identifier="ai.openprogram.desktop.dev"
state_dir="$HOME/.openprogram-dev"
port=18200
# The stable App's browser debugging port is 9223 (apps/desktop/main/instance.js).
debug_port=9224
local_python="${OPENPROGRAM_LOCAL_PYTHON:-$(command -v python3)}"
shell_cache="$state_dir/desktop-shell"
prepared="$shell_cache/staged/$dev_name.app"

stamp() {
  printf '[dev app %s] %s\n' "$(date '+%H:%M:%S')" "$*"
}

test "$(uname -s)" = Darwin || { printf 'the development App is macOS only\n' >&2; exit 1; }
# A swap that was interrupted between its two moves left no App in place.
if ! test -e "$dev_app" && test -e "$dev_app.previous"; then
  mv "$dev_app.previous" "$dev_app"
fi

# The App's own process. The Worker's launchd job runs the same executable as
# Node ("OpenProgram -e ...", host/system_access/macos_identity.py): matching
# it would count the App as open, and stopping it stops the Worker.
dev_process="^${dev_app}/Contents/MacOS/OpenProgram( --| [^-]|\$)"

register() {
  # Launch Services caches bundle names and icons by modification date.
  touch "$dev_app"
  /System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$dev_app" >/dev/null 2>&1 || true
}

prepare() {
  revision="$(git -C "$repo_root" rev-parse HEAD)"

  work_dir="$(mktemp -d "${TMPDIR:-/tmp}/openprogram-dev-app.XXXXXX")"
  trap 'rm -rf "$work_dir"' EXIT
  stage="$work_dir/$dev_name.app"
  rm -rf "$shell_cache/staged" "$shell_cache/staged.new"

  # The shell is built from apps/desktop and the installed packages. The last one
  # built is kept beside the runtime with what it was built from, and keeps its
  # identity ("id") when other packages build the same shell again.
  shell_inputs=""
  if test -z "$(git -C "$repo_root" status --porcelain --untracked-files=all 2>/dev/null || echo unknown)"; then
    shell_inputs="$({ node --version; git -C "$repo_root" ls-tree -r HEAD -- apps/desktop package.json \
      package-lock.json scripts/release/build-desktop-shell.sh | grep -v -E '	apps/desktop/(tests/|README)'; } |
      shasum -a 256 | cut -d' ' -f1)"
  fi
  # How a shell becomes the development App: its name, port and signature.
  install_inputs="$(cat "$repo_root/scripts/local-instances/install-dev-app.sh" "$repo_root/scripts/release/local-macos-signing.py" \
    "$repo_root/openprogram/operations/self_update/delivery/local_signing.py" \
    "$repo_root/openprogram/operations/self_update/delivery/signing_keychain.py" | shasum -a 256 | cut -d' ' -f1)"
  installed="$(cat "$dev_app/Contents/Resources/openprogram-shell-inputs" 2>/dev/null || true)"
  kept_shell() { printf '%s %s' "$(cat "$shell_cache/id" 2>/dev/null)" "$install_inputs"; }
  if test -n "$shell_inputs" && test -d "$shell_cache/OpenProgram.app" \
    && test "$shell_inputs" = "$(cat "$shell_cache/inputs" 2>/dev/null)"; then
    if test "$installed" = "$(kept_shell)"; then
      stamp "the App is unchanged; it stays as it is"
      return 0
    fi
    stamp "the Desktop shell is unchanged; naming and signing it for ${revision:0:10}"
    cp -c -R -p "$shell_cache/OpenProgram.app" "$stage" 2>/dev/null \
      || { rm -rf "$stage"; cp -R -p "$shell_cache/OpenProgram.app" "$stage"; }
  else
    stamp "building the Desktop shell of ${revision:0:10}"
    OPENPROGRAM_LOCAL_PYTHON="$local_python" \
      "$repo_root/scripts/release/build-desktop-shell.sh" "$work_dir/shell"
    if diff -rq "$work_dir/shell/OpenProgram.app" "$shell_cache/OpenProgram.app" >/dev/null 2>&1 && test -s "$shell_cache/id"; then
      if test -n "$shell_inputs"; then printf '%s\n' "$shell_inputs" > "$shell_cache/inputs"; fi
      if test "$installed" = "$(kept_shell)"; then
        stamp "the App is unchanged; it stays as it is"
        return 0
      fi
    else
      rm -rf "$shell_cache/OpenProgram.app" "$shell_cache/inputs" "$shell_cache/id"
      mkdir -p "$shell_cache"
      cp -c -R -p "$work_dir/shell/OpenProgram.app" "$shell_cache/OpenProgram.app" 2>/dev/null \
        || { rm -rf "$shell_cache/OpenProgram.app"; cp -R -p "$work_dir/shell/OpenProgram.app" "$shell_cache/OpenProgram.app"; }
      # The two marks last: without them the copy is not used.
      printf '%s\n' "${shell_inputs:-$revision-$(date +%s)}" > "$shell_cache/id"
      if test -n "$shell_inputs"; then printf '%s\n' "$shell_inputs" > "$shell_cache/inputs"; fi
    fi
    mv "$work_dir/shell/OpenProgram.app" "$stage"
  fi
  plist="$stage/Contents/Info.plist"
  plutil -replace CFBundleIdentifier -string "$dev_identifier" "$plist"
  # CFBundleName stays: Electron finds "<CFBundleName> Helper.app" by it.
  plutil -replace CFBundleDisplayName -string "$dev_name" "$plist"
  "$local_python" -I - "$stage/Contents/Resources/instance.json" "$dev_name" "$port" "$debug_port" "$state_dir/runtime" <<'PY'
import json, sys
path, name, port, debug_port, runtime = sys.argv[1:]
with open(path, "w", encoding="utf-8") as stream:
    json.dump({"name": name, "profile": "dev", "port": int(port),
               "debugPort": int(debug_port), "runtime": runtime},
              stream, indent=2)
PY
  printf '%s\n' "$revision" > "$stage/Contents/Resources/openprogram-source-revision"
  kept_shell > "$stage/Contents/Resources/openprogram-shell-inputs"
  "$local_python" "$repo_root/scripts/release/local-macos-signing.py" prepare --development --app "$stage"
  "$local_python" "$repo_root/scripts/release/local-macos-signing.py" sign --development --app "$stage"
  codesign --verify --deep --strict "$stage"
  mkdir -p "$shell_cache/staged.new"
  mv "$stage" "$shell_cache/staged.new/"
  mv "$shell_cache/staged.new" "$shell_cache/staged"
}

swap() {
  test -d "$prepared" || return 0
  rm -rf "$dev_app.previous"
  # Swap the bundle while the App is closed. What it was is written before it
  # closes, so it opens again even when this deploy ends here.
  reopen="$shell_cache/reopen"
  if pgrep -f "$dev_process" >/dev/null 2>&1; then
    if lsappinfo info -only bundleid "$(lsappinfo front 2>/dev/null)" 2>/dev/null | grep -q "\"$dev_identifier\""; then
      printf 'front\n' > "$reopen"
    else
      printf 'behind\n' > "$reopen"
    fi
    stamp "quitting the development App"
    osascript -e "tell application id \"$dev_identifier\" to quit" >/dev/null 2>&1 || true
    for _ in $(seq 1 100); do
      pgrep -f "$dev_process" >/dev/null 2>&1 || break
      sleep 0.1
    done
    pkill -f "$dev_process" >/dev/null 2>&1 || true
  fi
  # Until the Worker runs from the new App too (dev_release.py removes it).
  : > "$shell_cache/swapped"
  test ! -e "$dev_app" || mv "$dev_app" "$dev_app.previous"
  mv "$prepared" "$dev_app"
  rmdir "$shell_cache/staged"
  register
  stamp "installed $dev_app"
}

restore() {
  if test -e "$dev_app.previous"; then
    rm -rf "$dev_app"
    mv "$dev_app.previous" "$dev_app"
    register
  fi
  rm -f "$shell_cache/swapped"
}

reopen() {
  local how
  rm -rf "$dev_app.previous"
  how="$(cat "$shell_cache/reopen" 2>/dev/null || true)"
  test -n "$how" || return 0
  if test "$how" = front; then
    open -a "$dev_app" || true
  else
    # It comes back behind what the user is doing: the App activates itself
    # when its window is ready, and the front is handed straight back.
    "$local_python" "$repo_root/openprogram/host/_platform/front.py" "$dev_app" 30 >/dev/null 2>&1 &
    sleep 0.3
    open -g -a "$dev_app" || true
  fi
  rm -f "$shell_cache/reopen"
}

case "${1:-all}" in
  prepare | swap | restore | reopen) "$1" ;;
  all)
    prepare
    swap
    reopen
    ;;
  *)
    printf 'unknown action: %s\n' "$1" >&2
    exit 2
    ;;
esac
