#!/usr/bin/env bash
# Have the compiler check the app's own Swift files, without a build:
#
#   typecheck.sh
#
# It reads the modules of Telegram that simulator-build.sh left in its folder,
# writes nothing there, and takes a minute or two; the build does not have to be of
# this checkout. A module this app adds a file to (TelegramKit/Replacements)
# is compiled with that file first. Not checked are the lines of
# Patches/Modules, resources, linking, and what the app does.
set -euo pipefail
ios="$(cd "$(dirname "$0")/../ios" && pwd)"
kept="${OPENPROGRAM_IOS_BUILD:-$HOME/Library/Caches/openprogram-vendor/ios-simulator}"
products="$kept/products/Build/Products/Debug-iphonesimulator"
objects="$kept/products/Build/Intermediates.noindex/OpenProgram.build/Debug-iphonesimulator/OpenProgram.build/Objects-normal/arm64"
arguments="$(ls -t "$objects"/arguments-*.resp 2>/dev/null | head -1 || true)"
if [[ -z "$arguments" ]]; then
  echo "nothing was checked: run simulator-build.sh once, whose modules this reads (none in $kept)" >&2
  exit 2
fi

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
mkdir "$work/modules"
# Where Telegram's C and Objective-C modules lie, as the build passed it.
tr ' ' '\n' <"$arguments" | tr -d '"' | grep -E '^-I.*/TelegramKit/|^-fmodule-map-file=' | sort -u >"$work/headers"
{
  printf '%s\n' -swift-version 5 -target arm64-apple-ios17.0-simulator -sdk "$(xcrun --sdk iphonesimulator --show-sdk-path)"
  printf '%s\n' -D DEBUG -suppress-warnings -module-cache-path "$work/cache" -I "$work/modules" -I "$products"
  while IFS= read -r header; do printf '%s\n' -Xcc "$header"; done <"$work/headers"
} >"$work/options"

check() {
  if ! swiftc "@$work/options" "$@" >"$work/said" 2>&1; then
    grep -E '^[^ ].*error: ' "$work/said" | sort -u >&2 || cat "$work/said" >&2
    return 1
  fi
}

# One quoted path a line: swiftc splits a response file at unquoted spaces, and a checkout's path may have some.
quoted() { sed 's/["\\]/\\&/g; s/.*/"&"/'; }

# The modules that this checkout's own files in Telegram's modules make different from that build's.
for folder in "$ios"/TelegramKit/Replacements/*/; do
  module="$(basename "$folder")"
  built="$kept/build/apps/mobile/ios/TelegramKit/Sources/$module"
  changed="$(rsync -rcn --out-format=%n "$folder" "$built/" | sed '/\/$/d')"
  if [[ -z "$changed" ]]; then continue; fi
  cp -R "$built" "$work/$module"
  cp -R "$folder" "$work/$module/"
  find "$work/$module" -name '*.swift' | LC_ALL=C sort | quoted >"$work/files"
  check -parse-as-library -module-name "$module" -emit-module -emit-module-path "$work/modules/$module.swiftmodule" "@$work/files"
done

find "$ios/OpenProgram" -name '*.swift' | LC_ALL=C sort | quoted >"$work/files"
check -typecheck -module-name OpenProgram "@$work/files"
echo "$(wc -l <"$work/files" | tr -d ' ') files of the app compile; not checked: Patches/Modules, resources, linking"
