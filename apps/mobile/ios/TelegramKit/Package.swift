// swift-tools-version: 5.9
// Telegram iOS's interface layer (GNU GPL v2 or later), copied unchanged by
// apps/mobile/scripts/vendor-telegram-ui.sh; Shims stands in for the parts
// of Telegram the copied code reaches that are its backend.
import PackageDescription

let package = Package(
    name: "TelegramKit",
    platforms: [.iOS(.v17)],
    products: [
        .library(name: "TelegramKit", targets: ["SwiftSignalKit", "Display", "ComponentFlow", "ComponentDisplayAdapters", "GlassBackgroundComponent", "EdgeEffect", "LiquidLens", "TabBarLayout", "TabSelectionRecognizer", "MultilineTextComponent", "BundleIconComponent", "TabBarComponent", "TelegramPresentationData"]),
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
        // Stand-ins for the backend the copied code reaches (Shims/).
        .target(name: "TelegramCore", dependencies: ["SwiftSignalKit"], path: "Shims/TelegramCore"),
        .target(name: "TelegramUIPreferences", dependencies: ["TelegramCore"], path: "Shims/TelegramUIPreferences"),
        .target(name: "AccountContext", dependencies: ["TelegramCore", "SwiftSignalKit"], path: "Shims/AccountContext"),
        .target(name: "AvatarNode", dependencies: ["AsyncDisplayKit", "Display", "TelegramCore", "AccountContext", "TelegramPresentationData"], path: "Shims/AvatarNode"),
        .target(name: "EmojiStatusComponent", dependencies: ["ComponentFlow", "Display", "TelegramCore", "AccountContext"], path: "Shims/EmojiStatusComponent"),
        .target(name: "LottieComponent", dependencies: ["ComponentFlow", "Display"], path: "Shims/LottieComponent"),
        .target(
            name: "TelegramPresentationData",
            dependencies: ["Display", "SwiftSignalKit", "TelegramCore", "TelegramUIPreferences"],
            path: ".",
            sources: ["Sources/TelegramPresentationData", "Shims/TelegramPresentationData"]
        ),
        .target(name: "SearchBarNode", dependencies: ["AccountContext", "ActivityIndicator", "AppBundle", "AsyncDisplayKit", "AvatarNode", "ComponentFlow", "ComponentDisplayAdapters", "Display", "SwiftSignalKit", "TelegramCore", "TelegramPresentationData", "EmojiStatusComponent", "GlassBackgroundComponent"], path: "Sources/SearchBarNode"),
        .target(name: "TabBarComponent", dependencies: ["AppBundle", "ComponentFlow", "BundleIconComponent", "ComponentDisplayAdapters", "MultilineTextComponent", "Display", "SearchBarNode", "TelegramPresentationData", "GlassBackgroundComponent", "LiquidLens", "LottieComponent", "TabBarLayout", "TabSelectionRecognizer", "UIKitRuntimeUtils"], path: "Sources/TabBarComponent"),
    ],
    cxxLanguageStandard: .cxx17
)
