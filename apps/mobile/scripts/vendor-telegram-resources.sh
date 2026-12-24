#!/usr/bin/env bash
# Copy what Telegram's app target carries besides its modules into the phone
# app (ios/OpenProgram/Telegram), unchanged: its UIApplication class, its launch screen, and the
# resources its code loads from the app's bundle by name. The list is the
# `data` of Telegram/BUILD's Lib target, less what names the app itself
# (its icons, InfoPlist.strings, Siri vocabulary). Its strings alone are
# rewritten, by telegram_strings.py: the app's name in them, and the words of
# ios/TelegramKit/Strings.overrides (Strings.zh-Hans.overrides for Chinese).
#
#   vendor-telegram-resources.sh <Telegram-iOS checkout>
#
# vendor-telegram-ui.sh runs this; PresentationStrings.data, which Telegram's
# build generates from its English strings, is made there.
set -euo pipefail

top="${1:?usage: vendor-telegram-resources.sh <Telegram-iOS checkout>}"
here="$(cd "$(dirname "$0")/.." && pwd)"
app="$here/ios/OpenProgram/Telegram"

kept=""
if [[ -f "$app/PresentationStrings.data" ]]; then
  kept="$(mktemp)"
  cp "$app/PresentationStrings.data" "$kept"
fi
rm -rf "$app"
mkdir -p "$app/en.lproj"
if [[ -n "$kept" ]]; then
  mv "$kept" "$app/PresentationStrings.data"
fi

resource() {  # resource <path under the checkout> [<folder here>]
  rsync -a --exclude '.*' "$top/$1" "$app/${2:-}"
}

cp "$top/Telegram/Telegram-iOS/Application.swift" "$app/"
python3 "$here/scripts/telegram_strings.py" "$top/Telegram/Telegram-iOS/en.lproj/Localizable.strings" \
  "$here/ios/TelegramKit/Strings.overrides" "$app/en.lproj/Localizable.strings"
# Telegram's Simplified Chinese is not in its repository: its app downloads a
# language from Telegram's translation platform. This build reads it there
# once, keeps it beside the checkout, and carries it rewritten the same way;
# TelegramLanguages.swift serves it as that download.
chinese="${TELEGRAM_STRINGS:-$HOME/Library/Caches/openprogram-vendor/Telegram-strings}/zh-hans-raw.strings"
if [[ ! -s "$chinese" ]]; then
  mkdir -p "$(dirname "$chinese")"
  curl -fsSL "https://translations.telegram.org/zh-hans-raw/ios/export" -o "$chinese.part"
  mv "$chinese.part" "$chinese"
fi
python3 "$here/scripts/telegram_strings.py" "$chinese" \
  "$here/ios/TelegramKit/Strings.zh-Hans.overrides" "$app/Localizable.zh-Hans.strings" \
  "$top/Telegram/Telegram-iOS/en.lproj/Localizable.strings"
mkdir -p "$app/Base.lproj"
cp "$top/Telegram/Telegram-iOS/Base.lproj/LaunchScreen.xib" "$app/Base.lproj/"
resource Telegram/Telegram-iOS/Icons.xcassets
resource Telegram/Telegram-iOS/Resources/ AppResources/
resource submodules/LegacyComponents/Resources/LegacyComponentsResources.bundle
resource submodules/LegacyComponents/LegacyImages.xcassets
resource submodules/OverlayStatusController/Resources/ OverlayStatusController/
resource submodules/PasswordSetupUI/Resources/ PasswordSetupUI/
resource submodules/PasswordSetupUI/PasswordSetupUIImages.xcassets
resource submodules/PremiumUI/Resources/ PremiumUI/
resource submodules/DrawingUI/Resources/ DrawingUI/
resource submodules/TelegramUI/Resources/ TelegramUI/
resource submodules/TelegramUI/Sounds/ Sounds/
resource submodules/TelegramUI/Images.xcassets
resource submodules/TelegramUI/Components/Calls/CallScreen/CallScreenAssets.xcassets
echo "copied Telegram's app resources into $app"
