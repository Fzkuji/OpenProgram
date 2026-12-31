import Foundation
import Display
import AccountContext
import TelegramCore
import AvatarNode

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

    /// A computer a project is on; `hasChoice`: it can be shown apart from
    /// the others, or be the same as another project.
    public struct ProjectComputer {
        public let id: String
        public let name: String
        public let state: String
        public let folder: String
        public let hasChoice: Bool

        public init(id: String, name: String, state: String, folder: String, hasChoice: Bool) {
            self.id = id
            self.name = name
            self.state = state
            self.folder = folder
            self.hasChoice = hasChoice
        }
    }

    /// Empty as long as one computer is paired.
    public static var projectComputers: ((EnginePeer.Id) -> [ProjectComputer])?
    public static var openProjectComputer: ((AccountContext, NavigationController, EnginePeer.Id, String) -> Void)?
    public static var openServerSettings: ((AccountContext, NavigationController) -> Void)?
    public static var openChatTurnSettings: ((AccountContext, NavigationController, EnginePeer.Id, Int64?) -> Void)?
    public static var openChatChanges: ((AccountContext, NavigationController, EnginePeer.Id, Int64?) -> Void)?
    public static var openChatFiles: ((AccountContext, NavigationController, EnginePeer.Id, Int64?) -> Void)?
    public static var openArchivedChats: ((AccountContext, NavigationController, EnginePeer.Id) -> Void)?
    public static var chatSummary: ((EnginePeer.Id, Int64?) -> ChatSummary?)?
    public static var isChinese: (() -> Bool)?

    public static func setAgentAvatarLookup(
        _ lookup: @escaping (Int64) -> (id: String, about: String, alwaysOn: Bool, avatarKind: String?, avatarShape: String?, avatarColor: String?, avatarFile: String?)?
    ) {
        OpenProgramAgentAvatar.lookup = { userId in
            guard let item = lookup(userId) else {
                return nil
            }
            return OpenProgramAgentAvatarSnapshot(
                id: item.id,
                about: item.about,
                alwaysOn: item.alwaysOn,
                avatarKind: item.avatarKind,
                avatarShape: item.avatarShape,
                avatarColor: item.avatarColor,
                avatarFile: item.avatarFile
            )
        }
    }
}
