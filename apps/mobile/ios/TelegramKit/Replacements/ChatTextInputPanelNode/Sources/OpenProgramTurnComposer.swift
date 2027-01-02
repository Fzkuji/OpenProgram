import AccountContext
import ContextUI
import Foundation
import SwiftSignalKit
import TelegramCore
import UIKit

/// What `ChatTextInputPanelNode` asks the app to render and control OpenProgram's
/// inline model, harness, thinking effort, and permission chip in the chat composer.
public enum OpenProgramTurnComposer {
    public struct ChipState: Equatable {
        public let modelTitle: String
        public let effortTitle: String
        public let isMax: Bool
        public let accessibilityLabel: String

        public init(modelTitle: String, effortTitle: String, isMax: Bool, accessibilityLabel: String) {
            self.modelTitle = modelTitle
            self.effortTitle = effortTitle
            self.isMax = isMax
            self.accessibilityLabel = accessibilityLabel
        }
    }

    /// Emits whenever any chat's or new-chat draft's turn settings change.
    public static let changed = ValuePipe<Void>()

    /// Whether this conversation (existing topic or New Chat tab) shows OpenProgram's composer controls.
    public static var isEnabled: ((EnginePeer.Id, Int64?) -> Bool)?

    /// Current chip presentation for `(peerId, threadId)`, read synchronously from `TelegramGlance`.
    public static var chip: ((EnginePeer.Id, Int64?) -> ChipState?)?

    /// Creates the Liquid Glass context menu anchored to `sourceView` for `(peerId, threadId)`.
    public static var makeMenu: ((
        _ context: AccountContext,
        _ peerId: EnginePeer.Id,
        _ threadId: Int64?,
        _ sourceView: UIView,
        _ dismissDelay: @escaping () -> Double,
        _ requestImmediateLayout: @escaping () -> Void
    ) -> ContextController?)?
}
