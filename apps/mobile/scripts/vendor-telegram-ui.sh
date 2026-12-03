#!/usr/bin/env bash
# Copy Telegram iOS's interface layer (GNU GPL v2 or later) into the phone
# app's TelegramKit package, unchanged: the files under each module's
# sources come over as Telegram has them, laid out the way Swift Package
# Manager reads them. The modules that reach Telegram's backend are not
# copied; TelegramKit/Shims stands in for what the copied code needs of
# them (docs/reference/design/ui/phone-app.html).
#
#   vendor-telegram-ui.sh <Telegram-iOS checkout>
#
# The commit the copy was taken from is recorded in TelegramKit/UPSTREAM.
set -euo pipefail
src="$(cd "$1" && pwd)/submodules"
here="$(cd "$(dirname "$0")/.." && pwd)"
kit="$here/ios/TelegramKit"
out="$kit/Sources"

# Swift modules: <target> <path under submodules> <sources dir>
swift_modules=(
  "SwiftSignalKit SSignalKit/SwiftSignalKit Source"
  "Markdown Markdown Source"
  "Display Display Source"
  "ComponentFlow ComponentFlow Source"
  "ComponentDisplayAdapters Components/ComponentDisplayAdapters Sources"
  "MultilineTextComponent Components/MultilineTextComponent Sources"
  "BundleIconComponent Components/BundleIconComponent Sources"
  "MeshTransform TelegramUI/Components/MeshTransform Sources"
  "GlassBackgroundComponent TelegramUI/Components/GlassBackgroundComponent Sources"
  "EdgeEffect TelegramUI/Components/EdgeEffect Sources"
  "LiquidLens TelegramUI/Components/LiquidLens Sources"
  "TabSelectionRecognizer TelegramUI/Components/TabSelectionRecognizer Sources"
  "TabBarLayout TelegramUI/Components/TabBarLayout Sources"
  "TabBarComponent TelegramUI/Components/TabBarComponent Sources"
  "SearchBarNode SearchBarNode Sources"
  "ActivityIndicator ActivityIndicator Sources"
)
# Modules taken in part: <target> <path under submodules> <files...>. The
# rest of such a module reaches Telegram's backend.
partial_modules=(
  "TelegramPresentationData TelegramPresentationData/Sources PresentationTheme.swift DefaultDayPresentationTheme.swift DefaultDarkPresentationTheme.swift PresentationsResourceCache.swift Resources/PresentationResourceKey.swift"
)
# Objective-C modules: <target> <path under submodules> <sources dir> <public headers dir>
objc_modules=(
  "ObjCRuntimeUtils ObjCRuntimeUtils Source/ObjCRuntimeUtils Source/ObjCRuntimeUtils"
  "UIKitRuntimeUtils UIKitRuntimeUtils Source/UIKitRuntimeUtils Source/UIKitRuntimeUtils"
  "AppBundle AppBundle Sources/AppBundle PublicHeaders/AppBundle"
  "MeshTransformApi TelegramUI/Components/MeshTransform/MeshTransformApi Sources PublicHeaders/MeshTransformApi"
)

for entry in "${swift_modules[@]}"; do
  read -r name path dir <<<"$entry"
  rm -rf "$out/$name"
  mkdir -p "$out/$name"
  rsync -a --include '*/' --include '*.swift' --exclude '*' "$src/$path/$dir/" "$out/$name/"
done

for entry in "${partial_modules[@]}"; do
  read -r name path files <<<"$entry"
  rm -rf "$out/$name"
  mkdir -p "$out/$name"
  for file in $files; do cp "$src/$path/$file" "$out/$name/"; done
done

for entry in "${objc_modules[@]}"; do
  read -r name path dir headers <<<"$entry"
  rm -rf "$out/$name"
  mkdir -p "$out/$name/include/$name"
  rsync -a --include '*.m' --include '*.mm' --include '*.c' --exclude '*' "$src/$path/$dir/" "$out/$name/"
  rsync -a --include '*.h' --exclude '*' "$src/$path/$headers/" "$out/$name/include/$name/"
done

# AsyncDisplayKit keeps its own layout: private headers beside the
# sources, the public ones under PublicHeaders/AsyncDisplayKit.
rm -rf "$out/AsyncDisplayKit"
rsync -a "$src/AsyncDisplayKit/Source/" "$out/AsyncDisplayKit/"
cp "$src/AsyncDisplayKit/LICENSE" "$kit/LICENSE.AsyncDisplayKit"

# The images the copied code loads by name from the app's bundle
# (UIImage(bundleImageName:)), as Telegram's asset catalog has them.
images=(
  "Chat List/Tabs/IconChats.imageset"
  "Chat List/Tabs/IconContacts.imageset"
  "Chat List/Tabs/IconSettings.imageset"
  "Chat List/ComposeIcon.imageset"
  "Navigation/Search.imageset"
)
assets="$here/ios/OpenProgram/TelegramImages.xcassets"
rm -rf "$assets"
mkdir -p "$assets"
printf '{\n  "info" : {\n    "author" : "xcode",\n    "version" : 1\n  }\n}\n' >"$assets/Contents.json"
for image in "${images[@]}"; do
  dir="$(dirname "$image")"
  # Each folder on the way keeps its Contents.json: it makes the folder's
  # name part of the image's ("Chat List/Tabs/IconChats").
  part=""
  IFS=/ read -ra parts <<<"$dir"
  for name in "${parts[@]}"; do
    part="${part:+$part/}$name"
    mkdir -p "$assets/$part"
    cp "$src/TelegramUI/Images.xcassets/$part/Contents.json" "$assets/$part/"
  done
  rsync -a "$src/TelegramUI/Images.xcassets/$image/" "$assets/$image/"
done

# The few lines the SDK this app builds with cannot compile (APIs newer
# than it), as patches over the copy.
for patch in "$kit"/Patches/*.patch; do
  [[ -e "$patch" ]] && patch -s -p1 -d "$kit" <"$patch"
done

git -C "$src/.." rev-parse HEAD >"$kit/UPSTREAM"
echo "copied Telegram iOS $(cut -c1-9 "$kit/UPSTREAM") into $out"
