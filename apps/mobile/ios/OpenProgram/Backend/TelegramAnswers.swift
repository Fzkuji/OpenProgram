import Foundation
import TelegramApi

private func value(_ object: TLObjectBacked) -> TelegramAnswer {
    return .value(TelegramResponse.data(object))
}

private let yes = TelegramAnswer.value(TelegramResponse.data(Api.Bool.boolTrue))

private func channelId(_ input: Any?) -> Int64? {
    if let peer = input as? Api.InputPeer, case let .inputPeerChannel(data) = peer {
        return data.channelId
    }
    if let channel = input as? Api.InputChannel, case let .inputChannel(data) = channel {
        return data.channelId
    }
    return nil
}

private func json(_ value: Any) -> Api.JSONValue {
    switch value {
    case let value as Bool:
        return .jsonBool(.init(value: value ? .boolTrue : .boolFalse))
    case let value as Double:
        return .jsonNumber(.init(value: value))
    case let value as Int:
        return .jsonNumber(.init(value: Double(value)))
    case let value as String:
        return .jsonString(.init(value: value))
    case let value as [Any]:
        return .jsonArray(.init(value: value.map(json)))
    case let value as [String: Any]:
        return .jsonObject(.init(value: value.keys.sorted().map { .jsonObjectValue(.init(key: $0, value: json(value[$0]!))) }))
    default:
        return .jsonNull
    }
}

/// The answers to the calls Telegram makes about the account itself and its
/// settings: what a datacenter knows without looking at any chat.
extension TelegramServer {
    func registerAccount() {
        let world = self.world

        self.on("updates.getState") { _ in
            value(world.state)
        }
        self.on("updates.getDifference") { request, reply in
            world.whenReady {
                // What this run pushed in the chats with agents and Telegram missed.
                if let missed = world.updates(channel: TelegramWorld.account, after: request.int32("pts")) {
                    if missed.isEmpty {
                        reply(value(Api.updates.Difference.differenceEmpty(.init(date: Int32(Date().timeIntervalSince1970), seq: 1))))
                    } else {
                        reply(value(Api.updates.Difference.difference(.init(flags: 0, topics: nil, newMessages: [], newEncryptedMessages: [], otherUpdates: missed, chats: [], users: world.users, state: world.state))))
                    }
                    return
                }
                // What Telegram holds is from an earlier run of the app, and
                // the computer went on without it: too long to catch up on,
                // so Telegram reads the chat list again and every chat when
                // it is opened.
                reply(value(Api.updates.Difference.differenceTooLong(.init(pts: world.currentPts))))
            }
        }
        self.on("help.getConfig") { _ in
            let now = Int32(Date().timeIntervalSince1970)
            // Telegram's own values. The datacenter address is never dialled:
            // the engine that would dial it is this server.
            return value(Api.Config.config(.init(flags: 0, date: now, expires: now + 3600, testMode: .boolFalse, thisDc: 2, dcOptions: [.dcOption(.init(flags: 0, id: 2, ipAddress: "127.0.0.1", port: 443, secret: nil))], dcTxtDomainName: "", chatSizeMax: 200, megagroupSizeMax: 200000, forwardedCountMax: 100, onlineUpdatePeriodMs: 210000, offlineBlurTimeoutMs: 5000, offlineIdleTimeoutMs: 30000, onlineCloudTimeoutMs: 300000, notifyCloudDelayMs: 30000, notifyDefaultDelayMs: 1500, pushChatPeriodMs: 60000, pushChatLimit: 2, editTimeLimit: 172800, revokeTimeLimit: 2147483647, revokePmTimeLimit: 2147483647, ratingEDecay: 2419200, stickersRecentLimit: 200, channelsReadMediaPeriod: 604800, tmpSessions: nil, callReceiveTimeoutMs: 20000, callRingTimeoutMs: 90000, callConnectTimeoutMs: 30000, callPacketTimeoutMs: 10000, meUrlPrefix: "https://t.me/", autoupdateUrlPrefix: nil, gifSearchUsername: nil, venueSearchUsername: nil, imgSearchUsername: nil, staticMapsProvider: nil, captionLengthMax: 1024, messageLengthMax: 4096, webfileDcId: 2, suggestedLangCode: nil, langPackVersion: nil, baseLangPackVersion: nil, reactionsDefault: nil, autologinToken: nil)))
        }
        self.on("help.getAppConfig") { _ in
            // Nothing is sold here: Telegram leaves out Premium, Stars and
            // Business where a datacenter says they cannot be bought.
            value(Api.help.AppConfig.appConfig(.init(hash: 1, config: json(["premium_purchase_blocked": true, "stars_purchase_blocked": true] as [String: Any]))))
        }
        // No wallet has been made, which ends Telegram's asking.
        self.on("wallet.getState") { _ in
            value(Api.WalletState.walletStateEmpty(.init(flags: 0)))
        }
        self.on("users.getUsers") { request in
            var users: [TLObjectBacked] = []
            for input in (request["id"] as? [Any]) ?? [] {
                guard let input = input as? Api.InputUser else {
                    continue
                }
                switch input {
                case .inputUserSelf:
                    users.append(world.selfUser)
                case let .inputUser(data):
                    if data.userId == TelegramIdentity.selfId {
                        users.append(world.selfUser)
                    } else if let agent = world.agents.first(where: { $0.user == data.userId }) {
                        users.append(world.user(agent))
                    }
                default:
                    break
                }
            }
            return .value(TelegramResponse.data(users))
        }
        self.on("users.getFullUser") { request in
            var id = TelegramIdentity.selfId
            if let input = request["id"] as? Api.InputUser, case let .inputUser(data) = input {
                id = data.userId
            }
            let agent = world.agents.first(where: { $0.user == id })
            let user = agent.map(world.user) ?? world.selfUser
            let settings = Api.PeerSettings.peerSettings(.init(flags: 0, geoDistance: nil, requestChatTitle: nil, requestChatDate: nil, businessBotId: nil, businessBotManageUrl: nil, chargePaidMessageStars: nil, registrationMonth: nil, phoneCountry: nil, nameChangeDate: nil, photoChangeDate: nil, botInviterId: nil, botOwnerId: nil))
            let about = agent.flatMap { $0.about.isEmpty ? nil : $0.about }
            let zh = Locale.preferredLanguages.first?.hasPrefix("zh") == true
            let botInfo: Api.BotInfo? = agent.map { agent in
                let commands: [Api.BotCommand] = [
                    .botCommand(.init(flags: 0, command: "settings", description: zh ? "模型、思考强度与权限设置" : "Model, thinking & permission settings")),
                    .botCommand(.init(flags: 0, command: "changes", description: zh ? "查看工作区代码改动" : "View workspace changes")),
                    .botCommand(.init(flags: 0, command: "files", description: zh ? "浏览项目文件" : "Browse project files")),
                    .botCommand(.init(flags: 0, command: "share", description: zh ? "用链接分享这个会话" : "Share this conversation by a link")),
                    .botCommand(.init(flags: 0, command: "export", description: zh ? "把会话导出为 PDF、HTML 或 Markdown" : "Export the conversation as PDF, HTML or Markdown")),
                    .botCommand(.init(flags: 0, command: "translate", description: zh ? "翻译 Word、PowerPoint、Excel 或 PDF 文件" : "Translate a Word, PowerPoint, Excel or PDF file")),
                ]
                let botFlags = bits(0, 2) | (about == nil ? 0 : bits(1))
                return .botInfo(.init(flags: botFlags, userId: agent.user, description: about, descriptionPhoto: nil, descriptionDocument: nil, commands: commands, menuButton: nil, privacyPolicyUrl: nil, appSettings: nil, verifierSettings: nil))
            }
            let full = Api.UserFull.userFull(.init(flags: (about == nil ? 0 : bits(1)) | (botInfo == nil ? 0 : bits(3)), flags2: 0, id: id, about: about, settings: settings, personalPhoto: nil, profilePhoto: nil, fallbackPhoto: nil, notifySettings: world.notifySettings, botInfo: botInfo, pinnedMsgId: nil, commonChatsCount: 0, folderId: nil, ttlPeriod: nil, theme: nil, privateForwardName: nil, botGroupAdminRights: nil, botBroadcastAdminRights: nil, wallpaper: nil, stories: nil, businessWorkHours: nil, businessLocation: nil, businessGreetingMessage: nil, businessAwayMessage: nil, businessIntro: nil, birthday: nil, personalChannelId: nil, personalChannelMessage: nil, stargiftsCount: nil, starrefProgram: nil, botVerification: nil, sendPaidMessagesStars: nil, disallowedGifts: nil, starsRating: nil, starsMyPendingRating: nil, starsMyPendingRatingDate: nil, mainTab: nil, savedMusic: nil, note: nil, botManagerId: nil, walletCard: nil, shareTheme: nil, botProfileWidget: nil))
            return value(Api.users.UserFull.userFull(.init(fullUser: full, chats: [], users: [user])))
        }
        self.on("contacts.getContacts") { _, reply in
            world.whenReady {
                let contacts = world.agents.map { Api.Contact.contact(.init(userId: $0.user, mutual: .boolTrue)) }
                reply(value(Api.contacts.Contacts.contacts(.init(contacts: contacts, savedCount: Int32(contacts.count), users: world.agents.map(world.user)))))
            }
        }
        self.on("messages.getDialogFilters") { _ in
            value(Api.messages.DialogFilters.dialogFilters(.init(flags: 0, filters: [])))
        }
        for name in ["account.updateStatus", "messages.setTyping", "messages.readDiscussion", "channels.readHistory", "account.registerDevice", "account.unregisterDevice", "messages.readHistory", "account.updateDeviceLocked", "help.saveAppLog"] {
            self.on(name) { _ in
                yes
            }
        }
    }

    /// The chat list: projects as forums, a project's chats as its topics.
    func registerChats() {
        let world = self.world

        /// The rows of the chat list: a project's forum, and optionally agent
        /// dialogs when queried specifically by peer (`messages.getPeerDialogs`).
        func dialogs(of projects: [TelegramWorld.Project], _ agents: [TelegramWorld.Agent]) -> (dialogs: [Api.Dialog], messages: [Api.Message], chats: [Api.Chat], topics: [Api.ForumTopic]) {
            var dialogs: [Api.Dialog] = []
            var messages: [Api.Message] = []
            var topics: [Api.ForumTopic] = []
            for project in projects {
                let (dialog, top) = world.dialog(project)
                dialogs.append(dialog)
                if let top {
                    messages.append(top)
                }
                if let topic = world.topic(under: project) {
                    topics.append(topic)
                }
            }
            for agent in agents {
                let (dialog, top) = world.dialog(agent)
                dialogs.append(dialog)
                if let top {
                    messages.append(top)
                }
                if let topic = world.topic(under: agent) {
                    topics.append(topic)
                }
            }
            return (dialogs, messages, projects.map(world.channel), topics)
        }

        self.on("messages.getDialogs") { [weak self] request, reply in
            world.whenReady {
                // Folder 0 is Projects; folder 1 (archive) is Agents.
                let folderId = request.int32("folder_id")
                let first = request.int32("offset_date") == 0 && request.int32("offset_id") == 0
                let res: (dialogs: [Api.Dialog], messages: [Api.Message], chats: [Api.Chat], topics: [Api.ForumTopic])
                if first && folderId == 0 {
                    res = dialogs(of: world.projects, [])
                } else if first && folderId == 1 {
                    res = dialogs(of: [], world.agents)
                } else {
                    res = ([], [], [], [])
                }
                reply(value(Api.messages.Dialogs.dialogs(.init(flags: bits(0), topics: res.topics, dialogs: res.dialogs, messages: res.messages, chats: res.chats, users: world.users))))
                if first && folderId == 0 {
                    // After the answer, which says where each forum stands.
                    self?.pushGoneWhileAway()
                }
            }
        }
        self.on("messages.getPinnedDialogs") { _ in
            value(Api.messages.PeerDialogs.peerDialogs(.init(flags: 0, topics: nil, dialogs: [], messages: [], chats: [], users: [], state: world.state)))
        }
        self.on("messages.getPeerDialogs") { request, reply in
            world.whenReady {
                var projects: [TelegramWorld.Project] = []
                var agents: [TelegramWorld.Agent] = []
                for input in (request["peers"] as? [Any]) ?? [] {
                    if let input = input as? Api.InputDialogPeer, case let .inputDialogPeer(data) = input {
                        switch world.named(data.peer) {
                        case let .forum(project):
                            projects.append(project)
                        case let .agent(agent):
                            agents.append(agent)
                        case nil:
                            break
                        }
                    } else if let input = input as? Api.InputDialogPeer, case let .inputDialogPeerFolder(folderData) = input, folderData.folderId == 1 {
                        for agent in world.agents where !agents.contains(where: { $0.id == agent.id }) {
                            agents.append(agent)
                        }
                    }
                }
                let (dialogs, messages, chats, topics) = dialogs(of: projects, agents)
                reply(value(Api.messages.PeerDialogs.peerDialogs(.init(flags: bits(0), topics: topics, dialogs: dialogs, messages: messages, chats: chats, users: world.users, state: world.state))))
            }
        }
        self.on("channels.getChannels") { request, reply in
            world.whenReady {
                let ids = ((request["id"] as? [Any]) ?? []).compactMap(channelId)
                reply(value(Api.messages.Chats.chats(.init(chats: world.projects.filter({ ids.contains($0.channel) }).map(world.channel)))))
            }
        }
        self.on("channels.getFullChannel") { request, reply in
            world.whenReady {
                guard let id = channelId(request["channel"]), let project = world.project(channel: id) else {
                    reply(.error(400, "CHANNEL_INVALID"))
                    return
                }
                let (dialog, _) = world.dialog(project)
                var top: Int32 = 0
                var unread: Int32 = 0
                if case let .dialog(data) = dialog {
                    top = data.topMessage
                    unread = data.unreadCount
                }
                let full = Api.ChatFull.channelFull(.init(flags: bits(0), flags2: 0, id: project.channel, about: "", participantsCount: Int32(world.chats(of: project).count), adminsCount: nil, kickedCount: nil, bannedCount: nil, onlineCount: nil, readInboxMaxId: unread == 0 ? top : 0, readOutboxMaxId: top, unreadCount: unread, chatPhoto: .photoEmpty(.init(id: 0)), notifySettings: world.notifySettings, exportedInvite: nil, botInfo: [], migratedFromChatId: nil, migratedFromMaxId: nil, pinnedMsgId: nil, stickerset: nil, availableMinId: nil, folderId: nil, linkedChatId: nil, location: nil, slowmodeSeconds: nil, slowmodeNextSendDate: nil, statsDc: nil, pts: world.pts(channel: project.channel), call: nil, ttlPeriod: nil, pendingSuggestions: nil, groupcallDefaultJoinAs: nil, themeEmoticon: nil, requestsPending: nil, recentRequesters: nil, defaultSendAs: nil, availableReactions: nil, reactionsLimit: nil, stories: nil, wallpaper: nil, boostsApplied: nil, boostsUnrestrict: nil, emojiset: nil, botVerification: nil, stargiftsCount: nil, sendPaidMessagesStars: nil, mainTab: nil, guardBotId: nil, shareTheme: nil))
                reply(value(Api.messages.ChatFull.chatFull(.init(fullChat: full, chats: [world.channel(project)], users: world.users))))
            }
        }

        func topics(_ chats: [TelegramWorld.Chat], of named: TelegramWorld.Named, count: Int) -> TelegramAnswer {
            let side = named.side
            return value(Api.messages.ForumTopics.forumTopics(.init(flags: 0, topIcons: nil, count: Int32(count), topics: chats.map { world.topic($0, side) }, messages: chats.map { world.last(of: $0, side).message }, chats: world.forums(named), users: world.users, pts: world.pts(channel: world.sequence(named)))))
        }

        // The forum's members: the person, who runs its topics, and the agents.
        self.on("channels.getParticipants") { request, reply in
            world.whenReady {
                guard let id = channelId(request["channel"]), let project = world.project(channel: id) else {
                    reply(.error(400, "CHANNEL_INVALID"))
                    return
                }
                var members: [Api.ChannelParticipant] = []
                if request.int32("offset") == 0 {
                    let date = world.chats(of: project).map(\.created).min() ?? 0
                    members.append(.channelParticipantAdmin(.init(flags: bits(1), userId: TelegramIdentity.selfId, inviterId: TelegramIdentity.selfId, promotedBy: TelegramIdentity.selfId, date: date, adminRights: .chatAdminRights(.init(flags: bits(3, 13))), rank: nil)))
                    members += world.agents.map { .channelParticipant(.init(flags: 0, userId: $0.user, date: date, subscriptionUntilDate: nil, rank: nil)) }
                }
                reply(value(Api.channels.ChannelParticipants.channelParticipants(.init(count: Int32(world.agents.count + 1), participants: members, chats: [world.channel(project)], users: world.users))))
            }
        }
        // One member of the forum: the person runs its topics, an agent is in it.
        self.on("channels.getParticipant") { request, reply in
            world.whenReady {
                guard let id = channelId(request["channel"]), let project = world.project(channel: id) else {
                    reply(.error(400, "CHANNEL_INVALID"))
                    return
                }
                var user = TelegramIdentity.selfId
                if let peer = request["participant"] as? Api.InputPeer, case let .inputPeerUser(data) = peer {
                    user = data.userId
                }
                let member: Api.ChannelParticipant
                let date = world.chats(of: project).map(\.created).min() ?? 0
                if user == TelegramIdentity.selfId {
                    member = .channelParticipantAdmin(.init(flags: bits(1), userId: user, inviterId: user, promotedBy: user, date: date, adminRights: .chatAdminRights(.init(flags: bits(3, 13))), rank: nil))
                } else if world.agents.contains(where: { $0.user == user }) {
                    member = .channelParticipant(.init(flags: 0, userId: user, date: date, subscriptionUntilDate: nil, rank: nil))
                } else {
                    reply(.error(400, "USER_NOT_PARTICIPANT"))
                    return
                }
                reply(value(Api.channels.ChannelParticipant.channelParticipant(.init(participant: member, chats: [world.channel(project)], users: world.users))))
            }
        }
        self.on("channels.getSendAs") { _ in
            value(Api.channels.SendAsPeers.sendAsPeers(.init(peers: [], chats: [], users: [])))
        }

        self.on("messages.getForumTopics") { request, reply in
            world.whenReady {
                guard let named = world.named(request["peer"]) else {
                    reply(.error(400, "CHANNEL_INVALID"))
                    return
                }
                // A project's chats, or an agent's, are one page; a search is by title.
                var all = world.chats(named)
                if let query = request["q"] as? String, !query.isEmpty {
                    all = all.filter { $0.title.localizedCaseInsensitiveContains(query) }
                }
                let first = request.int32("offset_topic") == 0 && request.int32("offset_id") == 0 && request.int32("offset_date") == 0
                reply(topics(first ? all : [], of: named, count: all.count))
            }
        }
        self.on("messages.getForumTopicsByID") { request, reply in
            world.whenReady {
                guard let named = world.named(request["peer"]) else {
                    reply(.error(400, "CHANNEL_INVALID"))
                    return
                }
                let wanted = (request["topics"] as? [Any] ?? []).compactMap { $0 as? Int32 }
                let found = wanted.compactMap { world.chat(named, topic: $0) }
                reply(topics(found, of: named, count: found.count))
            }
        }
        self.on("updates.getChannelDifference") { request, reply in
            world.whenReady {
                guard let id = channelId(request["channel"]), let project = world.project(channel: id) else {
                    reply(.error(400, "CHANNEL_INVALID"))
                    return
                }
                let pts = world.pts(channel: id)
                if let missed = world.updates(channel: id, after: request.int32("pts")) {
                    if missed.isEmpty {
                        reply(value(Api.updates.ChannelDifference.channelDifferenceEmpty(.init(flags: bits(0), pts: pts, timeout: nil))))
                    } else {
                        reply(value(Api.updates.ChannelDifference.channelDifference(.init(flags: bits(0), pts: pts, timeout: nil, topics: nil, newMessages: [], otherUpdates: missed, chats: [world.channel(project)], users: world.users))))
                    }
                } else {
                    // What Telegram holds of this forum is from an earlier run: it starts over from the forum's row.
                    let (dialog, top) = world.dialog(project)
                    reply(value(Api.updates.ChannelDifference.channelDifferenceTooLong(.init(flags: bits(0, 2), timeout: nil, topics: world.topic(under: project).map { [$0] } ?? [], dialog: dialog, messages: top.map { [$0] } ?? [], chats: [world.channel(project)], users: world.users))))
                }
            }
        }
    }
}
