#!/usr/bin/env bash
# Build the phone app for the simulator and print the .app:
#
#   simulator-build.sh [<option for xcodebuild> ...]
#
# Xcode recognizes what it has built by a file's path and time, so a new
# checkout builds Telegram's 850 targets again, which takes 25 minutes. Every
# checkout is therefore built in one folder, where only files whose contents
# differ are written. A second build waits for the first one.
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
kept="${OPENPROGRAM_IOS_BUILD:-$HOME/Library/Caches/openprogram-vendor/ios-simulator}"
if [[ -z "${OPENPROGRAM_IOS_BUILD_HELD:-}" ]]; then
  mkdir -p "$kept"
  OPENPROGRAM_IOS_BUILD_HELD=1 exec lockf -k "$kept/lock" "$0" "$@"
fi

# This checkout's own files, uncommitted ones included; what Git ignores there
# is made in the copy.
source="$kept/source/apps/mobile"
mkdir -p "$source" "$kept/build/apps/mobile"
git -C "$here" ls-files --cached --others --exclude-standard . | LC_ALL=C sort -u |
  while IFS= read -r file; do if [[ -e "$here/$file" ]]; then printf '%s\n' "$file"; fi; done >"$kept/files.new"
touch "$kept/files"
LC_ALL=C comm -23 "$kept/files" "$kept/files.new" | while IFS= read -r file; do rm -f "$source/$file"; done
rsync -lpc --files-from="$kept/files.new" "$here/" "$source/"
mv "$kept/files.new" "$kept/files"
if [[ "$(cat "$source/ios/TelegramKit/Sources/.stamp" 2>/dev/null || true)" != "$(bash "$source/scripts/stamp.sh")" ]]; then
  bash "$source/scripts/vendor-telegram-ui.sh" "$(bash "$source/scripts/fetch-telegram.sh")" >&2
fi
rsync -rlpc --delete "$source/" "$kept/build/apps/mobile/"

cd "$kept/build/apps/mobile/ios"
if ! nice -n 10 xcodebuild build -project OpenProgram.xcodeproj -scheme OpenProgram \
  -configuration Debug -destination 'generic/platform=iOS Simulator' -xcconfig Build.xcconfig \
  -derivedDataPath "$kept/products" -skipPackagePluginValidation -skipMacroValidation \
  ARCHS=arm64 ONLY_ACTIVE_ARCH=YES COMPILER_INDEX_STORE_ENABLE=NO DEBUG_INFORMATION_FORMAT=dwarf \
  CODE_SIGNING_ALLOWED=NO CODE_SIGNING_REQUIRED=NO CODE_SIGN_IDENTITY= "$@" >"$kept/build.log" 2>&1; then
  grep -E '(^|: )error: ' "$kept/build.log" | sort -u | head -40 >&2 || true
  echo "the build failed; all of its output: $kept/build.log" >&2
  exit 1
fi
# Telegram keeps its data in the app's group and shows a white page without it.
# The simulator takes the group from a signature that needs no certificate.
app="$kept/products/Build/Products/Debug-iphonesimulator/OpenProgram.app"
cat >"$kept/group.entitlements" <<'END'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict><key>com.apple.security.application-groups</key><array><string>group.ai.openprogram.mobile</string></array></dict></plist>
END
codesign --force --sign - --timestamp=none --deep --entitlements "$kept/group.entitlements" "$app" >&2
echo "$app"
