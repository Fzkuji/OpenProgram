// The few values of Telegram's API the files under test name, so they build
// without Telegram's source (apps/mobile/ios/TelegramKit is not in the repository).

public enum Api {
    public enum UserStatus {
        case userStatusEmpty
    }

    public enum MessageMedia {
        case messageMediaEmpty
    }

    public struct User {}
    public struct Chat {}

    public enum Update {
        public struct Status {
            public init(userId: Int64, status: UserStatus) {}
        }

        public struct ServiceNotification {
            public let flags: Int32
            public let message: String

            public init(flags: Int32, inboxDate: Int32?, type: String, message: String, media: MessageMedia, entities: [Int]) {
                self.flags = flags
                self.message = message
            }
        }

        case updateUserStatus(Status)
        case updateServiceNotification(ServiceNotification)
    }

    public enum Updates {
        public struct Batch {
            public let updates: [Update]

            public init(updates: [Update], users: [User], chats: [Chat], date: Int32, seq: Int32) {
                self.updates = updates
            }
        }

        case updates(Batch)
    }
}
