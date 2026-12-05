#!/usr/bin/env bash
# One line naming what the copy of Telegram's files in ios/TelegramKit is made
# from: Telegram's commit, and everything of ours that shapes the copy.
# vendor-telegram-ui.sh writes it to Sources/.stamp; testflight.sh copies
# again when it differs.
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
kit="$here/ios/TelegramKit"
{
  cat "$kit/UPSTREAM" "$kit/Modules.roots" "$kit/Strings.overrides" "$kit/Strings.zh-Hans.overrides"
  cat "$here/scripts/vendor-telegram-ui.sh" "$here/scripts/vendor-telegram-resources.sh" "$here/scripts/vendor_telegram_modules.py" "$here/scripts/telegram_strings.py"
  # The wallet engine's archive is made from the commit, so it is not an input.
  find "$kit/Replacements" "$kit/Patches" "$kit/Shims" "$kit/Binaries" -type f -not -path "$kit/Binaries/wallet_engine.xcframework/*" | LC_ALL=C sort | while read -r file; do
    echo "${file#"$kit/"}"
    cat "$file"
  done
} | shasum -a 256 | cut -d' ' -f1
