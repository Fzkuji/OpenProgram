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

    /// How a chat's next turn runs, as its info says it.
    struct Settings: Equatable {
        let model: String
        let permission: String

        init(_ settings: TelegramWorld.Chat.ChatSettings) {
            self.model = settings.model
            self.permission = settings.permissionMode
        }
    }

    private static let lock = NSLock()
    private static var heldComputers: [Computer] = []
    /// By forum; empty while one computer is paired.
    private static var heldHomes: [Int64: [Home]] = [:]
    /// By where the chat's topic is counted, then by topic.
    private static var heldSettings: [Int64: [Int32: Settings]] = [:]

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

    static func say(_ computers: [Computer], _ homes: [Int64: [Home]]) {
        self.locked {
            self.heldComputers = computers
            self.heldHomes = homes
        }
    }

    static func say(_ chat: TelegramWorld.Chat) {
        let settings = Settings(chat.settings)
        self.locked {
            self.heldSettings[chat.channel, default: [:]][chat.topic] = settings
            self.heldSettings[TelegramIdentity.account, default: [:]][chat.direct] = settings
        }
    }

    static func drop(_ chat: TelegramWorld.Chat) {
        self.locked {
            self.heldSettings[chat.channel]?[chat.topic] = nil
            self.heldSettings[TelegramIdentity.account]?[chat.direct] = nil
        }
    }
}
