// Stands in for Telegram's EmojiStatusComponent, which the copied interface
// code reaches but this app has none of (TelegramKit/Package.swift): an
// animated custom emoji. It draws nothing.
import Foundation
import UIKit
import ComponentFlow
import Display
import TelegramCore
import AccountContext

public final class EmojiStatusComponent: Component {
    public enum AnimationContent {
        case file(file: TelegramMediaFile)
    }

    public enum LoopMode {
        case forever
        case count(Int)
    }

    public enum Content {
        case animation(content: AnimationContent, size: CGSize, placeholderColor: UIColor, themeColor: UIColor?, loopMode: LoopMode)
    }

    public init(context: AccountContext, animationCache: AnyObject, animationRenderer: AnyObject, content: Content, isVisibleForAnimations: Bool, useSharedAnimation: Bool, action: (() -> Void)?, emojiFileUpdated: ((TelegramMediaFile?) -> Void)?) {}

    public static func ==(lhs: EmojiStatusComponent, rhs: EmojiStatusComponent) -> Bool {
        return lhs === rhs
    }

    public final class View: UIView {
        func update(component: EmojiStatusComponent, availableSize: CGSize) -> CGSize {
            return availableSize
        }
    }

    public func makeView() -> View {
        return View()
    }

    public func update(view: View, availableSize: CGSize, state: EmptyComponentState, environment: Environment<Empty>, transition: ComponentTransition) -> CGSize {
        return view.update(component: self, availableSize: availableSize)
    }
}
