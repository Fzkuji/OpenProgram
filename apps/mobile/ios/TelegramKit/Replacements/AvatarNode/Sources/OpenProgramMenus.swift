import Foundation
import SwiftSignalKit
import TelegramCore

// OpenProgram's file, beside Telegram's (TelegramKit/Replacements/AvatarNode):
// the chat list and the chat both import this module.

/// What Telegram's menus and buttons ask of this app beside what Telegram has.
public enum OpenProgramMenus {
    /// An entry of a message's menu; `icon` is the name of one of Telegram's.
    public struct Item {
        public let title: String
        public let icon: String
        public let action: () -> Void

        public init(title: String, icon: String, action: @escaping () -> Void) {
            self.title = title
            self.icon = icon
            self.action = action
        }
    }

    public static var message: ((EngineMessage.Id) -> Signal<[Item], NoError>)?
    /// Puts the chat of a topic into the computer's archive.
    public static var archive: ((EnginePeer.Id, Int64) -> Void)?
    public static var newProject: (() -> Void)?
}
