#!/usr/bin/env bash
# Make Telegram's resource bundles in the app being built, the way Telegram's
# build makes them (rules_apple's apple_resource_bundle): each folder of
# ios/TelegramKit/Bundles becomes <name>.bundle at the app's root, its Metal
# sources compiled into default.metallib for the platform being built, its
# other files copied. Telegram's code loads its shaders from these by name.
# A build phase of the OpenProgram target runs this; vendor_telegram_modules.py
# copies the folders.
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
source="$here/ios/TelegramKit/Bundles"
out="$TARGET_BUILD_DIR/$UNLOCALIZED_RESOURCES_FOLDER_PATH"
triple="air64-apple-ios$IPHONEOS_DEPLOYMENT_TARGET"
[[ "$PLATFORM_NAME" == iphonesimulator ]] && triple="$triple-simulator"

for folder in "$source"/*/; do
  name="$(basename "$folder")"
  bundle="$out/$name.bundle"
  # Built once for what it is made from: the files, the platform and this script.
  stamp="$(cd "$folder" && { echo "$triple"; cat "$0"; find . -type f | LC_ALL=C sort | while read -r file; do echo "$file"; cat "$file"; done; } | shasum -a 256 | cut -d' ' -f1)"
  if [[ "$(cat "$DERIVED_FILE_DIR/$name.bundle-stamp" 2>/dev/null || true)" == "$stamp" && -d "$bundle" ]]; then
    continue
  fi
  rm -rf "$bundle"
  mkdir -p "$bundle" "$DERIVED_FILE_DIR"
  rsync -a --exclude '*.metal' --exclude '*.h' "$folder" "$bundle/"
  shaders=("$folder"*.metal)
  if [[ -e "${shaders[0]}" ]]; then
    xcrun -sdk "$PLATFORM_NAME" metal -target "$triple" -ffast-math -I "$folder" -o "$bundle/default.metallib" "${shaders[@]}"
  fi
  cat >"$bundle/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>$PRODUCT_BUNDLE_IDENTIFIER.$name</string>
<key>CFBundleName</key><string>$name</string>
<key>CFBundlePackageType</key><string>BNDL</string>
<key>CFBundleDevelopmentRegion</key><string>en</string>
</dict></plist>
PLIST
  echo "$stamp" >"$DERIVED_FILE_DIR/$name.bundle-stamp"
done
