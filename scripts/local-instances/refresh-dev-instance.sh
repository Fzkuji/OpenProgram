#!/usr/bin/env bash
set -euo pipefail

# Build this checkout into the development instance: a runtime under
# ~/.openprogram-dev/runtime, served by the `dev` profile's worker on port
# 18200, and on macOS the "OpenProgram Dev" App over it
# (scripts/local-instances/install-dev-app.sh). The stable App is the official
# release with its own updater; its App, runtime, worker and data are never
# touched, so this is safe to run from a conversation in the stable App.
# See openprogram/operations/worker/dev_instance.py for how the two instances relate.
#
# Each deploy that changes a file is installed as a release of its own beside
# the one that runs (openprogram/host/_platform/dev_releases.py), and
# openprogram/operations/self_update/control/dev_release.py then restarts only what differs:
# nothing for pages and documentation, the Worker for Python code, the App for
# its shell.

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
state_dir="$HOME/.openprogram-dev"
runtime="$state_dir/runtime"
port=18200
uv_bin="${OPENPROGRAM_UV_BIN:-$(command -v uv || true)}"

stamp() {
  printf '[dev refresh %s] %s\n' "$(date '+%H:%M:%S')" "$*"
}

# The time each phase took, for the last line and ~/.openprogram-dev/deploy.json.
phase_name=""
phase() {
  if test -n "$phase_name"; then
    printf '%s\t%s\n' "$phase_name" "$((SECONDS - phase_began))" >> "$work_dir/phases"
  fi
  phase_name="$1"
  phase_began=$SECONDS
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
# `openprogram dev deploy` takes the lock before it checks the commit out and
# leaves it to this script (operations/worker/dev_instance.py).
mkdir -p "$state_dir"
lock_dir="$state_dir/.refresh.lock"
name_lock() { printf '%s\n' "$$" > "$lock_dir/pid.new" && mv -f "$lock_dir/pid.new" "$lock_dir/pid"; }
if test -z "${OPENPROGRAM_DEPLOY_LOCK_PID:-}" \
  || test "$OPENPROGRAM_DEPLOY_LOCK_PID" != "$(cat "$lock_dir/pid" 2>/dev/null)"; then
  unnamed=0
  until mkdir "$lock_dir" 2>/dev/null; do
    holder="$(cat "$lock_dir/pid" 2>/dev/null || true)"
    if test -z "$holder" && test "$unnamed" -lt 5; then
      unnamed=$((unnamed + 1)) # Its owner is about to write its PID, or ended before it did.
    elif test -z "$holder" || ! kill -0 "$holder" 2>/dev/null; then
      rm -rf "$lock_dir"
      unnamed=0
      continue
    fi
    sleep 1
  done
fi
name_lock
unset OPENPROGRAM_DEPLOY_LOCK_PID
work_dir="$(mktemp -d "${TMPDIR:-/tmp}/openprogram-dev-wheel.XXXXXX")"
# While the switch runs the lock names that process (dev_release.py), and it
# goes on when only this script is ended: the lock is then not this one's.
let_go() {
  rm -rf "$work_dir"
  if test "$(cat "$lock_dir/pid" 2>/dev/null)" = "$$"; then rm -rf "$lock_dir"; fi
}
trap let_go EXIT

# Remember the source checkout (not this worktree) for `openprogram dev`.
common_dir="$(cd "$repo_root" && cd "$(git rev-parse --git-common-dir)" && pwd)"
printf '%s\n' "$(dirname "$common_dir")" > "$state_dir/source-repo"

phase checks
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

# A full CPython inside the runtime, like the App's: the macOS helper below
# embeds its libpython, which a virtualenv does not carry. An older venv
# layout is replaced. The packages go into copies of this one, the releases.
if test -f "$runtime/pyvenv.cfg"; then
  OPENPROGRAM_PROFILE=dev "$runtime/bin/python" -I -B -m openprogram worker stop >/dev/null 2>&1 || true
  rm -rf "$runtime"
fi
# It is the release's Python, so that what is measured here is what users run.
python_pin="$(sed -n 's/^  "python": "\(.*\)",*$/\1/p' "$repo_root/scripts/release/product-runtime.json")"
python_in() { find "$runtime/python" -path "$1" -type f 2>/dev/null | sort -V | tail -1 || true; }
pinned_python="*/cpython-$python_pin-*/bin/python${python_pin%.*}"
py="$(python_in "$pinned_python")"
if test -z "$py"; then
  # An older uv does not know the newest Python; the one installed serves until then.
  "$uv_bin" python install "$python_pin" --install-dir "$runtime/python" --no-bin >/dev/null ||
    stamp "$("$uv_bin" --version) cannot install Python $python_pin; the uv in scripts/release/product-runtime.json can"
  py="$(python_in "$pinned_python")"
  any_python="*/bin/python${python_pin%.*}"
  test -n "$py" || py="$(python_in "$any_python")"
  if test -z "$py"; then
    "$uv_bin" python install "${python_pin%.*}" --install-dir "$runtime/python" --no-bin >/dev/null
    py="$(python_in "$any_python")"
  fi
fi
test -x "$py" || { printf 'the development runtime has no Python\n' >&2; exit 1; }
# Whether or not this deploy signs anything. With nothing left over it starts no program.
if test "$(uname -s)" = Darwin; then
  "$py" -I -B "$repo_root/scripts/release/local-macos-signing.py" clear \
    || stamp "a killed signing left its keychain on the keychain search list, and it could not be removed; continuing"
fi
# Before a release is staged there is none to import this from.
dev_release() {
  "$py" -I -B "$repo_root/scripts/local-instances/dev-release.py" "$@"
}

# What the release is built from, part by part. Two deploys with the same
# values install the same files, so the second builds and restarts nothing.
# A checkout with changes Git does not hold has none and is always built.
digest() { shasum -a 256 | cut -d' ' -f1; }
tracked() {
  test -z "$(git -C "$repo_root" status --porcelain --untracked-files=all 2>/dev/null || echo unknown)" || return 0
  { printf '%s\n' "$1"; git -C "$repo_root" ls-files -s -- "${@:2}"; } | digest
}
# Everything but what no installed file comes from.
node_version="$(node --version 2>/dev/null || true)"
not_installed=(':(exclude,glob)*.md' \
  ':(exclude)tests' ':(exclude)examples' ':(exclude)website' ':(exclude)translations' ':(exclude).github' ':(exclude).claude' \
  ':(exclude,glob)apps/*/tests/**' ':(exclude)apps/desktop' ':(exclude)apps/mobile' ':(exclude)apps/tailnet' \
  ':(exclude)scripts/benchmarks' ':(exclude)scripts/checks' ':(exclude)scripts/git-hooks' ':(exclude)scripts/local-instances' \
  ':(exclude)scripts/maintenance' ':(exclude)scripts/publishing' ':(exclude)scripts/testing')
package_inputs="$(tracked "$node_version" "$repo_root" "${not_installed[@]}")"
# The same without the exported pages and documentation, which the wheel only
# carries. The Web files among them are those the terminal UI is built from.
terminal_inputs="$(tracked "$node_version" apps/web/lib/keybindings apps/web/lib/vim apps/web/lib/chat/transcript apps/web/lib/chat/compare apps/web/lib/chat/rewind apps/web/lib/chat/send apps/web/lib/computer-use apps/web/lib/execution-stream/types.ts apps/web/lib/files/project-snapshots.ts apps/web/lib/format-utils apps/web/lib/git apps/web/lib/i18n/format.ts apps/web/lib/interface-view apps/web/lib/machines/machine-form.ts apps/web/lib/models/auto-model.ts apps/web/lib/net/ws/wire.generated.ts apps/web/lib/projects/duplicate-names.ts apps/web/lib/session-store/conversation-state.ts apps/web/components/chat/messages/execution apps/web/components/mcp/mcp-words.ts apps/web/components/scheduler/event-task-model.ts apps/web/components/scheduler/event-words.ts apps/web/components/solar-icons/bodies.ts apps/web/package.json apps/web/tsconfig.json)"
code_inputs="$(tracked "$terminal_inputs" "$repo_root" "${not_installed[@]}" ':(exclude)docs' ':(exclude)apps/web')"
sidecar_inputs="$(tracked "$(go version 2>/dev/null || echo none)" apps/tailnet scripts/release/build-tailnet.py)"
helper_inputs=none
if test "$(uname -s)" = Darwin; then
  helper_inputs="$(tracked "${py#"$runtime/"}" scripts/release/mac-runtime-main.c scripts/release/build-macos-runtime-app.py \
    scripts/release/local-macos-signing.py openprogram/operations/self_update/delivery/local_signing.py \
    openprogram/operations/self_update/delivery/signing_keychain.py \
    openprogram/host/system_access openprogram/programs/tools/computer_use/computer_use/desktop/macos/locked_use \
    apps/desktop/build/icon.icns)"
fi
# The same locked dependency set a release installs.
requirements="$work_dir/requirements.txt"
"$uv_bin" export --project "$repo_root" --frozen --no-dev \
  --extra all --no-emit-project --output-file "$requirements" >/dev/null
# The comments name this run's folder.
dependencies="$({ printf '%s\n' "${py#"$runtime/"}"; grep -v '^ *#' "$requirements"; } | digest)"

# The interpreter of the release to serve: the one in use, or a new one.
release_py="$(dev_release reuse --runtime "$runtime" --package "$package_inputs" --dependencies "$dependencies" \
  --sidecar "$sidecar_inputs" --helper "$helper_inputs")"
if test -n "$release_py"; then
  stamp "nothing that is installed changed; the installed release stays"
else
  phase "Web, docs"
  stamp "building Web assets from ${revision:0:10}"
  rm -rf "$repo_root/build"
  # This checkout is built on every deploy: keep the bundler cache and the
  # installed packages between them.
  OPENPROGRAM_INCREMENTAL_ASSETS=1 "$repo_root/scripts/release/stage-release-assets.sh"
  # The offline Harness checks run both clients, whose locked toolchain staging
  # has just installed. They pass once for the same code and tests.
  phase "behaviour check"
  harness_inputs="$(tracked "$(node --version 2>/dev/null || true)" openprogram tests scripts apps/cli apps/web \
    package.json package-lock.json pyproject.toml uv.lock)"
  harness_passed="$repo_root/apps/web/.next/cache/.openprogram-harness-passed"
  if check_off harness; then
    :
  elif test -n "$harness_inputs" && test "$harness_inputs" = "$(cat "$harness_passed" 2>/dev/null)"; then
    stamp "Harness checks skipped: this code and these tests already passed"
    printf '%s\n' "$revision" > "$harness_passed.revision"
  elif test -s "$harness_passed.revision" && test -x "$docs_python" \
    && (cd "$repo_root" && "$docs_python" -B -m scripts.testing.gate --all-recorded "$(cat "$harness_passed.revision")"); then
    # The gate runs the same tests for what each commit changed.
    stamp "Harness checks skipped: every commit since they last passed went through the gate"
    printf '%s\n' "$revision" > "$harness_passed.revision"
  else
    stamp "running the offline Harness checks"
    test -x "$docs_python" || { printf 'the Harness checks need %s\n' "$docs_python" >&2; exit 1; }
    rm -f "$harness_passed"
    (cd "$repo_root" && "$docs_python" -B -m scripts.testing.harness) || {
      printf 'Harness checks failed: the development instance was not switched (details above;\n' >&2
      printf 'openprogram dev checks harness off deploys without this check)\n' >&2
      exit 1
    }
    if test -n "$harness_inputs"; then printf '%s\n' "$harness_inputs" > "$harness_passed"; fi
    printf '%s\n' "$revision" > "$harness_passed.revision"
  fi
  # The interaction scenarios and the bundle budget run against this build
  # before anything is switched: a slower change stops the deploy here, and the
  # running development instance stays on its last revision.
  # A deploy that reuses the last export (only Python, docs or tests changed)
  # and the same scenarios and budgets has nothing new to measure.
  phase "speed check"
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
  # Only pages or documentation differ: they are put into a copy of the release
  # in use, whose packages were built from the same files.
  installed="$(dev_release reuse --runtime "$runtime" --code "$code_inputs" --dependencies "$dependencies")"
  if test -n "$installed"; then
    phase install
    stamp "only pages changed; the packages stay as they are installed"
    release_py="$(dev_release stage --runtime "$runtime" --python "$py" --revision "$revision" \
      --pages "$repo_root/openprogram/interfaces/server/_frontend")"
  else
    phase wheel
    "$uv_bin" build --wheel --out-dir "$work_dir" "$repo_root"
    wheel="$(find "$work_dir" -maxdepth 1 -type f -name 'openprogram-*.whl' -print -quit)"
    test -n "$wheel" || { printf 'OpenProgram wheel was not built\n' >&2; exit 1; }

    stamp "wheel built"

    # Into a copy of the release that runs, never over it: a serving Worker imports
    # modules when it first needs them, from the files it was started with.
    phase install
    release_py="$(dev_release stage --runtime "$runtime" --python "$py")"
    "$uv_bin" pip install --python "$release_py" --break-system-packages --require-hashes \
      --requirements "$requirements"
    # Without the cache: uv would keep every deploy's wheel there, unpacked, for good.
    "$uv_bin" pip install --python "$release_py" --break-system-packages --no-deps --reinstall --no-cache \
      "$wheel"
    # Packages this runtime no longer ships; an earlier refresh may have installed them.
    "$uv_bin" pip uninstall --python "$release_py" --break-system-packages \
      gui-agent-harness research-agent-harness claude-agent-sdk >/dev/null 2>&1 || true
  fi
  "$release_py" -I -B -m openprogram.operations.self_update.control.dev_release finish --runtime "$runtime" --revision "$revision" \
    --package "$package_inputs" --dependencies "$dependencies" --sidecar "$sidecar_inputs" --helper "$helper_inputs" \
    --code "$code_inputs"

  # The Web bundle's hidden source maps stay with this runtime only (a release
  # carries none), so `openprogram --profile dev performance report` can name the
  # source of a long frame. The build decides how long a map stays
  # (apps/web/scripts/runtime/move-source-maps.mjs); the copy keeps its time and,
  # on APFS, shares its blocks. What another checkout's build left here goes
  # when it is as old.
  maps="$repo_root/apps/web/out-maps"
  if test -d "$maps"; then
    mkdir -p "$runtime/source-maps"
    cp -Rpc "$maps/." "$runtime/source-maps/" 2>/dev/null || cp -Rp "$maps/." "$runtime/source-maps/"
    (cd "$runtime/source-maps" && find . -type f -mtime +8 -print) | while IFS= read -r map; do
      test -e "$maps/$map" || rm -f "$runtime/source-maps/$map"
    done
  fi
  stamp "runtime installed"
fi
# The first release on this machine: the helper below follows this link.
mkdir -p "$runtime/bin"
test -e "$runtime/bin/python" || ln -sfn "..${release_py#"$runtime"}" "$runtime/bin/python"

# What a part was built from and what was installed of it: it is built again
# when either differs, as after a deploy of a commit from before this record.
built() { printf '%s %s\n' "$1" "$(digest < "$2")"; }
is_built() { test -n "$2" && test -f "$3" && test "$(built "$2" "$3")" = "$(cat "$runtime/$1-inputs" 2>/dev/null)"; }

phase "sidecar, helper"
# The embedded Tailscale sidecar behind "Open from anywhere".
sidecar="$runtime/bin/openprogram-tailnet"
if ! is_built sidecar "$sidecar_inputs" "$sidecar"; then
  "$release_py" -I "$repo_root/scripts/release/build-tailnet.py" --optional --install "$runtime"
  if test -f "$sidecar"; then built "$sidecar_inputs" "$sidecar" > "$runtime/sidecar-inputs"; fi
fi
# The worker runs as its own named macOS application ("OpenProgram Dev"), so
# Screen Recording, Accessibility and other permissions are granted to it
# separately from the stable App's runtime. The manifest makes
# `openprogram worker` launch through that helper, which takes its Python from
# the release bin/python names at each start. Its path, name and identifier
# never change, and it is signed again only when it was built again.
worker_python=""
if test "$(uname -s)" = Darwin; then
  helper_name="OpenProgram Dev"
  worker_python="$helper_name.app/Contents/MacOS/$helper_name"
  if ! is_built helper "$helper_inputs" "$runtime/$worker_python"; then
    "$release_py" -I "$repo_root/scripts/release/build-macos-runtime-app.py" "$runtime" \
      --python "$py" --follow "$runtime/bin/python" --icon "$repo_root/apps/desktop/build/icon.icns" \
      --name "$helper_name" --identifier ai.openprogram.runtime.dev >/dev/null
    "$release_py" "$repo_root/scripts/release/local-macos-signing.py" prepare --identifier ai.openprogram.runtime.dev --app "$runtime/$helper_name.app" >/dev/null
    "$release_py" "$repo_root/scripts/release/local-macos-signing.py" sign --identifier ai.openprogram.runtime.dev --app "$runtime/$helper_name.app" >/dev/null
    built "$helper_inputs" "$runtime/$worker_python" > "$runtime/helper-inputs"
  fi
fi

# The development App ("OpenProgram Dev"): built and signed beside the
# installed one, and only when its shell changed.
app_script=()
if test "$(uname -s)" = Darwin; then
  phase "App build"
  stamp "putting the App together"
  "$repo_root/scripts/local-instances/install-dev-app.sh" prepare
  app_script=(--app-script "$repo_root/scripts/local-instances/install-dev-app.sh")
fi
phase ""

# How the version that ends now did beside the days before it. It has no use
# after the deploy yet; ask again later with `openprogram --profile dev
# performance report`. Only reported: the times depend on what else ran.
OPENPROGRAM_PROFILE=dev "$release_py" -I -B -m openprogram performance report --since-deploy ||
  stamp "the performance log could not be compared"

# Compare with what the Worker loaded and restart what differs. The App is
# replaced before the Worker starts, so launchd wraps the Worker in
# /Applications/OpenProgram Dev.app (single TCC identity
# ai.openprogram.desktop.dev), and opened again once the Worker serves: it then
# finds a Worker and starts none. The last line says what restarted and why.
release="${release_py#"$runtime/releases/"}"
OPENPROGRAM_PROFILE=dev "$release_py" -I -B -m openprogram.operations.self_update.control.dev_release apply --runtime "$runtime" \
  --release "${release%%/*}" --revision "$revision" --port "$port" --worker-python "$worker_python" \
  --lock "$lock_dir" --phases "$work_dir/phases" ${app_script[@]+"${app_script[@]}"}
