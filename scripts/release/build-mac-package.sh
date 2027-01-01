#!/usr/bin/env bash
# Make the Apple silicon command-line package of a tagged release on this Mac.
#
# GitHub often has no free Apple silicon machine, so publish-github.sh --tag
# starts this beside the Release workflow: it builds the tag's own code,
# installs the package as a user would, runs one tool call through it, and puts
# it on the tag's draft release. The workflow's publish job takes it from there
# (take-mac-package.py). Everything it made is removed when it ends, and what a
# killed run left is removed by the next one; only the package managers' own
# caches stay. The log is ~/.openprogram-release/mac-package-<tag>.log.
#
# After the release is public it still adds the package when the release has
# none or only half of one, and announce-when-built.sh then runs the publish
# job once more; a complete published package is never replaced.
#
# Usage: scripts/release/build-mac-package.sh vX.Y.Z [--no-upload]
set -euo pipefail

usage="usage: build-mac-package.sh vX.Y.Z [--no-upload]"
tag="${1:?$usage}"
upload=1
case "${2:-}" in
  "") ;;
  --no-upload) upload=0 ;;
  *) printf '%s\n' "$usage" >&2; exit 2 ;;
esac
repository="Fzkuji/OpenProgram"
version="${tag#v}"
name="OpenProgram-$version-runtime-macos-arm64.tar.gz"
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
repo_common_dir="$(git -C "$root" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || printf '%s/.git' "$root")"
python="${OPENPROGRAM_DOCS_PYTHON:-$(dirname "$repo_common_dir")/.venv/bin/python}"
test -x "$python" || python="$(command -v python3 || true)"
temporary="${TMPDIR:-/tmp}"
temporary="${temporary%/}"
work=""

notify() {
  local en="$1" zh="$2" key="$3"
  printf '%s %s\n' "$(date '+%F %T')" "$zh" >&2
  local helper="${OPENPROGRAM_RELEASE_NOTIFY:-$root/scripts/release/notify-release.py}"
  test -f "$helper" && test -n "$python" && test -x "$python" || return 0
  (cd "$root" && "$python" -B "$helper" \
    --title "OpenProgram $tag" \
    --body "$en" \
    --body-zh "$zh" \
    --kind failures \
    --key "$key") || true
}

unregister_macos_bundles() {
  local lsregister="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
  test "$(uname -s)" = Darwin && test -x "$lsregister" && test -d "$1" || return 0
  find "$1" -depth -type d -name '*.app' -exec "$lsregister" -u {} \; >/dev/null 2>&1 || true
}

remove_work() {
  git -C "$root" worktree remove --force "$1/source" >/dev/null 2>&1 || true
  chmod -R u+w "$1" 2>/dev/null || true  # A read-only folder would keep its files.
  unregister_macos_bundles "$1"
  rm -rf "$1"
}
finish() {
  local status=$?
  trap - EXIT
  test -z "$work" || remove_work "$work"
  if test "$status" -ne 0 && test "$upload" -eq 1; then
    notify \
      "The Apple silicon CLI package build failed; see ~/.openprogram-release/mac-package-$tag.log" \
      "Apple 芯片命令行安装包没有做成，见 ~/.openprogram-release/mac-package-$tag.log" \
      "release:mac-package:$tag:failed:$$"
  fi
  exit "$status"
}
trap finish EXIT
trap 'exit 1' HUP INT TERM

test "$(uname -s)-$(uname -m)" = Darwin-arm64 || {
  printf 'the Apple silicon package is made on an Apple silicon Mac\n' >&2
  exit 1
}
commit="$(git -C "$root" rev-parse --verify --quiet "refs/tags/$tag^{commit}")" || {
  printf 'there is no tag %s here\n' "$tag" >&2
  exit 1
}
# The package carries this machine's Node, so it is the one the workflow uses.
case "$(node --version 2>/dev/null || true)" in
  v22.*) ;;
  *) printf 'the package carries Node 22, and `node` here is not that\n' >&2; exit 1 ;;
esac

# Each run's folder names its process, so a run that was killed is recognised.
for left in "$temporary"/openprogram-mac-package.*; do
  test -d "$left" || continue
  owner="${left##*/openprogram-mac-package.}"
  owner="${owner%%.*}"
  case "$owner" in "" | *[!0-9]*) continue ;; esac
  kill -0 "$owner" 2>/dev/null || remove_work "$left"
done
free_gb="$(df -g "$temporary" | awk 'NR == 2 { print $4 }')"
test "$free_gb" -ge 8 || {
  printf 'making the package needs 8 GB of free disk; %s GB are free\n' "$free_gb" >&2
  exit 1
}

# "draft" or "public", and " complete" after it when the release has the whole
# package: archive and checksum, neither left by an upload that broke off.
release_state() {
  gh release view "$tag" -R "$repository" --json isDraft,assets \
    --jq "(if .isDraft then \"draft\" else \"public\" end) + (if ([\"$name\", \"$name.sha256\"]
      - [.assets[] | select(.state == \"uploaded\") | .name]) == [] then \" complete\" else \"\" end)"
}
refuse_complete() {
  test "$1" != "public complete" || {
    printf '%s is public with its Apple silicon package; a published file is not replaced\n' "$tag" >&2
    exit 1
  }
}
upload_file() {
  local attempt
  for attempt in 1 2 3; do
    refuse_complete "$(release_state)"  # The release may have become public meanwhile.
    gh release upload "$tag" -R "$repository" "$1" --clobber && return 0
    test "$attempt" -eq 3 || sleep "${OPENPROGRAM_UPLOAD_RETRY_SECONDS:-20}"
  done
  return 1
}
if test "$upload" -eq 1; then
  if test -z "${GH_TOKEN:-}"; then  # The account publish-github.sh publishes as.
    GH_TOKEN="$(gh auth token --hostname github.com --user FuzzyKuji)"
    export GH_TOKEN
  fi
  # The draft is made now, long before the publish job looks for one, so the
  # two never both make a release of this tag.
  if ! state="$(release_state 2>/dev/null)"; then
    gh release create "$tag" -R "$repository" --draft --verify-tag --title "OpenProgram $version Release" \
      --notes "The Release workflow writes these notes when it publishes."
    state=draft
  fi
  refuse_complete "$state"
fi

work="$(mktemp -d "$temporary/openprogram-mac-package.$$.XXXXXX")"
git -C "$root" -c core.hooksPath=/dev/null worktree add --quiet --detach "$work/source" "$commit"
source="$work/source"
uv_pin="$(sed -n 's/^  "uv": "\(.*\)",*$/\1/p' "$source/scripts/release/product-runtime.json")"
uv pip install --quiet --python python3 --target "$work/uv" --no-deps --only-binary :all: "uv==$uv_pin"

# The build and the trial see a home and a temporary folder of their own, never
# the owner's. The caches are read before HOME moves.
mkdir -p "$work/home" "$work/packages" "$work/tmp"
npm_cache="$(npm config get cache)"
go_cache="$(go env GOCACHE)"
go_modules="$(go env GOMODCACHE)"
uv_cache="$(uv cache dir)"
archive="$work/packages/$name"
(
  unset GH_TOKEN GITHUB_TOKEN VIRTUAL_ENV PYTHONPATH
  export HOME="$work/home" TMPDIR="$work/tmp" PATH="$work/uv/bin:$PATH"
  export GIT_CONFIG_NOSYSTEM=1 GIT_TERMINAL_PROMPT=0  # No credential helper: everything it fetches is public.
  export npm_config_cache="$npm_cache" GOCACHE="$go_cache" GOMODCACHE="$go_modules" UV_CACHE_DIR="$uv_cache"
  export OPENPROGRAM_UV_BIN="$work/uv/bin/uv" OPENPROGRAM_RUNTIME_ROOT="$work/build/runtime"
  export OPENPROGRAM_RUNTIME_OUTPUT_DIR="$work/packages"
  export OPENPROGRAM_RUNTIME_PLATFORM=macos OPENPROGRAM_RUNTIME_ARCH=arm64
  cd "$source"
  python3 scripts/release/verify-release-version.py --tag "$tag"
  scripts/release/build-product-runtime.sh
  built="$(find "$OPENPROGRAM_RUNTIME_ROOT" -path '*/site-packages/openprogram/_build_revision.txt' -exec cat {} +)"
  test "$built" = "$commit" || {
    printf 'the package says it is of commit %s, not of %s\n' "${built:-unknown}" "$commit" >&2
    exit 1
  }
  scripts/release/archive-product-runtime.sh
  export PATH=/usr/bin:/bin:/usr/sbin:/sbin
  OPENPROGRAM_VERSION="$version" OPENPROGRAM_RUNTIME_ARCHIVE="$archive" \
    OPENPROGRAM_STATE_DIR="$work/state" OPENPROGRAM_BIN_DIR="$work/bin" bash scripts/install-release.sh
  "$work/bin/openprogram" --version
  "$work/build/runtime/bin/python" -I scripts/release/smoke-tool-call.py \
    --openprogram "$work/bin/openprogram" --home "$work/trial"
)

if test "$upload" -eq 1; then
  for round in 1 2 3; do
    refuse_complete "$(release_state)"
    # The checksum goes last: with it the package is all there. An older one
    # goes first, so it never stands beside an archive it does not fit.
    gh release delete-asset "$tag" "$name.sha256" -R "$repository" --yes >/dev/null 2>&1 || true
    upload_file "$archive" || exit 1
    upload_file "$archive.sha256" || exit 1
    # The publish job takes half a package off the draft before it publishes,
    # which may have been this one between its two files.
    case "$(release_state)" in
      draft | public) ;;
      *) break ;;
    esac
    test "$round" -lt 3 || {
      printf 'the package was uploaded and is not complete on the release\n' >&2
      exit 1
    }
  done
fi
printf '%s: made of %s, installed and tried%s\n' "$name" "$commit" \
  "$(test "$upload" -eq 1 && printf ', and on the release')"
