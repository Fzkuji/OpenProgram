#!/usr/bin/env bash
# Build the iOS app and upload it to TestFlight (or only export the .ipa
# with --export-only). The archive is left unsigned and the export signs it
# with the team's Apple Distribution certificate, so no registered device
# is needed; App Store Connect numbers each upload's build itself.
# Needs Xcode signed in to the team's account and the app's record in
# App Store Connect (docs/reference/design/distribution/mobile-app.html).
set -euo pipefail
here="$(cd "$(dirname "$0")/.." && pwd)"
destination=upload
if [[ "${1:-}" == "--export-only" ]]; then destination=export; shift; fi
out="${TMPDIR:-/tmp}/openprogram-ios"
rm -rf "$out"
mkdir -p "$out"

# The app is Telegram's code, copied by script and not kept in git: copy it
# when it is missing or made from something else.
if [[ "$(cat "$here/ios/TelegramKit/Sources/.stamp" 2>/dev/null || true)" != "$(bash "$here/scripts/stamp.sh")" ]]; then
  bash "$here/scripts/vendor-telegram-ui.sh" "$(bash "$here/scripts/fetch-telegram.sh")"
fi

xcodebuild -project "$here/ios/OpenProgram.xcodeproj" -scheme OpenProgram \
  -configuration Release -destination 'generic/platform=iOS' \
  -xcconfig "$here/ios/Build.xcconfig" -skipPackagePluginValidation -skipMacroValidation \
  -archivePath "$out/OpenProgram.xcarchive" CODE_SIGNING_ALLOWED=NO archive -quiet

# An unsigned archive carries no entitlements, and the export gives the app
# only the ones it finds there. Telegram keeps its data in the app's group, so
# the archived app is signed here, ad hoc, with the project's entitlements;
# the export then signs it for the store with the same.
team=P7U5M4PX5L
app="$out/OpenProgram.xcarchive/Products/Applications/OpenProgram.app"
cp "$here/ios/OpenProgram.entitlements" "$out/archive.entitlements"
/usr/libexec/PlistBuddy \
  -c "Add :application-identifier string $team.$(/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' "$app/Info.plist")" \
  -c "Add :com.apple.developer.team-identifier string $team" "$out/archive.entitlements"
codesign --force --sign - --entitlements "$out/archive.entitlements" "$app"

# The export is made first as a file, whose summary says what the store
# signature carries; an upload writes no summary. The same archive is then
# uploaded.
pass() {
  cat > "$out/export.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>method</key><string>app-store-connect</string>
<key>teamID</key><string>$team</string>
<key>signingStyle</key><string>automatic</string>
<key>destination</key><string>$1</string>
<key>manageAppVersionAndBuildNumber</key><true/>
</dict></plist>
PLIST
  xcodebuild -exportArchive -archivePath "$out/OpenProgram.xcarchive" \
    -exportPath "$out/$1" -exportOptionsPlist "$out/export.plist" \
    -allowProvisioningUpdates -quiet
}

pass export
if ! /usr/libexec/PlistBuddy -c 'Print :OpenProgram.ipa:0:entitlements:com.apple.security.application-groups:0' "$out/export/DistributionSummary.plist" >/dev/null 2>&1; then
  echo "the signed app has no app group; Telegram cannot open its data without it" >&2
  exit 1
fi
if ! /usr/libexec/PlistBuddy -c 'Print :OpenProgram.ipa:0:entitlements:com.apple.developer.associated-domains' "$out/export/DistributionSummary.plist" | grep -Fq 'applinks:openprogram.io'; then
  echo "the signed app lacks the openprogram.io pairing domain" >&2
  exit 1
fi
if [[ "$destination" == upload ]]; then
  pass upload
  echo "uploaded; the build shows in TestFlight once App Store Connect has processed it"
else
  echo "exported $out/export/OpenProgram.ipa"
fi
