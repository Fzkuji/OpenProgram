// Stands in for Telegram's TelegramCore, which the copied interface code
// reaches but this app has none of (TelegramKit/Package.swift). Each type
// keeps the declaration the copied code uses (its cases, members and
// initialisers, as in TelegramCore's SyncCore); none of them talks to a
// server or stores anything.
import Foundation
import SwiftSignalKit

// SyncCore_TelegramTheme.swift
public enum TelegramBaseTheme: Int32, Codable {
    case classic
    case day
    case night
    case tinted
}

// SyncCore_TelegramWallpaper.swift
public struct WallpaperSettings: Codable, Equatable {
    public var blur: Bool
    public var motion: Bool
    public var colors: [UInt32]
    public var intensity: Int32?
    public var rotation: Int32?
    public var emoticon: String?

    public init(blur: Bool = false, motion: Bool = false, colors: [UInt32] = [], intensity: Int32? = nil, rotation: Int32? = nil, emoticon: String? = nil) {
        self.blur = blur
        self.motion = motion
        self.colors = colors
        self.intensity = intensity
        self.rotation = rotation
        self.emoticon = emoticon
    }
}

public enum TelegramWallpaper: Equatable {
    public struct Gradient: Equatable {
        public var id: Int64?
        public var colors: [UInt32]
        public var settings: WallpaperSettings

        public init(id: Int64?, colors: [UInt32], settings: WallpaperSettings) {
            self.id = id
            self.colors = colors
            self.settings = settings
        }
    }

    public struct File: Equatable {
        public var id: Int64
        public var accessHash: Int64
        public var isCreator: Bool
        public var isDefault: Bool
        public var isPattern: Bool
        public var isDark: Bool
        public var slug: String
        public var file: TelegramMediaFile
        public var settings: WallpaperSettings

        public init(id: Int64, accessHash: Int64, isCreator: Bool, isDefault: Bool, isPattern: Bool, isDark: Bool, slug: String, file: TelegramMediaFile, settings: WallpaperSettings) {
            self.id = id
            self.accessHash = accessHash
            self.isCreator = isCreator
            self.isDefault = isDefault
            self.isPattern = isPattern
            self.isDark = isDark
            self.slug = slug
            self.file = file
            self.settings = settings
        }
    }

    case builtin(WallpaperSettings)
    case color(UInt32)
    case gradient(Gradient)
    case image([TelegramMediaImageRepresentation], WallpaperSettings)
    case file(File)
    case emoticon(String)

    public var hasWallpaper: Bool {
        switch self {
        case .color:
            return false
        default:
            return true
        }
    }

    public var settings: WallpaperSettings? {
        switch self {
        case let .builtin(settings), let .image(_, settings):
            return settings
        case let .gradient(gradient):
            return gradient.settings
        case let .file(file):
            return file.settings
        case .color, .emoticon:
            return nil
        }
    }

    public var isPattern: Bool {
        if case let .file(file) = self {
            return file.isPattern
        }
        return false
    }
}

// Media: only what a wallpaper's description names.
public struct PixelDimensions: Equatable {
    public let width: Int32
    public let height: Int32

    public init(width: Int32, height: Int32) {
        self.width = width
        self.height = height
    }
}

public protocol TelegramMediaResource: AnyObject {}

public final class CloudDocumentMediaResource: TelegramMediaResource {
    public let datacenterId: Int
    public let fileId: Int64
    public let accessHash: Int64
    public let size: Int64?
    public let fileReference: Data?
    public let fileName: String?

    public init(datacenterId: Int, fileId: Int64, accessHash: Int64, size: Int64?, fileReference: Data?, fileName: String?) {
        self.datacenterId = datacenterId
        self.fileId = fileId
        self.accessHash = accessHash
        self.size = size
        self.fileReference = fileReference
        self.fileName = fileName
    }
}

public final class CloudDocumentSizeMediaResource: TelegramMediaResource {
    public init(datacenterId: Int32, documentId: Int64, accessHash: Int64, sizeSpec: String, fileReference: Data?) {}
}

public final class TelegramMediaImageRepresentation: Equatable {
    public let dimensions: PixelDimensions
    public let resource: TelegramMediaResource

    public init(dimensions: PixelDimensions, resource: TelegramMediaResource, progressiveSizes: [Int32], immediateThumbnailData: Data?, hasVideo: Bool, isPersonal: Bool) {
        self.dimensions = dimensions
        self.resource = resource
    }

    public static func ==(lhs: TelegramMediaImageRepresentation, rhs: TelegramMediaImageRepresentation) -> Bool {
        return lhs === rhs
    }
}

public enum TelegramMediaFileAttribute {
    case ImageSize(size: PixelDimensions)
    case FileName(fileName: String)
}

public struct MediaId: Hashable {
    public let namespace: Int32
    public let id: Int64

    public init(namespace: Int32, id: Int64) {
        self.namespace = namespace
        self.id = id
    }
}

public enum EngineMedia {
    public typealias Id = MediaId
}

public struct Namespaces {
    public struct Media {
        public static let CloudFile: Int32 = 1
    }
}

public final class TelegramMediaFile: Equatable {
    public let fileId: MediaId
    public let resource: TelegramMediaResource
    public let size: Int64?

    public init(fileId: MediaId, partialReference: Any?, resource: TelegramMediaResource, previewRepresentations: [TelegramMediaImageRepresentation], videoThumbnails: [Any], immediateThumbnailData: Data?, mimeType: String, size: Int64?, attributes: [TelegramMediaFileAttribute], alternativeRepresentations: [Any]) {
        self.fileId = fileId
        self.resource = resource
        self.size = size
    }

    public static func ==(lhs: TelegramMediaFile, rhs: TelegramMediaFile) -> Bool {
        return lhs.fileId == rhs.fileId
    }
}

// The network a theme's wallpapers would be fetched over: this app fetches none.
public final class Network {}

public enum GetWallpaperError {
    case generic
}

public func getWallpaper(network: Network, slug: String) -> Signal<TelegramWallpaper, GetWallpaperError> {
    return .fail(.generic)
}

// A collectible gift a theme can carry.
public final class StarGift {}

// A chat, user or channel. This app shows none of Telegram's.
public struct EnginePeer: Equatable {
    public struct Id: Hashable {
        public let id: Int64
        public init(_ id: Int64) { self.id = id }
    }

    public let id: Id
}

public final class MessageReaction {
    public enum Reaction: Hashable {
        case builtin(String)
        case custom(Int64)
        case stars
    }
}
