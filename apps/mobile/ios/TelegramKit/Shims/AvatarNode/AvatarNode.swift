// Stands in for Telegram's AvatarNode, which the copied interface code
// reaches but this app has none of (TelegramKit/Package.swift): a peer's
// picture. The node draws nothing; no peer is ever set.
import Foundation
import UIKit
import AsyncDisplayKit
import Display
import TelegramCore
import AccountContext
import TelegramPresentationData

public func avatarPlaceholderFont(size: CGFloat) -> UIFont {
    return Font.with(size: size, design: .round, weight: .bold)
}

public enum AvatarNodeClipStyle {
    case none
    case round
    case roundedRect
    case bubble
}

public final class AvatarNode: ASDisplayNode {
    public init(font: UIFont) {
        super.init()
    }

    public func setPeer(context: AccountContext, theme: PresentationTheme, peer: EnginePeer?, clipStyle: AvatarNodeClipStyle = .round, displayDimensions: CGSize) {}
}
