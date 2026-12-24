import Foundation
import TelegramApi

private func value(_ object: TLObjectBacked) -> TelegramAnswer {
    return .value(TelegramResponse.data(object))
}

/// What the person arranged in the lists of this phone and no computer keeps:
/// which rows are on top, and how each tells of a message. A row can stand for
/// several computers, so it is not in what is kept of one of them.
struct TelegramArrangement: Codable {
    /// The rows on top of the projects and of the agents, in their order.
    private(set) var projects: [Int64] = []
    private(set) var agents: [Int64] = []
    /// How a row, or a chat in both the rows it is in, tells of a message,
    /// where that is not as all others do.
    private var alerts: [String: Alert] = [:]

    private struct Alert: Codable {
        /// The second until which it is muted.
        var until: Int32?
        /// The sound as Telegram names it, "" for none.
        var sound: String?
        /// Whether the message itself is shown.
        var previews: Bool?
    }

    private static var file: URL? {
        return FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first?.appendingPathComponent("telegram-arrangement.json")
    }

    static func kept() -> TelegramArrangement {
        return self.file.flatMap { try? Data(contentsOf: $0) }.flatMap { try? JSONDecoder().decode(TelegramArrangement.self, from: $0) } ?? TelegramArrangement()
    }

    private func keep() {
        if let url = Self.file, let data = try? JSONEncoder().encode(self) {
            try? FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
            try? data.write(to: url, options: .atomic)
        }
    }

    mutating func pin(projects: [Int64]) {
        self.projects = projects
        self.keep()
    }

    mutating func pin(agents: [Int64]) {
        self.agents = agents
        self.keep()
    }

    /// All of a row's setting; what is nil in it is as for all others.
    mutating func set(_ key: String, until: Int32?, sound: Api.NotificationSound?, previews: Api.Bool?) {
        var alert = Alert()
        alert.until = until.flatMap { $0 > Int32(Date().timeIntervalSince1970) ? $0 : nil }
        switch sound {
        case nil, .notificationSoundDefault:
            break
        case .notificationSoundNone:
            alert.sound = ""
        case let .notificationSoundLocal(data):
            alert.sound = data.data
        case .notificationSoundRingtone:
            // One the account was given: there are none.
            break
        }
        if let previews {
            if case .boolTrue = previews {
                alert.previews = true
            } else {
                alert.previews = false
            }
        }
        self.alerts[key] = alert.until == nil && alert.sound == nil && alert.previews == nil ? nil : alert
        self.keep()
    }

    func settings(_ key: String) -> Api.PeerNotifySettings {
        let alert = self.alerts[key] ?? Alert()
        let until = alert.until.flatMap { $0 > Int32(Date().timeIntervalSince1970) ? $0 : nil }
        let sound = alert.sound.map { $0.isEmpty ? Api.NotificationSound.notificationSoundNone : .notificationSoundLocal(.init(title: $0, data: $0)) }
        let previews = alert.previews.map { $0 ? Api.Bool.boolTrue : .boolFalse }
        let flags = (previews == nil ? 0 : bits(0)) | (until == nil ? 0 : bits(2)) | (sound == nil ? 0 : bits(3))
        return .peerNotifySettings(.init(flags: flags, showPreviews: previews, silent: nil, muteUntil: until, iosSound: sound, androidSound: nil, otherSound: nil, storiesMuted: nil, storiesHideSender: nil, storiesIosSound: nil, storiesAndroidSound: nil, storiesOtherSound: nil))
    }
}

extension TelegramCatalogue {
    /// The rows on top of the projects, or of the agents, that are there now.
    var pinnedProjects: [Project] {
        return self.arrangement.projects.compactMap(self.project)
    }

    var pinnedAgents: [TelegramWorld.Agent] {
        let agents = self.agents
        return self.arrangement.agents.compactMap { user in agents.first(where: { $0.user == user }) }
    }

    func notifySettings(_ row: Row) -> Api.PeerNotifySettings {
        return self.arrangement.settings(row.key)
    }

    func notifySettings(_ chat: TelegramWorld.Chat) -> Api.PeerNotifySettings {
        return self.arrangement.settings(TelegramIdentity.name(chat.world.computer.id, chat.id))
    }
}

/// What Telegram says of the order of the lists and of their sounds.
extension TelegramServer {
    func registerArrangement() {
        let catalogue = self.catalogue

        // All that is pinned in a list, in its order: 0 the projects, 1 the agents.
        self.on("messages.reorderPinnedDialogs") { request, reply in
            catalogue.whenReady {
                let rows = ((request["order"] as? [Any]) ?? []).compactMap { input -> TelegramCatalogue.Row? in
                    guard let input = input as? Api.InputDialogPeer, case let .inputDialogPeer(data) = input else {
                        return nil
                    }
                    return catalogue.named(data.peer)?.row
                }
                if request.int32("folder_id") == 0 {
                    catalogue.arrangement.pin(projects: rows.compactMap { row in
                        guard case let .forum(channel) = row else {
                            return nil
                        }
                        return channel
                    })
                    // A tab has the same projects on top.
                    catalogue.tabsChanged()
                } else {
                    catalogue.arrangement.pin(agents: rows.compactMap { row in
                        guard case let .agent(user) = row else {
                            return nil
                        }
                        return user
                    })
                }
                reply(value(Api.Bool.boolTrue))
            }
        }
        // All that is pinned among a row's chats. A computer keeps that a
        // chat is pinned and no order of them.
        self.on("messages.reorderPinnedForumTopics") { request, reply in
            catalogue.whenReady {
                guard let named = catalogue.named(request["peer"]) else {
                    reply(.error(400, "PEER_ID_INVALID"))
                    return
                }
                let pinned = Set(((request["order"] as? [Any]) ?? []).compactMap { $0 as? Int32 })
                let changed = catalogue.chats(named).filter { chat in
                    chat.pinned != pinned.contains(named.side == .forum ? chat.topic : chat.direct)
                }
                reply(value(Api.Updates.updates(.init(updates: [], users: [], chats: [], date: Int32(Date().timeIntervalSince1970), seq: 0))))
                for chat in changed {
                    chat.world.pin(chat, !chat.pinned)
                    // The other row it is in shows it so too.
                    catalogue.repinned?(chat)
                }
            }
        }
        self.on("account.updateNotifySettings") { request, reply in
            catalogue.whenReady {
                guard let peer = request["peer"] as? Api.InputNotifyPeer, case let .inputPeerNotifySettings(settings) = request["settings"] as? Api.InputPeerNotifySettings else {
                    reply(.error(400, "SETTINGS_INVALID"))
                    return
                }
                var key: String?
                switch peer {
                case let .inputNotifyPeer(data):
                    key = catalogue.named(data.peer)?.row.key
                case let .inputNotifyForumTopic(data):
                    key = catalogue.named(data.peer).flatMap { catalogue.chat($0, topic: data.topMsgId) }.map { TelegramIdentity.name($0.world.computer.id, $0.id) }
                default:
                    // Those of all chats of a kind: Telegram keeps them itself.
                    break
                }
                if let key {
                    catalogue.arrangement.set(key, until: settings.muteUntil, sound: settings.sound, previews: settings.showPreviews)
                }
                reply(value(Api.Bool.boolTrue))
            }
        }
    }
}
