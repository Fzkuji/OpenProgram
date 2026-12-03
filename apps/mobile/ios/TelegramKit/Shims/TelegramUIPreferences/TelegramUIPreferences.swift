// Stands in for Telegram's TelegramUIPreferences, which the copied
// interface code reaches but this app has none of (TelegramKit/Package.swift):
// the theme references and base colours as PresentationThemeSettings.swift
// declares them, without their storage.
import Foundation
import UIKit
import TelegramCore

private extension UIColor {
    convenience init(rgb: UInt32) {
        self.init(red: CGFloat((rgb >> 16) & 0xff) / 255.0, green: CGFloat((rgb >> 8) & 0xff) / 255.0, blue: CGFloat(rgb & 0xff) / 255.0, alpha: 1.0)
    }
}

public enum PresentationBuiltinThemeReference: Int32 {
    case dayClassic = 0
    case night = 1
    case day = 2
    case nightAccent = 3
    case neutral = 4
    case neutralNight = 5

    public init(baseTheme: TelegramBaseTheme) {
        switch baseTheme {
            case .classic:
                self = .dayClassic
            case .day:
                self = .day
            case .night:
                self = .night
            case .tinted:
                self = .nightAccent
        }
    }

    public var baseTheme: TelegramBaseTheme {
        switch self {
            case .dayClassic:
                return .classic
            case .day, .neutral:
                return .day
            case .night, .neutralNight:
                return .night
            case .nightAccent:
                return .tinted
        }
    }

    public var isNeutral: Bool {
        return self == .neutral || self == .neutralNight
    }
}

/// A theme made on the device: only its file's id names it here.
public struct PresentationLocalTheme: Equatable {
    public struct Resource: Equatable {
        public let fileId: Int64
    }
    public let title: String
    public let resource: Resource
}

/// A theme from the cloud: only its id and title name it here.
public struct PresentationCloudTheme: Equatable {
    public struct Theme: Equatable {
        public let id: Int64
        public let title: String
    }
    public let theme: Theme
}

public enum PresentationThemeReference: Equatable {
    case builtin(PresentationBuiltinThemeReference)
    case local(PresentationLocalTheme)
    case cloud(PresentationCloudTheme)

    public var index: Int64 {
        let namespace: Int32
        let id: Int32

        func themeId(for id: Int64) -> Int32 {
            var acc: UInt32 = 0
            let low = UInt32(UInt64(bitPattern: id) & (0xffffffff as UInt64))
            let high = UInt32((UInt64(bitPattern: id) >> 32) & (0xffffffff as UInt64))
            acc = (acc &* 20261) &+ high
            acc = (acc &* 20261) &+ low

            return Int32(bitPattern: acc & UInt32(0x7fffffff))
        }

        switch self {
            case let .builtin(reference):
                namespace = 0
                id = reference.rawValue
            case let .local(theme):
                namespace = 1
                id = themeId(for: theme.resource.fileId)
            case let .cloud(theme):
                namespace = 2
                id = themeId(for: theme.theme.id)
        }

        return (Int64(namespace) << 32) | Int64(bitPattern: UInt64(UInt32(bitPattern: id)))
    }
}

public enum PresentationThemeBaseColor: Int32, CaseIterable {
    case blue
    case cyan
    case green
    case pink
    case orange
    case purple
    case red
    case yellow
    case gray
    case black
    case white
    case custom
    case preset
    case theme

    public var color: UIColor {
        let value: UInt32
        switch self {
            case .blue:
                value = 0x0088ff
            case .cyan:
                value = 0x00c2ed
            case .green:
                value = 0x29b327
            case .pink:
                value = 0xeb6ca4
            case .orange:
                value = 0xf08200
            case .purple:
                value = 0x9472ee
            case .red:
                value = 0xd33213
            case .yellow:
                value = 0xedb400
            case .gray:
                value = 0x6d839e
            case .black:
                value = 0x000000
            case .white:
                value = 0xffffff
            case .custom, .preset, .theme:
                return .clear
        }
        return UIColor(rgb: value)
    }
}
