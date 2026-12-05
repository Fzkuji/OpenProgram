// swift-tools-version: 5.9
// Telegram iOS's interface layer (GNU GPL v2 or later), copied unchanged by
// apps/mobile/scripts/vendor-telegram-ui.sh; Shims stands in for the parts
// of Telegram the copied code reaches that are its backend.
import Foundation
import PackageDescription

let package = Package(
    name: "TelegramKit",
    platforms: [.iOS(.v17)],
    products: [
        .library(name: "TelegramKit", targets: ["SwiftSignalKit", "Display", "ComponentFlow", "ComponentDisplayAdapters", "GlassBackgroundComponent", "EdgeEffect", "LiquidLens", "TabBarLayout", "TabSelectionRecognizer", "MultilineTextComponent", "BundleIconComponent", "TabBarComponent", "TelegramPresentationData", "NavigationBarNode", "TabBarUI", "Postbox", "FlatBuffers"]),
    ],
    targets: [
        .target(
            name: "AsyncDisplayKit",
            path: "Sources/AsyncDisplayKit",
            publicHeadersPath: "PublicHeaders",
            cSettings: [.define("MINIMAL_ASDK"), .headerSearchPath("."), .headerSearchPath("PublicHeaders/AsyncDisplayKit")],
            cxxSettings: [.define("MINIMAL_ASDK"), .headerSearchPath("."), .headerSearchPath("PublicHeaders/AsyncDisplayKit")],
            linkerSettings: [.linkedFramework("CoreMedia"), .linkedFramework("CoreText")]
        ),
        .target(name: "ObjCRuntimeUtils", path: "Sources/ObjCRuntimeUtils", cSettings: [.headerSearchPath("include/ObjCRuntimeUtils")]),
        .target(name: "UIKitRuntimeUtils", dependencies: ["AsyncDisplayKit", "ObjCRuntimeUtils"], path: "Sources/UIKitRuntimeUtils", cSettings: [.headerSearchPath("include/UIKitRuntimeUtils")]),
        .target(name: "AppBundle", path: "Sources/AppBundle", cSettings: [.headerSearchPath("include/AppBundle")]),
        .target(name: "MeshTransformApi", path: "Sources/MeshTransformApi", cSettings: [.headerSearchPath("include/MeshTransformApi")]),
        .target(name: "SwiftSignalKit", path: "Sources/SwiftSignalKit"),
        .target(name: "Markdown", path: "Sources/Markdown"),
        .target(name: "Display", dependencies: ["ObjCRuntimeUtils", "UIKitRuntimeUtils", "AppBundle", "SwiftSignalKit", "Markdown", "AsyncDisplayKit"], path: "Sources/Display"),
        .target(name: "ComponentFlow", dependencies: ["Display", "UIKitRuntimeUtils"], path: "Sources/ComponentFlow"),
        .target(name: "ComponentDisplayAdapters", dependencies: ["ComponentFlow", "Display"], path: "Sources/ComponentDisplayAdapters"),
        .target(name: "MultilineTextComponent", dependencies: ["ComponentFlow", "Display", "Markdown"], path: "Sources/MultilineTextComponent"),
        .target(name: "BundleIconComponent", dependencies: ["AppBundle", "ComponentFlow", "Display"], path: "Sources/BundleIconComponent"),
        .target(name: "MeshTransform", dependencies: ["MeshTransformApi"], path: "Sources/MeshTransform"),
        .target(name: "GlassBackgroundComponent", dependencies: ["AppBundle", "ComponentFlow", "ComponentDisplayAdapters", "Display", "MeshTransform", "UIKitRuntimeUtils"], path: "Sources/GlassBackgroundComponent"),
        .target(name: "EdgeEffect", dependencies: ["ComponentFlow", "ComponentDisplayAdapters", "Display", "GlassBackgroundComponent"], path: "Sources/EdgeEffect"),
        .target(name: "LiquidLens", dependencies: ["ComponentFlow", "Display", "GlassBackgroundComponent"], path: "Sources/LiquidLens"),
        .target(name: "TabSelectionRecognizer", path: "Sources/TabSelectionRecognizer"),
        .target(name: "TabBarLayout", dependencies: ["Display"], path: "Sources/TabBarLayout"),
        .target(name: "ActivityIndicator", dependencies: ["Display", "AsyncDisplayKit"], path: "Sources/ActivityIndicator"),
        // Telegram's store and the models kept in it, as the copied
        // interface code reads them. Nothing is signed in: the app fills the
        // models from its own data.
        .target(name: "MurMurHash32", path: "Sources/MurMurHash32", cSettings: [.headerSearchPath("include/MurMurHash32")]),
        .target(name: "Crc32", path: "Sources/Crc32", cSettings: [.headerSearchPath("include/Crc32")]),
        .target(name: "StringTransliteration", path: "Sources/StringTransliteration", cSettings: [.headerSearchPath("include/StringTransliteration")]),
        .target(name: "DarwinDirStat", path: "Sources/DarwinDirStat", cSettings: [.headerSearchPath("include/DarwinDirStat")]),
        .target(name: "CryptoUtils", path: "Sources/CryptoUtils", cSettings: [.headerSearchPath("include/CryptoUtils")]),
        .target(
            name: "sqlcipher",
            path: "Sources/sqlcipher",
            cSettings: [
                .headerSearchPath("include/sqlcipher"),
                .define("SQLITE_HAS_CODEC", to: "1"),
                .define("SQLCIPHER_CRYPTO_CC", to: "1"),
                .define("SQLITE_EXTRA_INIT", to: "sqlcipher_extra_init"),
                .define("SQLITE_EXTRA_SHUTDOWN", to: "sqlcipher_extra_shutdown"),
                .define("SQLITE_THREADSAFE", to: "1"),
                .define("SQLITE_TEMP_STORE", to: "2"),
                .define("SQLITE_ENABLE_FTS5", to: "1"),
                .define("HAVE_USLEEP", to: "1"),
                .define("SQLITE_DEFAULT_MEMSTATUS", to: "0"),
                .define("SQLITE_OMIT_LOAD_EXTENSION", to: "1"),
                .define("SQLITE_OMIT_DECLTYPE", to: "1"),
                .define("SQLITE_OMIT_PROGRESS_CALLBACK", to: "1"),
                .define("SQLITE_OMIT_DEPRECATED", to: "1"),
                .define("NDEBUG", to: "1"),
                .define("SQLITE_MAX_MMAP_SIZE", to: "0"),
            ]
        ),
        .target(name: "ManagedFile", dependencies: ["SwiftSignalKit"], path: "Sources/ManagedFile"),
        .target(name: "RangeSet", path: "Sources/RangeSet"),
        // Telegram's message store checks, in a debug build only, that within
        // one chat a later message has a larger id; the build Telegram ships
        // sorts by id instead (imported histories break the rule there too).
        // A project's chats each own a block of their forum's ids, so the
        // forum read as one chat breaks it, and a debug build takes the
        // shipped build's path: the module is optimised in every build (this
        // Swift drops the check only then, whatever -assert-config says).
        .target(name: "Postbox", dependencies: ["Crc32", "CryptoUtils", "DarwinDirStat", "ManagedFile", "MurMurHash32", "RangeSet", "StringTransliteration", "SwiftSignalKit", "sqlcipher"], path: "Sources/Postbox", swiftSettings: [.unsafeFlags(["-O"])]),
        .target(name: "FlatBuffers", path: "Sources/FlatBuffers"),
        .target(name: "PresentationStrings", dependencies: ["AppBundle", "NumberPluralizationForm"], path: "Sources/PresentationStrings", cSettings: [.headerSearchPath("include/PresentationStrings")]),
        .target(name: "FlatSerialization", dependencies: ["FlatBuffers"], path: "Sources/FlatSerialization"),
        .target(name: "EncryptionProvider", path: "Sources/EncryptionProvider"),
        .target(
            name: "MtProtoKit",
            dependencies: ["EncryptionProvider"],
            path: "Sources/MtProtoKit",
            cSettings: [.headerSearchPath("."), .headerSearchPath("include/MtProtoKit")],
            linkerSettings: [.linkedFramework("Security"), .linkedFramework("SystemConfiguration"), .linkedFramework("CFNetwork"), .linkedLibrary("z")]
        ),
        .target(name: "NetworkLogging", dependencies: ["MtProtoKit"], path: "Sources/NetworkLogging"),
        .target(name: "LegacyReachability", path: "Sources/LegacyReachability"),
        .target(name: "Reachability", dependencies: ["LegacyReachability", "SwiftSignalKit"], path: "Sources/Reachability"),
        .target(name: "Emoji", path: "Sources/Emoji"),
        .target(name: "MediaPreuploadRegistry", dependencies: ["SwiftSignalKit"], path: "Sources/MediaPreuploadRegistry"),
        .target(name: "CloudData", dependencies: ["EncryptionProvider", "MtProtoKit", "SwiftSignalKit"], path: "Sources/CloudData"),
        .target(name: "WebProxyTransport", dependencies: ["MtProtoKit", "SwiftSignalKit"], path: "Sources/WebProxyTransport"),
        .target(
            name: "TelegramApiObjC",
            path: "Sources/TelegramApiObjC",
            cSettings: [.headerSearchPath("."), .unsafeFlags(["-fno-objc-arc"])],
            linkerSettings: [.linkedLibrary("z")]
        ),
        .target(name: "TelegramApi", dependencies: ["TelegramApiObjC"], path: "Sources/TelegramApi"),
        // The Lean sync core TelegramCore's state runs on, and its runtime
        // (third-party/lean-runtime), with the settings of their own
        // Package.swift.
        .target(
            name: "LeanUV",
            path: "Sources/LeanRuntime/libuv",
            sources: ["src"],
            publicHeadersPath: "include",
            cSettings: [
                .headerSearchPath("src"),
                .define("_DARWIN_UNLIMITED_SELECT", to: "1"),
                .define("_DARWIN_USE_64_BIT_INODE", to: "1"),
                .define("_FILE_OFFSET_BITS", to: "64"),
                .define("_LARGEFILE_SOURCE"),
                .unsafeFlags(["-O3", "-DNDEBUG", "-std=gnu90", "-fvisibility=hidden", "-fno-strict-aliasing", "-w"]),
            ]
        ),
        .target(
            name: "LeanMimalloc",
            path: "Sources/LeanRuntime/mimalloc",
            sources: ["lean_static.cpp"],
            publicHeadersPath: "include",
            cxxSettings: [
                .define("MI_SHARED_LIB"),
                .define("MI_SHARED_LIB_EXPORT"),
                .define("MI_WIN_NOREDIRECT"),
                .define("MI_SECURE", to: "0"),
                .unsafeFlags(["-O3", "-DNDEBUG", "-w"]),
            ]
        ),
        .target(
            name: "LeanRuntime",
            dependencies: ["LeanUV", "LeanMimalloc"],
            path: "Sources/LeanRuntime/lean",
            sources: ["runtime"],
            publicHeadersPath: "include",
            cxxSettings: [
                .headerSearchPath("."),
                .define("LEAN_EXPORTING"),
                .define("LEAN_MULTI_THREAD"),
                .define("__CLANG__"),
                .unsafeFlags(["-std=c++20", "-O3", "-DNDEBUG", "-fvisibility=hidden", "-fvisibility-inlines-hidden", "-ffp-contract=off", "-w"]),
            ],
            linkerSettings: [.linkedLibrary("c++")]
        ),
        .target(
            name: "LeanSyncCoreC",
            dependencies: ["LeanRuntime"],
            path: "Sources/LeanSyncCoreC",
            sources: ["src"],
            publicHeadersPath: "include",
            cSettings: [
                .headerSearchPath("include"),
                .unsafeFlags(["-O3", "-DNDEBUG", "-fstack-clash-protection", "-ffp-contract=off", "-w"]),
            ]
        ),
        .target(
            name: "TelegramCore",
            dependencies: ["CloudData", "CryptoUtils", "DarwinDirStat", "Emoji", "EncryptionProvider", "FlatBuffers", "FlatSerialization", "LeanSyncCoreC", "ManagedFile", "MediaPreuploadRegistry", "MtProtoKit", "MurMurHash32", "NetworkLogging", "Postbox", "RangeSet", "Reachability", "SwiftSignalKit", "TelegramApi", "WebProxyTransport"],
            path: "Sources/TelegramCore",
            swiftSettings: [.define("TELEGRAM_NEWS_FEED_API"), .define("TELEGRAM_BOT_PROFILE_WIDGET_API")]
        ),
        // Lottie: tlottie (Rust, Binaries/ built by the vendor script), its
        // binding, and the component that plays an animation.
        .binaryTarget(name: "tlottie", path: "Binaries/tlottie.xcframework"),
        // Telegram's wallet engine (Rust, built by the vendor script): the
        // archive its BUILD's `wallet_engine` wraps. Its bindings are copied
        // with the other modules.
        .binaryTarget(name: "wallet_engine", path: "Binaries/wallet_engine.xcframework"),
        .target(name: "TLottieBinding", dependencies: ["tlottie"], path: "Sources/TLottieBinding", cxxSettings: [.headerSearchPath("."), .headerSearchPath("include")]),
        .target(name: "GZip", path: "Sources/GZip", cSettings: [.headerSearchPath("include/GZip")], linkerSettings: [.linkedLibrary("z")]),
        .target(name: "HierarchyTrackingLayer", dependencies: ["Display"], path: "Sources/HierarchyTrackingLayer"),
        .target(name: "GenerateStickerPlaceholderImage", dependencies: ["Display"], path: "Sources/GenerateStickerPlaceholderImage"),
        .target(name: "LottieBinding", dependencies: ["TLottieBinding"], path: "Sources/LottieBinding"),
        .target(name: "LottieComponent", dependencies: ["Display", "ComponentFlow", "HierarchyTrackingLayer", "LottieBinding", "SwiftSignalKit", "AppBundle", "GZip", "GenerateStickerPlaceholderImage"], path: "Sources/LottieComponent"),
        .target(name: "SearchBarNode", dependencies: ["AccountContext", "ActivityIndicator", "AppBundle", "AsyncDisplayKit", "AvatarNode", "ComponentFlow", "ComponentDisplayAdapters", "Display", "SwiftSignalKit", "TelegramCore", "TelegramPresentationData", "EmojiStatusComponent", "GlassBackgroundComponent"], path: "Sources/SearchBarNode"),
        .target(name: "SideColumnLayout", dependencies: ["Display"], path: "Sources/SideColumnLayout"),
        .target(name: "MoreHeaderButton", dependencies: ["AsyncDisplayKit", "ComponentFlow", "Display", "LottieComponent"], path: "Sources/MoreHeaderButton"),
        .target(name: "NavigationBarComponent", dependencies: ["AppBundle", "AsyncDisplayKit", "ComponentFlow", "Display", "GlassBackgroundComponent", "MoreHeaderButton", "SideColumnLayout"], path: "Sources/NavigationBarComponent"),
        .target(name: "NavigationBarNode", dependencies: ["AsyncDisplayKit", "ComponentFlow", "Display", "EdgeEffect", "GlassBackgroundComponent", "NavigationBarComponent", "SideColumnLayout"], path: "Sources/NavigationBarNode"),
        .target(name: "PlainButtonComponent", dependencies: ["ComponentFlow", "Display"], path: "Sources/PlainButtonComponent"),
        .target(name: "GlassControls", dependencies: ["BundleIconComponent", "ComponentFlow", "Display", "GlassBackgroundComponent", "LottieComponent", "MultilineTextComponent", "PlainButtonComponent", "TelegramPresentationData"], path: "Sources/GlassControls"),
        .target(name: "TabBarUI", dependencies: ["AnimatedStickerNode", "AsyncDisplayKit", "ComponentFlow", "ComponentDisplayAdapters", "Display", "GlassControls", "SwiftSignalKit", "TabBarComponent", "TabBarLayout", "TelegramAnimatedStickerNode", "TelegramPresentationData", "UIKitRuntimeUtils"], path: "Sources/TabBarUI"),
        .target(name: "TabBarComponent", dependencies: ["AppBundle", "ComponentFlow", "BundleIconComponent", "ComponentDisplayAdapters", "MultilineTextComponent", "Display", "SearchBarNode", "TelegramPresentationData", "GlassBackgroundComponent", "LiquidLens", "LottieComponent", "TabBarLayout", "TabSelectionRecognizer", "UIKitRuntimeUtils"], path: "Sources/TabBarComponent"),
    ],
    cxxLanguageStandard: .cxx17
)

// The modules copied by Telegram's own BUILD files
// (apps/mobile/scripts/vendor_telegram_modules.py), as Modules.json lists
// them. The line under this one is that file's digest, written by the script.
// Modules.json e1031b3a35040ef2
struct CopiedModule: Decodable {
    let name: String
    let path: String
    let kind: String
    let dependencies: [String]
    let defines: [String]
    let includes: [String]
    let frameworks: [String]
    let libraries: [String]
    let flags: [String]
    let swiftFlags: [String]
    let resources: [String]
    let searchPaths: [String]
    let linkerFlags: [String]
}

let copiedModules: [CopiedModule] = {
    let url = URL(fileURLWithPath: #filePath).deletingLastPathComponent().appendingPathComponent("Modules.json")
    guard let data = try? Data(contentsOf: url) else { return [] }
    return try! JSONDecoder().decode([CopiedModule].self, from: data)
}()

func define(_ value: String) -> (String, String?) {
    let parts = value.split(separator: "=", maxSplits: 1).map(String.init)
    return (parts[0], parts.count > 1 ? parts[1] : nil)
}

// Telegram builds with a newer Xcode (its versions.json), whose type checker
// gets through expressions this one gives up on at its default limits.
let typeCheckerLimits: SwiftSetting = .unsafeFlags(["-Xfrontend", "-solver-scope-threshold=100000000", "-Xfrontend", "-solver-memory-threshold", "-Xfrontend", "4000000000"])

// In an optimized build this Xcode's copy propagation fails its own ownership
// check on these modules and stops the compiler; Telegram's Xcode does not.
// They are compiled without that pass.
let optimizerLimits: [String: SwiftSetting] = [
    "RichTextEngineEditor": .unsafeFlags(["-Xfrontend", "-enable-copy-propagation=false"]),
    "ShareScreen": .unsafeFlags(["-Xfrontend", "-enable-copy-propagation=false"]),
]

for module in copiedModules {
    let dependencies = module.dependencies.map { Target.Dependency.byName(name: $0) }
    let linker = module.frameworks.map { LinkerSetting.linkedFramework($0) } + module.libraries.map { LinkerSetting.linkedLibrary($0) } + (module.linkerFlags.isEmpty ? [] : [.unsafeFlags(module.linkerFlags)])
    if module.kind == "swift" {
        package.targets.append(.target(
            name: module.name,
            dependencies: dependencies,
            path: module.path,
            resources: module.resources.map { .process($0) },
            swiftSettings: module.defines.map { .define(define($0).0) } + (module.swiftFlags.isEmpty ? [] : [.unsafeFlags(module.swiftFlags)]) + [typeCheckerLimits] + (optimizerLimits[module.name].map { [$0] } ?? []),
            linkerSettings: linker
        ))
    } else {
        var settings: [CSetting] = [.headerSearchPath(".")]
        settings += (module.includes + module.searchPaths).map { .headerSearchPath($0) }
        settings += module.defines.map { value in
            let (name, to) = define(value)
            return to.map { .define(name, to: $0) } ?? .define(name)
        }
        // A C++ standard is for the module's C++ files: the compiler refuses
        // it for an Objective-C file beside them.
        let standard = module.flags.filter { $0.hasPrefix("-std=") && $0.contains("++") }
        let flags = module.flags.filter { !standard.contains($0) }
        if !flags.isEmpty { settings.append(.unsafeFlags(flags)) }
        var cxx: [CXXSetting] = [.headerSearchPath(".")]
        cxx += (module.includes + module.searchPaths).map { .headerSearchPath($0) }
        if !standard.isEmpty { cxx.append(.unsafeFlags(standard)) }
        package.targets.append(.target(
            name: module.name,
            dependencies: dependencies,
            path: module.path,
            publicHeadersPath: module.includes.first ?? ".",
            cSettings: settings,
            cxxSettings: cxx,
            linkerSettings: linker
        ))
    }
}
package.products = [.library(name: "TelegramKit", targets: package.targets.filter { $0.type == .regular }.map { $0.name })]
