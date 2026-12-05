import Foundation
import Display
import AccountContext
import TelegramCore

public enum OpenProgramPeerHooks {
    public struct ChatSummary {
        public let isTopic: Bool
        public let model: String
        public let permission: String
        public let changes: String

        public init(isTopic: Bool, model: String, permission: String, changes: String) {
            self.isTopic = isTopic
            self.model = model
            self.permission = permission
            self.changes = changes
        }
    }

    public static var openServerSettings: ((AccountContext, NavigationController) -> Void)?
    public static var openChatTurnSettings: ((AccountContext, NavigationController, EnginePeer.Id, Int64?) -> Void)?
    public static var openChatChanges: ((AccountContext, NavigationController, EnginePeer.Id, Int64?) -> Void)?
    public static var openChatFiles: ((AccountContext, NavigationController, EnginePeer.Id, Int64?) -> Void)?
    public static var chatSummary: ((EnginePeer.Id, Int64?) -> ChatSummary?)?
    public static var isChinese: (() -> Bool)?
}
