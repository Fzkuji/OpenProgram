#!/usr/bin/env bash
# Download Telegram iOS's source at the commit the phone app is copied from
# (ios/TelegramKit/UPSTREAM) and print where it is, for vendor-telegram-ui.sh:
#
#   vendor-telegram-ui.sh "$(fetch-telegram.sh)"
#
# The archive of one commit, not a clone: Telegram's history is not needed.
# It is kept under ~/Library/Caches/openprogram-vendor and downloaded again
# only when UPSTREAM names another commit.
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
commit="$(tr -d '[:space:]' <"$here/ios/TelegramKit/UPSTREAM")"
dest="${TELEGRAM_IOS:-$HOME/Library/Caches/openprogram-vendor/Telegram-iOS}"

if [[ "$(cat "$dest/COMMIT" 2>/dev/null || true)" != "$commit" ]]; then
  rm -rf "$dest"
  mkdir -p "$dest"
  curl -fsSL "https://github.com/TelegramMessenger/Telegram-iOS/archive/$commit.tar.gz" \
    | tar -xz --strip-components=1 -C "$dest"
  echo "$commit" >"$dest/COMMIT"
fi
echo "$dest"
