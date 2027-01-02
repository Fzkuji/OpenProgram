import AccountContext
import Display
import Foundation
import TelegramCore

/// What `ChatTextInputPanelNode` asks the app to replace the narrow composer's
/// sticker/emoji accessory slot with a native Settings button opening `TurnSettingsController`.
public enum OpenProgramTurnComposer {
    /// Whether this conversation (existing topic or New Chat tab) shows the Turn Settings
    /// button in the narrow composer bar.
    public static var isEnabled: ((EnginePeer.Id, Int64?) -> Bool)?

    /// Localized VoiceOver label for the composer Turn Settings button.
    public static var accessibilityLabel: (() -> String)?

    /// Opens the full Turn Settings modal sheet for `(peerId, threadId)`.
    public static var openSettings: ((
        _ context: AccountContext,
        _ peerId: EnginePeer.Id,
        _ threadId: Int64?,
        _ navigationController: NavigationController?
    ) -> Void)?
}
