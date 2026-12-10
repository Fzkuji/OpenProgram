#!/usr/bin/env bash
# Copy Telegram iOS's interface layer (GNU GPL v2 or later) into the phone
# app's TelegramKit package, unchanged: the files under each module's
# sources come over as Telegram has them, laid out the way Swift Package
# Manager reads them (docs/reference/design/ui/phone-app.html).
#
#   vendor-telegram-ui.sh <Telegram-iOS checkout> [<tlottie checkout>]
#
# The tlottie checkout is Telegram's submodules/tlottie/tlottie, at the
# commit Telegram pins: the Rust renderer its Lottie animations (the tab
# icons among them) draw with, built here as Telegram's BUILD builds it.
# Without it the library and its header already in TelegramKit/Binaries
# stay. The commit
# the copy was taken from is recorded in TelegramKit/UPSTREAM: the
# checkout's HEAD, or, for an archive of a commit, the id in its COMMIT
# file.
#
# Telegram's core (TelegramCore) has sources its build generates: the API
# layer from its schema, the FlatBuffers models and the Lean sync core.
# They are generated here by Telegram's own scripts, which need flatc
# 24.12.23 (the version third-party/flatc/BUILD pins; $FLATC, or
# build-flatc.sh's copy) and Lean v4.34.1 (elan toolchain install
# leanprover/lean4:v4.34.1). The wallet engine and its bindings need cargo.
#
# Everything above TelegramCore is copied by Telegram's own BUILD files
# (vendor_telegram_modules.py, from TelegramKit/Modules.roots).
set -euo pipefail
src="$(cd "$1" && pwd)/submodules"
flatc="${FLATC:-$HOME/Library/Caches/openprogram-vendor/flatc/flatc}"
tlottie="${2:+$(cd "$2" && pwd)}"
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
  "HierarchyTrackingLayer Components/HierarchyTrackingLayer Sources"
  "GenerateStickerPlaceholderImage TelegramUI/Components/Utils/GenerateStickerPlaceholderImage Sources"
  "LottieBinding LottieBinding Sources"
  "LottieComponent TelegramUI/Components/LottieComponent Sources"
  "SideColumnLayout TelegramUI/Components/SideColumnLayout Sources"
  "MoreHeaderButton TelegramUI/Components/MoreHeaderButton Sources"
  "NavigationBarComponent TelegramUI/Components/NavigationBarComponent Sources"
  "NavigationBarNode TelegramUI/Components/NavigationBarNode Sources"
  "PlainButtonComponent TelegramUI/Components/PlainButtonComponent Sources"
  "GlassControls TelegramUI/Components/GlassControls Sources"
  "TabBarUI TabBarUI Sources"
  "ManagedFile ManagedFile Sources"
  "RangeSet Utils/RangeSet Sources"
  "Postbox Postbox Sources"
  "FlatBuffers TelegramCore/FlatBuffers Sources"
  "FlatSerialization TelegramCore/FlatSerialization Sources"
  "TelegramApi TelegramApi Sources"
  "WebProxyTransport WebProxyTransport Sources"
  "Reachability Reachability Sources"
  "Emoji Emoji Sources"
  "MediaPreuploadRegistry MediaPreuploadRegistry Sources"
  "CloudData CloudData Sources"
  "TelegramCore TelegramCore Sources"
)
# Objective-C modules: <target> <path under submodules> <sources dir> <public headers dir>
objc_modules=(
  "ObjCRuntimeUtils ObjCRuntimeUtils Source/ObjCRuntimeUtils Source/ObjCRuntimeUtils"
  "UIKitRuntimeUtils UIKitRuntimeUtils Source/UIKitRuntimeUtils Source/UIKitRuntimeUtils"
  "AppBundle AppBundle Sources/AppBundle PublicHeaders/AppBundle"
  "MeshTransformApi TelegramUI/Components/MeshTransform/MeshTransformApi Sources PublicHeaders/MeshTransformApi"
  "GZip GZip Sources Sources"
  "TLottieBinding tlottie . PublicHeaders/TLottieBinding"
  "MurMurHash32 MurMurHash32 Sources PublicHeaders/MurMurHash32"
  "Crc32 Crc32 Sources PublicHeaders/Crc32"
  "sqlcipher sqlcipher Sources PublicHeaders/sqlcipher"
  "StringTransliteration StringTransliteration Sources PublicHeaders/StringTransliteration"
  "DarwinDirStat Utils/DarwinDirStat Sources PublicHeaders/DarwinDirStat"
  "CryptoUtils CryptoUtils Sources PublicHeaders/CryptoUtils"
)
# Objective-C modules with folders of sources and private headers beside
# them: <target> <path under submodules> <public headers dir> <sources dirs...>
objc_trees=(
  "TelegramApiObjC TelegramApi/ObjC PublicHeaders/TelegramApiObjC Sources SwiftPMGenerated"
  "MtProtoKit MtProtoKit PublicHeaders/MtProtoKit Sources"
  "EncryptionProvider EncryptionProvider PublicHeaders/EncryptionProvider Sources"
  "NetworkLogging NetworkLogging PublicHeaders/NetworkLogging Sources"
  "LegacyReachability Reachability/LegacyReachability PublicHeaders/LegacyReachability Sources"
)
# Folders copied whole, as their own Package.swift lays them out:
# <target folder> <path under the checkout>
trees=(
  "LeanRuntime/libuv third-party/lean-runtime/libuv"
  "LeanRuntime/mimalloc third-party/lean-runtime/mimalloc"
  "LeanRuntime/lean third-party/lean-runtime/lean"
  "LeanSyncCoreC submodules/TelegramCore/SyncCore/SwiftPMGenerated"
)

# The sources Telegram's build generates, by its own scripts.
[[ "$("$flatc" --version)" == "flatc version 24.12.23" ]] || { echo "flatc 24.12.23 is required at $flatc" >&2; exit 1; }
# Each is generated once per checkout: delete its output to generate again.
[[ -d "$src/TelegramApi/Sources/SwiftPMGenerated" ]] || bash "$src/TelegramApi/generate-swiftpm.sh" >/dev/null 2>&1
if [[ ! -d "$src/TelegramCore/FlatSerialization/Sources" ]]; then
  mkdir -p "$src/TelegramCore/FlatSerialization/Sources"
  sh "$src/TelegramCore/FlatSerialization/macOS/generate.sh" --binary "$flatc" \
    --output "$src/TelegramCore/FlatSerialization/Sources" --input "$src/TelegramCore/FlatSerialization/Models" >/dev/null 2>&1
fi
[[ -d "$src/TelegramCore/SyncCore/SwiftPMGenerated" ]] || bash "$src/TelegramCore/SyncCore/generate-swiftpm.sh" >/dev/null 2>&1

# Nested repositories an archive of Telegram's tree leaves empty, at the
# commits that tree pins: the wallet engine, whose Swift bindings Telegram's
# build generates (third-party/wallet-engine/BUILD, wallet_engine_swift_bindings:
# uniffi's bindgen over the built library, then Telegram's postprocess step),
# and the public header of each library bound through a stand-in.
third="$src/../third-party"
nested_file() {  # nested_file <owner/repo> <commit> <path in repo> <destination>
  [[ -e "$4" ]] && return
  mkdir -p "$(dirname "$4")"
  curl -fsSL "https://raw.githubusercontent.com/$1/$2/$3" -o "$4"
}
nested_file dkaraush/tinyasr 58acbfdfd73e31523f4d9ec80b9aae3c0e582f49 include/tinyasr.h "$third/tinyasr/tinyasr/include/tinyasr.h"
nested_file dkaraush/tinylid dc720ee2289ff0cbf5959a888294be1b928ac072 include/tinylid.h "$third/tinylid/tinylid/include/tinylid.h"
wallet="$third/wallet-engine"
if [[ ! -e "$wallet/Generated/WalletEngineFFI.swift" ]]; then
  engine="$wallet/wallet-engine"
  if [[ ! -e "$engine/Cargo.toml" ]]; then
    mkdir -p "$engine"
    curl -fsSL "https://codeload.github.com/i582/wallet-engine/tar.gz/88df18f89229e1dd6da624ada8fef66906211830" | tar -xz --strip-components=1 -C "$engine"
  fi
  work="$wallet/.swift-bindings"
  rm -rf "$work"
  mkdir -p "$wallet/Generated" "$work/raw" "$work/post/src"
  (cd "$engine" && cargo build --release --lib >/dev/null 2>&1)
  (cd "$engine/bindgen/apple" && cargo build --release >/dev/null 2>&1)
  (cd "$engine" && "$engine/bindgen/apple/target/release/wallet-engine-apple-bindgen" --swift-sources --headers --modulemap \
    --metadata-no-deps --module-name wallet_engineFFI --modulemap-filename module.modulemap \
    "$engine/target/release/libwallet_engine.dylib" "$work/raw" >/dev/null)
  printf '[package]\nname = "wallet_engine_swift_postprocess"\nversion = "0.1.0"\nedition = "2021"\n\n[dependencies]\nanyhow = "1"\n' >"$work/post/Cargo.toml"
  cp "$wallet/Sources/SwiftBindingsPostprocess.rs" "$work/post/src/main.rs"
  ln -sfn "$engine" "$work/post/wallet-engine"
  (cd "$work/post" && cargo build --release >/dev/null 2>&1)
  "$work/post/target/release/wallet_engine_swift_postprocess" "$work/raw/WalletEngineFFI.swift" "$wallet/Generated/WalletEngineFFI.swift" \
    "$work/raw/wallet_engineFFI.h" "$wallet/Generated/wallet_engineFFI.h"
fi

# The wallet engine itself (Rust), which every account's context starts: the
# archive Telegram's build links (wallet_engine_archive), for the phone and
# the simulator, with the release profile its Cargo.toml and Telegram's BUILD
# share.
if [[ ! -d "$kit/Binaries/wallet_engine.xcframework" ]]; then
  engine="$wallet/wallet-engine"
  for target in aarch64-apple-ios aarch64-apple-ios-sim; do
    (cd "$engine" && rustup target add "$target" >/dev/null 2>&1 && IPHONEOS_DEPLOYMENT_TARGET=17.0 cargo build --quiet --release --lib --target "$target")
  done
  mkdir -p "$kit/Binaries"
  xcodebuild -quiet -create-xcframework \
    -library "$engine/target/aarch64-apple-ios/release/libwallet_engine.a" \
    -library "$engine/target/aarch64-apple-ios-sim/release/libwallet_engine.a" \
    -output "$kit/Binaries/wallet_engine.xcframework"
fi

for entry in "${swift_modules[@]}"; do
  read -r name path dir <<<"$entry"
  rm -rf "$out/$name"
  mkdir -p "$out/$name"
  rsync -a --include '*/' --include '*.swift' --exclude '*' "$src/$path/$dir/" "$out/$name/"
done

for entry in "${objc_modules[@]}"; do
  read -r name path dir headers <<<"$entry"
  rm -rf "$out/$name"
  mkdir -p "$out/$name/include/$name"
  rsync -a --include '*.m' --include '*.mm' --include '*.c' --exclude '*' "$src/$path/$dir/" "$out/$name/"
  rsync -a --include '*.h' --exclude '*' "$src/$path/$headers/" "$out/$name/include/$name/"
done

for entry in "${objc_trees[@]}"; do
  read -r name path headers dirs <<<"$entry"
  rm -rf "$out/$name"
  mkdir -p "$out/$name/include/$name"
  for dir in $dirs; do
    rsync -a --include '*/' --include '*.m' --include '*.mm' --include '*.c' --include '*.h' --exclude '*' "$src/$path/$dir/" "$out/$name/"
  done
  rsync -a --include '*.h' --exclude '*' "$src/$path/$headers/" "$out/$name/include/$name/"
done

for entry in "${trees[@]}"; do
  read -r name path <<<"$entry"
  rm -rf "$out/$name"
  mkdir -p "$out/$name"
  rsync -a --exclude 'BUILD' --exclude 'tests' --exclude 'CMakeLists.txt' "$src/../$path/" "$out/$name/"
done

# Telegram's strings, as its build generates them from its English strings
# file (Telegram/BUILD, GeneratedPresentationStrings): the module, and the
# data file it reads from the app's bundle.
rm -rf "$out/PresentationStrings"
mkdir -p "$out/PresentationStrings/include/PresentationStrings" "$here/ios/OpenProgram/Telegram"
python3 "$src/../build-system/GenerateStrings/GenerateStrings.py" \
  --source="$src/../Telegram/Telegram-iOS/en.lproj/Localizable.strings" \
  --outImplementation="$out/PresentationStrings/PresentationStrings.m" \
  --outHeader="$out/PresentationStrings/include/PresentationStrings/PresentationStrings.h" \
  --outData="$here/ios/OpenProgram/Telegram/PresentationStrings.data" >/dev/null

# What Telegram's app target carries besides its modules: its UIApplication
# class and the resources its code loads from the app's bundle.
"$here/scripts/vendor-telegram-resources.sh" "$src/.."

# AsyncDisplayKit keeps its own layout: private headers beside the
# sources, the public ones under PublicHeaders/AsyncDisplayKit.
rm -rf "$out/AsyncDisplayKit"
rsync -a "$src/AsyncDisplayKit/Source/" "$out/AsyncDisplayKit/"
cp "$src/AsyncDisplayKit/LICENSE" "$kit/LICENSE.AsyncDisplayKit"

# tlottie: its C header beside Telegram's binding, and the library for the
# phone and the simulator, with the features and flags of Telegram's
# submodules/tlottie/BUILD.
if [[ -n "$tlottie" ]]; then
  mkdir -p "$kit/Binaries"
  cp "$tlottie/include/tlottie.h" "$kit/Binaries/tlottie.h"
  for target in aarch64-apple-ios aarch64-apple-ios-sim; do
    rustup target add "$target" >/dev/null
    (cd "$tlottie" && IPHONEOS_DEPLOYMENT_TARGET=17.0 \
      RUSTFLAGS="-Copt-level=3 -Ccodegen-units=1 -Cpanic=abort" \
      cargo rustc --quiet --lib --release --no-default-features --features cpu,std,c-api \
        --crate-type staticlib --target "$target")
  done
  rm -rf "$kit/Binaries/tlottie.xcframework"
  xcodebuild -quiet -create-xcframework \
    -library "$tlottie/target/aarch64-apple-ios/release/libtlottie.a" \
    -library "$tlottie/target/aarch64-apple-ios-sim/release/libtlottie.a" \
    -output "$kit/Binaries/tlottie.xcframework"
  cp "$tlottie/LICENSE" "$kit/LICENSE.tlottie"
fi
cp "$kit/Binaries/tlottie.h" "$out/TLottieBinding/"

# The few lines the SDK this app builds with cannot compile (APIs newer
# than it), as patches over the copy.
for patch in "$kit"/Patches/*.patch; do
  [[ -e "$patch" ]] && patch -s -p1 -d "$kit" <"$patch"
done

# This app's files beside Telegram's in the core (Replacements/<module>, as
# vendor_telegram_modules.py does for the modules it copies).
if [[ -d "$kit/Replacements/TelegramCore" ]]; then
  rsync -a "$kit/Replacements/TelegramCore/" "$out/TelegramCore/"
fi
if [[ -f "$kit/Patches/Modules/TelegramCore.patch" ]]; then
  patch -p1 -s --no-backup-if-mismatch -d "$out/TelegramCore" -i "$kit/Patches/Modules/TelegramCore.patch"
fi

# Every other module, by Telegram's own BUILD files.
python3 "$here/scripts/vendor_telegram_modules.py" "$src/.."

if [[ -e "$src/../.git" ]]; then
  git -C "$src/.." rev-parse HEAD >"$kit/UPSTREAM"
else
  cp "$src/../COMMIT" "$kit/UPSTREAM"
fi
# What the copy was made from and by: testflight.sh copies again when this
# no longer matches (stamp.sh).
bash "$here/scripts/stamp.sh" >"$out/.stamp"
echo "copied Telegram iOS $(cut -c1-9 "$kit/UPSTREAM") into $out"
