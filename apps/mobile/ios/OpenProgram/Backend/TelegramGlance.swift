import Foundation

/// What Telegram's screens ask on the main thread, as the server's queue said
/// it last: the main thread does not wait for that queue, which may be busy
/// with a long conversation.
enum TelegramGlance {
    struct Computer {
        let id: String
        let name: String
        let isDemo: Bool
        /// Messages that wait for it.
        let waiting: Int
    }

    /// A computer a project is on.
    struct Home {
        let computer: String
        let name: String
        let state: String
        let folder: String
        let hasChoice: Bool
    }

    /// How a chat's next turn runs, as its info and composer chip say it.
    struct Settings: Equatable {
        let harness: String
        let provider: String
        let model: String
        let effort: String
        let permission: String
        let worktree: TelegramWorktree?

        init(_ settings: TelegramWorld.Chat.ChatSettings) {
            self.harness = settings.harness
            self.provider = settings.provider
            self.model = settings.model
            self.effort = settings.thinkingEffort
            self.permission = settings.permissionMode
            self.worktree = settings.worktree
        }
    }

    private static let lock = NSLock()
    private static var heldComputers: [Computer] = []
    /// By forum; empty while one computer is paired.
    private static var heldHomes: [Int64: [Home]] = [:]
    /// The names of the person's own devices, by their number on the Devices screen (`MyDevices`).
    private static var heldDevices: [Int64: String] = [:]
    private static var lost: Set<Int64> = []
    /// By where the chat's topic is counted, then by topic.
    private static var heldSettings: [Int64: [Int32: Settings]] = [:]
    /// New-chat turn settings, keyed by `TelegramCatalogue.Row.key`.
    private static var heldDraftSettings: [String: Settings] = [:]
    /// Notified outside `lock` whenever any chat or new-chat turn settings change.
    private static var heldOnSettingsChanged: (() -> Void)?
    static var onSettingsChanged: (() -> Void)? {
        get { self.locked { self.heldOnSettingsChanged } }
        set { self.locked { self.heldOnSettingsChanged = newValue } }
    }

    private static func locked<Value>(_ body: () -> Value) -> Value {
        self.lock.lock()
        defer { self.lock.unlock() }
        return body()
    }

    static var computers: [Computer] {
        return self.locked { self.heldComputers }
    }

    /// Nil: no project has this forum.
    static func homes(of channel: Int64) -> [Home]? {
        return self.locked { self.heldHomes[channel] }
    }

    static func settings(in space: Int64, topic: Int32) -> Settings? {
        return self.locked { self.heldSettings[space]?[topic] }
    }

    static func draftSettings(for rowKey: String) -> Settings? {
        return self.locked { self.heldDraftSettings[rowKey] }
    }

    static var devices: [Int64: String] {
        return self.locked { self.heldDevices }
    }

    /// The person removes the device, and says whether they lost it: the removal itself has no room for that.
    static func lose(_ device: Int64, _ isLost: Bool) {
        self.locked {
            if isLost {
                self.lost.insert(device)
            } else {
                self.lost.remove(device)
            }
        }
    }

    static func takeLost(_ device: Int64) -> Bool {
        return self.locked { self.lost.remove(device) != nil }
    }

    static func say(_ computers: [Computer], _ homes: [Int64: [Home]], _ devices: [Int64: String]) {
        self.locked {
            self.heldDevices = devices
            self.heldComputers = computers
            self.heldHomes = homes
        }
    }

    static func say(_ chat: TelegramWorld.Chat) {
        let settings = Settings(chat.settings)
        let (changed, callback): (Bool, (() -> Void)?) = self.locked {
            let beforeForum = self.heldSettings[chat.channel]?[chat.topic]
            let beforeDirect = self.heldSettings[TelegramIdentity.account]?[chat.direct]
            self.heldSettings[chat.channel, default: [:]][chat.topic] = settings
            self.heldSettings[TelegramIdentity.account, default: [:]][chat.direct] = settings
            return (beforeForum != settings || beforeDirect != settings, self.heldOnSettingsChanged)
        }
        if changed {
            callback?()
        }
    }

    static func sayDraft(_ rowKey: String, _ settings: TelegramWorld.Chat.ChatSettings?) {
        let next = settings.map(Settings.init)
        let (changed, callback): (Bool, (() -> Void)?) = self.locked {
            let before = self.heldDraftSettings[rowKey]
            self.heldDraftSettings[rowKey] = next
            return (before != next, self.heldOnSettingsChanged)
        }
        if changed {
            callback?()
        }
    }

    static func drop(_ chat: TelegramWorld.Chat) {
        let (changed, callback): (Bool, (() -> Void)?) = self.locked {
            let removedForum = self.heldSettings[chat.channel]?.removeValue(forKey: chat.topic) != nil
            let removedDirect = self.heldSettings[TelegramIdentity.account]?.removeValue(forKey: chat.direct) != nil
            return (removedForum || removedDirect, self.heldOnSettingsChanged)
        }
        if changed {
            callback?()
        }
    }
}
