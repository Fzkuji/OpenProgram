// Stands in for Telegram's LottieComponent, which the copied interface code
// reaches (TelegramKit/Package.swift). Telegram's renders with tlottie, a
// Rust library this app does not build yet; the app's tab items carry
// Telegram's still icons instead of animation names, so nothing here is
// shown.
import Foundation
import UIKit
import ComponentFlow
import Display

public final class LottieComponent: Component {
    public class Content: Equatable {
        public static func ==(lhs: Content, rhs: Content) -> Bool {
            return lhs === rhs
        }
    }

    public final class AppBundleContent: Content {
        public let name: String

        public init(name: String) {
            self.name = name
        }
    }

    public enum StartingPosition {
        case begin
        case end
        case fraction(Double)
    }

    public let content: Content
    public let size: CGSize?

    public init(content: Content, color: UIColor? = nil, placeholderColor: UIColor? = nil, startingPosition: StartingPosition = .end, size: CGSize? = nil, renderingScale: CGFloat? = nil, loop: Bool = false, playOnce: ActionSlot<Void>? = nil) {
        self.content = content
        self.size = size
    }

    public static func ==(lhs: LottieComponent, rhs: LottieComponent) -> Bool {
        return lhs.content == rhs.content && lhs.size == rhs.size
    }

    public final class View: UIView {
        public func playOnce(delay: Double = 0.0, force: Bool = false, completion: (() -> Void)? = nil) {}
    }

    public func makeView() -> View {
        return View()
    }

    public func update(view: View, availableSize: CGSize, state: EmptyComponentState, environment: Environment<Empty>, transition: ComponentTransition) -> CGSize {
        return self.size ?? availableSize
    }
}
