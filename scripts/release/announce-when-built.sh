#!/usr/bin/env bash
# Announce an installer release by itself once its Release workflow finished.
#
# publish-github.sh --tag vX.Y.Z starts this in the background right after it
# dispatched the Release workflow, so nobody runs anything after a release:
# when the run completes, publish-updates.py announce vX.Y.Z publishes it in
# channel.json and every installed App shows NEW within the hour. A run that
# completed without everything announce needs (a platform failed) is refused;
# this keeps waiting and tries again once the same run was re-run. When all it
# lacked was the Apple silicon package this Mac makes, and that arrived since,
# it runs the publish job again itself, once. Checks the
# run every five minutes, for two days at most; an OpenProgram notification
# says how it ended, and the log is ~/.openprogram-release/announce-<tag>.log.
#
# Usage: scripts/release/announce-when-built.sh vX.Y.Z <run id>
set -uo pipefail
# Do not freeze a transient shell proxy across a multi-day background wait;
# each poll resolves live OS proxy settings via http_proxy.subprocess_proxy_env().
unset HTTP_PROXY http_proxy HTTPS_PROXY https_proxy ALL_PROXY all_proxy

tag="${1:?usage: announce-when-built.sh vX.Y.Z <run id>}"
run="${2:?usage: announce-when-built.sh vX.Y.Z <run id>}"
repository="Fzkuji/OpenProgram"
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
python="${OPENPROGRAM_DOCS_PYTHON:-$(dirname "$(git -C "$root" rev-parse --path-format=absolute --git-common-dir)")/.venv/bin/python}"
interval="${OPENPROGRAM_ANNOUNCE_INTERVAL:-300}"
deadline=$(( $(date +%s) + 2 * 86400 ))

notify() {
  local en="$1" zh="$2" kind="$3" key="$4"
  printf '%s %s\n' "$(date '+%F %T')" "$zh"
  local helper="${OPENPROGRAM_RELEASE_NOTIFY:-$root/scripts/release/notify-release.py}"
  test -f "$helper" && test -n "$python" && test -x "$python" || return 0
  (cd "$root" && "$python" -B "$helper" \
    --title "OpenProgram $tag" \
    --body "$en" \
    --body-zh "$zh" \
    --kind "$kind" \
    --key "$key") || true
}

_gh_run_state() {
  (cd "$root" && "$python" -B -c "
import subprocess, sys
from openprogram.host.security import http_proxy
run, repo = sys.argv[1], sys.argv[2]
done = subprocess.run(
    ['gh', 'run', 'view', run, '-R', repo, '--json', 'status,conclusion,updatedAt',
     '--jq', '(.status // \"unknown\") + \" \" + (.conclusion // \"none\") + \" \" + (.updatedAt // \"\")'],
    capture_output=True, text=True, env=http_proxy.subprocess_proxy_env(),
)
if done.returncode != 0:
    sys.stderr.write(done.stderr)
    raise SystemExit(done.returncode)
sys.stdout.write(done.stdout.strip())
" "$run" "$repository")
}

_dispatch_site_workflow() {
  (cd "$root" && "$python" -B -c "
import subprocess, sys
from openprogram.host.security import http_proxy
repo = sys.argv[1]
done = subprocess.run(
    ['gh', 'workflow', 'run', 'docs-pages.yml', '-R', repo, '--ref', 'main'],
    capture_output=True, text=True, env=http_proxy.subprocess_proxy_env(),
)
if done.returncode != 0:
    sys.stderr.write(done.stderr)
    raise SystemExit(done.returncode)
" "$repository")
}

printf '%s started announce watcher for %s (run %s, pid %s)\n' "$(date '+%F %T')" "$tag" "$run" "$$"
refused_at=""
failed_logged=""
published_again=""
while test "$(date +%s)" -lt "$deadline"; do
  state="$(_gh_run_state)" || {
    printf '%s gh run view failed; retrying\n' "$(date '+%F %T')"
    state=""
  }
  run_status=""
  run_conclusion=""
  _run_rest=""
  read -r run_status run_conclusion _run_rest <<<"$state" || true
  if test "$run_status" = completed && test "$run_conclusion" != success; then
    if test "$state" != "$failed_logged"; then
      printf '%s Release workflow run %s ended with conclusion=%s; waiting for rerun\n' \
        "$(date '+%F %T')" "$run" "$run_conclusion"
      failed_logged="$state"
    fi
    if test -z "$published_again" \
      && late="$(cd "$root" && "$python" -B scripts/release/take-mac-package.py late "$tag" "$run" 2>&1)"; then
      published_again=1
      printf '%s %s\n' "$(date '+%F %T')" "$late"
    fi
  elif test "$run_status" = completed && test "$run_conclusion" = success && test "$state" != "$refused_at"; then
    status=0
    announce_out=""
    announce_out="$((cd "$root" && "$python" -B scripts/release/publish-updates.py announce "$tag") 2>&1)" || status=$?
    test -n "$announce_out" && printf '%s\n' "$announce_out"
    if test "$status" -eq 0; then
      if _dispatch_site_workflow; then
        printf '%s dispatched docs-pages.yml so the website resolves %s installers\n' "$(date '+%F %T')" "$tag"
      else
        printf '%s warning: failed to dispatch docs-pages.yml for %s\n' "$(date '+%F %T')" "$tag" >&2
      fi
      notify \
        "$tag is live; installed Apps will prompt to update within an hour." \
        "$tag 已发布，用户的 App 一小时内会提示更新" \
        "report" \
        "release:announce:$tag:published"
      printf '%s X release post draft: .venv/bin/python scripts/publishing/draft_x_release_post.py %s --intent-url\n' "$(date '+%F %T')" "$tag"
      exit 0
    fi
    if printf '%s\n' "$announce_out" | grep -Eiq 'No space left on device|Errno 28'; then
      notify \
        "$tag auto-announce exited due to low disk space; see ~/.openprogram-release/announce-$tag.log" \
        "$tag 自动通知因磁盘空间不足退出，见 ~/.openprogram-release/announce-$tag.log" \
        "failures" \
        "release:announce:$tag:disk-full:$$"
      exit "$status"
    fi
    # Refused: the run lacks something; wait for it to be re-run. Any other
    # failure (the network) is tried again at the next check.
    test "$status" -eq 3 && refused_at="$state"
    printf '%s announce exited %s; waiting\n' "$(date '+%F %T')" "$status"
  fi
  sleep "$interval"
done
notify \
  "$tag could not announce automatically; see ~/.openprogram-release/announce-$tag.log" \
  "$tag 没能自动通知更新，见 ~/.openprogram-release/announce-$tag.log" \
  "failures" \
  "release:announce:$tag:failed:$$"
exit 1
