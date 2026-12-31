#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
web_dir="$repo_root/apps/web"
source_dir="$web_dir/out"
next_build_dir="$web_dir/.next"
target_dir="$repo_root/openprogram/interfaces/server/_frontend"
docs_source_dir="$repo_root/docs/_site"
docs_target_dir="$target_dir/docs"

# --node-modules DIR is a local build from a verified toolchain: node_modules
# is cloned from DIR (never linked), `npm ci` is skipped, and the docs build
# uses OPENPROGRAM_DOCS_PYTHON, whose environment already has the dependencies.
node_modules_source=""
if test "${1:-}" = --node-modules; then
  node_modules_source="$2"
  test -d "$node_modules_source/node_modules" || {
    printf 'toolchain has no node_modules: %s\n' "$node_modules_source" >&2
    exit 1
  }
  shift 2
fi

clone_tree() {
  if test "$(uname -s)" = Darwin; then
    cp -c -R -p "$1" "$2" 2>/dev/null || { rm -rf "$2"; cp -R -p "$1" "$2"; }
  else
    cp --reflink=auto -R -p "$1" "$2"
  fi
}

# OPENPROGRAM_INCREMENTAL_ASSETS=1 is for a checkout that is built again and
# again (a fast local update): the bundler's own cache is kept, which
# tracks every file a page was built from, and the packages are installed
# again only when a manifest or the lockfile changed. A release build sets
# nothing and starts from nothing.
incremental="${OPENPROGRAM_INCREMENTAL_ASSETS:-}"
dependency_stamp() {
  (cd "$repo_root" && cat package.json package-lock.json apps/*/package.json | shasum -a 256 | cut -d' ' -f1)
}
# What a part can be built from: every tracked file but those the pattern
# leaves out, the named ones in any case, and the Node that builds it. Empty
# when the checkout has changes Git does not hold, and the part is then built.
inputs_stamp() {
  (
    cd "$repo_root"
    test -z "$(git status --porcelain --untracked-files=all 2>/dev/null || echo unknown)" || exit 0
    { node --version; git ls-tree -r HEAD | grep -v -E "$1"; git ls-tree -r HEAD -- "${@:2}"; } |
      shasum -a 256 | cut -d' ' -f1
  )
}
never_built='	(tests|examples|website|translations|\.github|\.claude)/|	[^/]*\.md$|	apps/(desktop|mobile|tailnet)/|	scripts/(benchmarks|checks|docs_site|git-hooks|local-instances|maintenance|publishing|testing)/'
# The Web reads two tables of the Python package and nothing else outside its folder.
web_inputs_stamp() {
  inputs_stamp "\.py\$|	(docs|openprogram|apps/cli|apps/web/tests)/|$never_built" \
    openprogram/programs/_host/framework/interface_commands.json openprogram/state/user/keybinding_actions.json
}
# The terminal UI is built from a few source files of the Web; esbuild reads
# the settings beside them.
cli_inputs_stamp() {
  inputs_stamp "\.py\$|	(docs|openprogram|apps/cli/tests|apps/web)/|$never_built" \
    apps/web/lib/keybindings apps/web/lib/vim apps/web/lib/chat/transcript apps/web/lib/chat/compare apps/web/lib/chat/rewind apps/web/lib/chat/send apps/web/lib/channels/channel-brands.ts apps/web/lib/computer-use apps/web/lib/execution-stream/types.ts apps/web/lib/files/project-snapshots.ts apps/web/lib/format-utils apps/web/lib/git apps/web/lib/i18n/format.ts apps/web/lib/interface-view apps/web/lib/machines/machine-form.ts apps/web/lib/models/auto-model.ts apps/web/lib/net/ws/wire.generated.ts apps/web/lib/projects/duplicate-names.ts apps/web/lib/session-store/conversation-state.ts apps/web/components/chat/messages/execution apps/web/components/mcp/mcp-words.ts apps/web/components/scheduler/event-task-model.ts apps/web/components/scheduler/event-words.ts apps/web/components/solar-icons/bodies.ts apps/web/package.json apps/web/tsconfig.json \
    openprogram/programs/_host/framework/interface_commands.json openprogram/state/user/keybinding_actions.json
}
# The reference pages are generated from the Python package, and the site has the App's icon.
docs_inputs_stamp() {
  inputs_stamp "	apps/|$never_built" scripts/docs_site apps/web/app/favicon.ico
}
web_stamp_file="$next_build_dir/cache/.openprogram-export-inputs"
cli_stamp_file="$next_build_dir/cache/.openprogram-cli-inputs"
docs_stamp_file="$next_build_dir/cache/.openprogram-docs-inputs"

command -v npm >/dev/null 2>&1 || {
  printf 'npm is required to stage release Web assets\n' >&2
  exit 1
}

# Office is installed separately after user consent; exclude stale staged modules.
rm -rf "$web_dir/public/document-assets/office"

(
  cd "$repo_root"
  unset npm_config_workspace npm_config_workspaces
  if test -n "$node_modules_source"; then
    (cd "$node_modules_source" && find . -type d -name node_modules -prune -print) |
      while IFS= read -r relative; do
        target="$repo_root/$relative"
        rm -rf "$target"
        mkdir -p "$(dirname "$target")"
        clone_tree "$node_modules_source/$relative" "$target"
      done
  elif test -n "$incremental" && test -d node_modules \
    && test "$(dependency_stamp)" = "$(cat node_modules/.openprogram-installed 2>/dev/null)"; then
    printf 'node_modules matches the lockfile; not installed again\n'
  else
    "$repo_root/scripts/release/install-node-dependencies.sh"
    if test -n "$incremental"; then
      dependency_stamp > node_modules/.openprogram-installed
    fi
  fi
  web_stamp=""
  if test -n "$incremental"; then
    web_stamp="$(web_inputs_stamp)"
  fi
  if test -n "$web_stamp" && test -f "$source_dir/index.html" \
    && test "$web_stamp" = "$(cat "$web_stamp_file" 2>/dev/null)"; then
    printf 'nothing the Web export is built from changed; the last export is staged\n'
  else
    rm -f "$web_stamp_file"
    rm -rf "$source_dir"
    if test -n "$incremental" && test -d "$next_build_dir/cache"; then
      find "$next_build_dir" -mindepth 1 -maxdepth 1 ! -name cache -exec rm -rf {} +
    else
      rm -rf "$next_build_dir"
    fi
    # V8's default heap is a quarter of the RAM; keep the type check clear of it on a 7 GB machine.
    NODE_OPTIONS="--max-old-space-size=4096 ${NODE_OPTIONS:-}" NEXT_IGNORE_INCORRECT_LOCKFILE=1 npm run build --workspace apps/web
    if test -n "$web_stamp" && test -d "$next_build_dir/cache"; then
      printf '%s\n' "$web_stamp" > "$web_stamp_file"
    fi
  fi
  cli_stamp=""
  if test -n "$incremental"; then
    cli_stamp="$(cli_inputs_stamp)"
  fi
  if test -n "$cli_stamp" && test -f apps/cli/dist/index-standalone.cjs \
    && test -f openprogram/interfaces/cli/dist/index.mjs \
    && test "$cli_stamp" = "$(cat "$cli_stamp_file" 2>/dev/null)"; then
    printf 'nothing the terminal UI is built from changed; the last build is staged\n'
  else
    rm -f "$cli_stamp_file"
    npm run build:standalone --workspace apps/cli
    npm run build:release --workspace apps/cli
    if test -n "$cli_stamp"; then
      mkdir -p "$(dirname "$cli_stamp_file")"
      printf '%s\n' "$cli_stamp" > "$cli_stamp_file"
    fi
  fi
)

test -f "$source_dir/index.html" || {
  printf 'Next.js export did not produce %s/index.html\n' "$source_dir" >&2
  exit 1
}
test -f "$repo_root/apps/cli/dist/index-standalone.cjs" || {
  printf 'CLI build did not produce apps/cli/dist/index-standalone.cjs\n' >&2
  exit 1
}

docs_stamp=""
if test -n "$incremental"; then
  docs_stamp="$(docs_inputs_stamp)"
fi
if test -n "$docs_stamp" && test -f "$docs_source_dir/index.html" \
  && test "$docs_stamp" = "$(cat "$docs_stamp_file" 2>/dev/null)"; then
  printf 'nothing the documentation is built from changed; the last site is staged\n'
elif test -n "$node_modules_source"; then
  test -n "${OPENPROGRAM_DOCS_PYTHON:-}" || {
    printf -- '--node-modules needs OPENPROGRAM_DOCS_PYTHON\n' >&2
    exit 1
  }
  (cd "$repo_root" && "$OPENPROGRAM_DOCS_PYTHON" -m scripts.docs_site.build)
else
  uv_bin="$(command -v uv || true)"
  test -n "$uv_bin" || {
    printf 'uv is required to stage release documentation\n' >&2
    exit 1
  }
  rm -f "$docs_stamp_file"
  (
    cd "$repo_root"
    # torch 2.2.2 Intel wheels are cp311/cp312 only; hosted runners default to 3.13+.
    "$uv_bin" run --isolated --locked --python 3.12 \
      --with markdown-it-py --with mdit-py-plugins --with pygments \
      python -m scripts.docs_site.build
  )
  if test -n "$docs_stamp"; then
    mkdir -p "$(dirname "$docs_stamp_file")"
    printf '%s\n' "$docs_stamp" > "$docs_stamp_file"
  fi
fi
test -f "$docs_source_dir/index.html" || {
  printf 'Docs build did not produce %s/index.html\n' "$docs_source_dir" >&2
  exit 1
}

rm -rf "$target_dir"
mkdir -p "$target_dir"
cp -R "$source_dir/." "$target_dir/"
mkdir -p "$docs_target_dir"
cp -R "$docs_source_dir/." "$docs_target_dir/"
# The design pages (66 MB) and the media only the public site and the README
# show (about 60 MB) stay out of the App; a link to a design page goes to the
# public site.
python3 "$repo_root/scripts/release/prune-bundled-docs.py" "$docs_target_dir"
if test -n "$node_modules_source"; then
  # A version carries its terminal UI inside the bundle it is staged with.
  mkdir -p "$target_dir/tui"
  cp "$repo_root/apps/cli/dist/index-standalone.cjs" "$target_dir/tui/index.cjs"
fi
python3 - "$target_dir/chat.html" <<'PY'
import re
import sys
from pathlib import Path

path = Path(sys.argv[1])
if not path.is_file():
    raise SystemExit(f"staged chat.html is missing: {path}")
html = path.read_text(encoding="utf-8")
if 'aria-label="Authenticating"' in html:
    raise SystemExit(f"staged chat.html still ships Authenticating: {path}")
start = html.lower().find("<body")
body = html[start:] if start >= 0 else html
match = re.search(r"<script[\s>]", body, flags=re.I)
paint = body[: match.start()] if match else body
if 'id="sidebar"' not in paint:
    raise SystemExit(f"staged chat.html first-paint lacks id=\"sidebar\": {path}")
PY
printf 'staged release Web and docs assets in %s\n' "$target_dir"
