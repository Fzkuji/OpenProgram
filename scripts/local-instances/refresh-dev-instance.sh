#!/usr/bin/env bash
set -euo pipefail

# Build this checkout into the development instance: a runtime under
# ~/.openprogram-dev/runtime, served by the `dev` profile's worker on port
# 18200, and on macOS the "OpenProgram Dev" App over it
# (scripts/local-instances/install-dev-app.sh). The stable App is the official
# release with its own updater; its App, runtime, worker and data are never
# touched, so this is safe to run from a conversation in the stable App.
# See openprogram/operations/worker/dev_instance.py for how the two instances relate.

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
state_dir="$HOME/.openprogram-dev"
runtime="$state_dir/runtime"
port=18200
uv_bin="${OPENPROGRAM_UV_BIN:-$(command -v uv || true)}"

stamp() {
  printf '[dev refresh %s] %s\n' "$(date '+%H:%M:%S')" "$*"
}

# Each check can be switched off for this machine: `openprogram dev checks`
# (openprogram/operations/worker/dev_instance.py) writes one `name=off` a line.
check_off() {
  grep -qxF "$1=off" "$state_dir/deploy-checks" 2>/dev/null || return 1
  stamp "the $1 check is off (openprogram dev checks $1 on turns it on)"
}

test -n "$uv_bin" && test -x "$uv_bin" || {
  printf 'uv is required to refresh the development instance\n' >&2
  exit 1
}
if test -n "$(git -C "$repo_root" status --porcelain --untracked-files=all)" && ! check_off uncommitted; then
  printf 'refusing to deploy uncommitted source changes; commit them first\n' >&2
  exit 1
fi
revision="$(git -C "$repo_root" rev-parse HEAD)"
# Deploys run while the stable App is in use; the build yields the CPU to it.
renice -n 10 -p $$ >/dev/null 2>&1 || true

# One deploy at a time; a second one waits instead of interleaving installs.
mkdir -p "$state_dir"
lock_dir="$state_dir/.refresh.lock"
until mkdir "$lock_dir" 2>/dev/null; do
  if ! kill -0 "$(cat "$lock_dir/pid" 2>/dev/null || echo 0)" 2>/dev/null; then
    rm -rf "$lock_dir"
    continue
  fi
  sleep 1
done
printf '%s\n' "$$" > "$lock_dir/pid"
work_dir="$(mktemp -d "${TMPDIR:-/tmp}/openprogram-dev-wheel.XXXXXX")"
trap 'rm -rf "$work_dir" "$lock_dir"' EXIT

# Remember the source checkout (not this worktree) for `openprogram dev`.
common_dir="$(cd "$repo_root" && cd "$(git rev-parse --git-common-dir)" && pwd)"
printf '%s\n' "$(dirname "$common_dir")" > "$state_dir/source-repo"

# The commits in a deploy come from every session, so docs problems are
# reported and never stop it; a page that fails the format builds as a visible
# error page. Git hooks are unversioned, so every deploy syncs them.
"$repo_root/scripts/git-hooks/install.sh" || stamp "could not sync the git hooks"
docs_python="$(dirname "$common_dir")/.venv/bin/python"
last_revision="$(cat "$runtime/source-revision" 2>/dev/null || true)"
if check_off docs; then
  :
elif test -x "$docs_python" && test -n "$last_revision" && test "$last_revision" != "$revision" \
  && git -C "$repo_root" cat-file -e "$last_revision^{commit}" 2>/dev/null; then
  (cd "$repo_root" && "$docs_python" -B -m scripts.docs_site.check --base "$last_revision" --report-only) \
    || stamp "the docs check could not run; continuing"
else
  stamp "docs check skipped: no venv or no earlier deploy to compare with"
fi
# Commits since the last deploy without a recorded test run
# (scripts/testing/gate.py): those made in a worktree pass no hook. Reported only.
if check_off gate; then
  :
elif test -x "$docs_python" && test -n "$last_revision" \
  && git -C "$repo_root" cat-file -e "$last_revision^{commit}" 2>/dev/null; then
  (cd "$repo_root" && "$docs_python" -B -m scripts.testing.gate --unrecorded "$last_revision") \
    || stamp "the list of commits without a recorded test run could not be made; continuing"
fi
export OPENPROGRAM_DOCS_FORMAT=quarantine

stamp "building Web assets and wheel from ${revision:0:10}"
rm -rf "$repo_root/build"
# This checkout is built on every deploy: keep the bundler cache and the
# installed packages between them.
OPENPROGRAM_INCREMENTAL_ASSETS=1 "$repo_root/scripts/release/stage-release-assets.sh"
# The interaction scenarios and the bundle budget run against this build
# before anything is switched: a slower change stops the deploy here, and the
# running development instance stays on its last revision.
# A deploy that reuses the last export (only Python, docs or tests changed)
# and the same scenarios and budgets has nothing new to measure.
perf_inputs="$(cat "$repo_root/apps/web/.next/cache/.openprogram-export-inputs" 2>/dev/null || true)"
if test -n "$perf_inputs"; then
  perf_inputs="$perf_inputs $(git -C "$repo_root" ls-files -s scripts/testing/perf apps/web/tests/perf | shasum -a 256 | cut -d' ' -f1)"
fi
perf_passed="$repo_root/apps/web/.next/cache/.openprogram-perf-passed"
if check_off performance; then
  :
elif test -n "$perf_inputs" && test "$perf_inputs" = "$(cat "$perf_passed" 2>/dev/null)"; then
  stamp "scenario gate skipped: this export and its budgets already passed"
else
  stamp "running the scenario gate"
  test -x "$docs_python" || { printf 'the scenario gate needs %s\n' "$docs_python" >&2; exit 1; }
  rm -f "$perf_passed"
  (cd "$repo_root" && "$docs_python" -B -m scripts.testing.perf) || {
    printf 'scenario gate failed: the development instance was not switched (details above;\n' >&2
    printf 'a budget is raised only in apps/web/tests/perf/perf-budgets.json, with the reason;\n' >&2
    printf 'openprogram dev checks performance off deploys without this check)\n' >&2
    exit 1
  }
  if test -n "$perf_inputs"; then printf '%s\n' "$perf_inputs" > "$perf_passed"; fi
fi
"$uv_bin" build --wheel --out-dir "$work_dir" "$repo_root"
wheel="$(find "$work_dir" -maxdepth 1 -type f -name 'openprogram-*.whl' -print -quit)"
test -n "$wheel" || { printf 'OpenProgram wheel was not built\n' >&2; exit 1; }

stamp "wheel built"

# A full CPython inside the runtime, like the App's: the macOS helper below
# embeds its libpython, which a virtualenv does not carry. An older venv
# layout is replaced.
if test -f "$runtime/pyvenv.cfg"; then
  OPENPROGRAM_PROFILE=dev "$runtime/bin/python" -I -B -m openprogram worker stop >/dev/null 2>&1 || true
  rm -rf "$runtime"
fi
py="$(find "$runtime/python" -path '*/bin/python3.12' -type f 2>/dev/null | head -1 || true)"
if test -z "$py"; then
  "$uv_bin" python install 3.12 --install-dir "$runtime/python" --no-bin >/dev/null
  py="$(find "$runtime/python" -path '*/bin/python3.12' -type f | head -1)"
fi
test -x "$py" || { printf 'the development runtime has no Python\n' >&2; exit 1; }

# The same locked dependency set a release installs.
requirements="$work_dir/requirements.txt"
"$uv_bin" export --project "$repo_root" --frozen --no-dev \
  --extra all --no-emit-project --output-file "$requirements" >/dev/null
"$uv_bin" pip install --python "$py" --break-system-packages --require-hashes \
  --requirements "$requirements"
"$uv_bin" pip install --python "$py" --break-system-packages --no-deps --reinstall \
  "$wheel"
# Packages this runtime no longer ships; an earlier refresh may have installed them.
"$uv_bin" pip uninstall --python "$py" --break-system-packages \
  gui-agent-harness research-agent-harness claude-agent-sdk >/dev/null 2>&1 || true
# The embedded Tailscale sidecar behind "Open from anywhere".
"$py" -I "$repo_root/scripts/release/build-tailnet.py" --optional --install "$runtime"
stamp "runtime installed"

# The Web bundle's hidden source maps stay with this runtime only (a release
# carries none), so `openprogram --profile dev performance report` can name the
# source of a long frame. Chunks are named by content: maps of earlier deploys
# stay until they are 30 days old, as long as a week's log can refer to them.
if test -d "$repo_root/apps/web/out-maps"; then
  mkdir -p "$runtime/source-maps"
  cp -R "$repo_root/apps/web/out-maps/." "$runtime/source-maps/"
  find "$runtime/source-maps" -type f -mtime +30 -delete 2>/dev/null || true
fi

# The worker runs as its own named macOS application ("OpenProgram Dev"), so
# Screen Recording, Accessibility and other permissions are granted to it
# separately from the stable App's runtime. The manifest makes
# `openprogram worker` launch through that helper.
helper_name="OpenProgram Dev"
manifest_python="${py#"$runtime/"}"
worker_python="$manifest_python"
if test "$(uname -s)" = Darwin; then
  "$py" -I "$repo_root/scripts/release/build-macos-runtime-app.py" "$runtime" \
    --python "$py" --icon "$repo_root/apps/desktop/build/icon.icns" \
    --name "$helper_name" --identifier ai.openprogram.runtime.dev >/dev/null
  "$py" "$repo_root/scripts/release/local-macos-signing.py" prepare --identifier ai.openprogram.runtime.dev --app "$runtime/$helper_name.app" >/dev/null
  "$py" "$repo_root/scripts/release/local-macos-signing.py" sign --identifier ai.openprogram.runtime.dev --app "$runtime/$helper_name.app" >/dev/null
  worker_python="$helper_name.app/Contents/MacOS/$helper_name"
fi
"$py" -I - "$runtime/runtime-manifest.json" "$manifest_python" "$worker_python" <<'PYTHON'
import json, sys
with open(sys.argv[1], "w", encoding="utf-8") as stream:
    json.dump({"python": sys.argv[2], "worker_python": sys.argv[3]}, stream, indent=2)
PYTHON
mkdir -p "$runtime/bin"
ln -sf "../$manifest_python" "$runtime/bin/python"

# Install the development App ("OpenProgram Dev") before installing the launchd
# worker so launchd wraps the worker in /Applications/OpenProgram Dev.app
# (single TCC identity ai.openprogram.desktop.dev).
if test "$(uname -s)" = Darwin; then
  "$repo_root/scripts/local-instances/install-dev-app.sh"
fi

dev() {
  OPENPROGRAM_PROFILE=dev "$py" -I -B -m openprogram "$@"
}
dev ports --port "$port" >/dev/null

# A login service, so the development instance comes back after a reboot or
# a crash; `worker install` also restarts it on the new code.
stamp "restarting the dev worker"
if test "$(uname -s)" = Darwin || test "$(uname -s)" = Linux; then
  dev worker install
else
  dev worker stop >/dev/null 2>&1 || true
  dev worker start
fi
deadline=$((SECONDS + 300))
until curl -fsS --connect-timeout 1 --max-time 2 "http://127.0.0.1:$port/healthz" >/dev/null 2>&1; do
  if test "$SECONDS" -ge "$deadline"; then
    printf 'dev worker did not become healthy on port %s; logs: %s/worker.log\n' "$port" "$state_dir" >&2
    exit 1
  fi
  sleep 0.5
done

printf '%s\n' "$revision" > "$runtime/source-revision"
printf 'refreshed the development instance (http://127.0.0.1:%s) from %s\n' "$port" "$revision"
