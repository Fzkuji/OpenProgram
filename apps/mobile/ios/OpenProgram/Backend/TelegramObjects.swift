import Foundation
import TelegramApi

/// The bits of a constructor's `flags`, by their numbers in Telegram's schema.
func bits(_ numbers: Int32...) -> Int32 {
    return numbers.reduce(0) { $0 | (1 << $1) }
}

private let noNotifySettings = Api.PeerNotifySettings.peerNotifySettings(.init(flags: 0, showPreviews: nil, silent: nil, muteUntil: nil, iosSound: nil, androidSound: nil, otherSound: nil, storiesMuted: nil, storiesHideSender: nil, storiesIosSound: nil, storiesAndroidSound: nil, storiesOtherSound: nil))

/// Telegram's six topic icon colours.
private let topicColors: [Int32] = [0x6FB9F0, 0xFFD67E, 0xCB86DB, 0x8EEE98, 0xFF93B2, 0xFB6F5F]

/// OpenProgram's things as the values of Telegram's API a datacenter sends.
extension TelegramWorld {
    /// Where a chat is shown: as a topic of its project's forum, and as a
    /// topic of the chat with its agent, which Telegram shows as a bot's
    /// chat with topics.
    enum Side {
        case forum
        case agent

        /// What Telegram holds of a chat there.
        var told: ReferenceWritableKeyPath<Chat, [Int32: String]> {
            return self == .forum ? \Chat.told : \Chat.toldDirect
        }
    }

    /// A chat's place on one side: the peer it is under, its topic there and
    /// the update sequence its messages are counted in.
    struct Place {
        let peer: Api.Peer
        let topic: Int32
        let sequence: Int64
    }

    /// Nil where the chat is not shown: its project is hidden, or it has no agent.
    func place(_ chat: Chat, _ side: Side) -> Place? {
        switch side {
        case .forum:
            guard self.project(channel: chat.channel) != nil else {
                return nil
            }
            return Place(peer: .peerChannel(.init(channelId: chat.channel)), topic: chat.topic, sequence: chat.channel)
        case .agent:
            guard chat.direct != 0, let agent = self.agent(chat.agent) else {
                return nil
            }
            return Place(peer: .peerUser(.init(userId: agent.user)), topic: chat.direct, sequence: TelegramWorld.account)
        }
    }

    /// The peer a call names: a project's forum or the chat with an agent.
    enum Named {
        case forum(Project)
        case agent(Agent)

        var side: Side {
            if case .forum = self {
                return .forum
            }
            return .agent
        }
    }

    func named(_ input: Any?) -> Named? {
        if let peer = input as? Api.InputPeer {
            switch peer {
            case let .inputPeerChannel(data):
                return self.project(channel: data.channelId).map { .forum($0) }
            case let .inputPeerUser(data):
                return self.agent(user: data.userId).map { .agent($0) }
            default:
                return nil
            }
        }
        if let channel = input as? Api.InputChannel, case let .inputChannel(data) = channel {
            return self.project(channel: data.channelId).map { .forum($0) }
        }
        return nil
    }

    /// The chat a message lies in; with no peer named, the id is the account's own.
    func chat(_ named: Named?, message id: Int32) -> Chat? {
        switch named {
        case let .forum(project):
            return self.chat(channel: project.channel, message: id)
        case let .agent(agent):
            return self.chat(directMessage: id).flatMap { self.agent($0.agent)?.user == agent.user ? $0 : nil }
        case nil:
            return self.chat(directMessage: id)
        }
    }

    /// Where a chat's messages are counted on one side, and the chat's name there.
    private func counted(_ chat: Chat, _ side: Side) -> (space: Int64, chat: String)? {
        switch side {
        case .forum:
            return (chat.channel, chat.id)
        case .agent:
            return self.computer.map { (TelegramIdentity.account, $0.id + "/" + chat.id) }
        }
    }

    /// The id of what stands at `spot` in a chat. `second` is when it was
    /// written and `after` the message before it in the chat; `last` says
    /// it is the message the list's line stood for.
    func number(_ chat: Chat, _ side: Side, _ spot: TelegramIdentity.Spot, at second: Int32, after: Int32, last: Bool = false) -> Int32 {
        guard let counted = self.counted(chat, side) else {
            return 0
        }
        return self.identity.stamp(in: counted.space, of: counted.chat, spot, at: second, after: after, last: last)
    }

    /// The id of the one line the chat list shows for a chat not read yet.
    func line(_ chat: Chat, _ side: Side) -> Int32 {
        return self.number(chat, side, .line, at: chat.updated, after: side == .forum ? chat.topic : chat.direct)
    }

    /// The chat a call names by its peer and its topic there.
    func chat(_ named: Named, topic: Int32) -> Chat? {
        switch named {
        case let .forum(project):
            return self.chat(channel: project.channel, topic: topic)
        case let .agent(agent):
            return self.chat(direct: topic).flatMap { self.agent($0.agent)?.user == agent.user ? $0 : nil }
        }
    }

    func chats(_ named: Named) -> [Chat] {
        switch named {
        case let .forum(project):
            return self.chats(of: project)
        case let .agent(agent):
            return self.chats(with: agent)
        }
    }

    /// The forum sent along with what is in it; a chat with an agent has none.
    func forums(_ named: Named) -> [Api.Chat] {
        if case let .forum(project) = named {
            return [self.channel(project)]
        }
        return []
    }

    func sequence(_ named: Named) -> Int64 {
        if case let .forum(project) = named {
            return project.channel
        }
        return TelegramWorld.account
    }

    /// A page of messages as a datacenter answers for that peer.
    func page(_ named: Named, count: Int, messages: [Api.Message], topics: [Api.ForumTopic]) -> Api.messages.Messages {
        switch named {
        case let .forum(project):
            return .channelMessages(.init(flags: 0, pts: self.pts(channel: project.channel), count: Int32(count), offsetIdOffset: nil, messages: messages, topics: topics, chats: [self.channel(project)], users: self.users))
        case .agent:
            return .messagesSlice(.init(flags: 0, count: Int32(count), nextRate: nil, offsetIdOffset: nil, searchFlood: nil, messages: messages, topics: topics, chats: [], users: self.users))
        }
    }

    var notifySettings: Api.PeerNotifySettings {
        return noNotifySettings
    }

    /// The account: the person holding the phone.
    var selfUser: Api.User {
        let name = self.computer?.displayName ?? "OpenProgram"
        return .user(.init(flags: bits(0, 1, 10, 11, 12), flags2: 0, id: TelegramIdentity.selfId, accessHash: 1, firstName: name, lastName: nil, username: nil, phone: nil, photo: nil, status: nil, botInfoVersion: nil, restrictionReason: nil, botInlinePlaceholder: nil, langCode: nil, emojiStatus: nil, usernames: nil, storiesMaxId: nil, color: nil, profileColor: nil, botActiveUsers: nil, botVerificationIcon: nil, sendPaidMessagesStars: nil, linkedCommunityId: nil))
    }

    func user(_ agent: Agent) -> Api.User {
        let status: Api.UserStatus = .userStatusEmpty
        return .user(.init(flags: bits(0, 1, 6, 11, 12, 14, 15, 16), flags2: bits(16, 17), id: agent.user, accessHash: 1, firstName: agent.name, lastName: nil, username: nil, phone: nil, photo: nil, status: status, botInfoVersion: 1, restrictionReason: nil, botInlinePlaceholder: nil, langCode: nil, emojiStatus: nil, usernames: nil, storiesMaxId: nil, color: nil, profileColor: nil, botActiveUsers: nil, botVerificationIcon: nil, sendPaidMessagesStars: nil, linkedCommunityId: nil))
    }

    var users: [Api.User] {
        return [self.selfUser] + self.agents.map(self.user)
    }

    /// A project: a forum the account runs the topics of: it makes, renames,
    /// pins and deletes them. Its members are the computer's agents and its
    /// name is the computer's, so the forum's rights say members are not
    /// added, nothing is pinned in a chat and its info is not changed here.
    func channel(_ project: Project) -> Api.Chat {
        let date = self.chats(of: project).map(\.created).min() ?? 1_700_000_000
        return .channel(.init(flags: bits(8, 13, 14, 18, 30), flags2: bits(19), id: project.channel, accessHash: 1, title: project.name, username: nil, photo: .chatPhotoEmpty, date: date, restrictionReason: nil, adminRights: .chatAdminRights(.init(flags: bits(3, 13))), bannedRights: nil, defaultBannedRights: .chatBannedRights(.init(flags: bits(10, 15, 17), untilDate: 0)), participantsCount: nil, usernames: nil, storiesMaxId: nil, color: nil, profileColor: nil, emojiStatus: nil, level: nil, subscriptionUntilDate: nil, botVerificationIcon: nil, sendPaidMessagesStars: nil, linkedMonoforumId: nil, linkedCommunityId: nil, pinnedMsgId: nil))
    }

    func author(of chat: Chat) -> Api.Peer {
        if let agent = self.agent(chat.agent) {
            return .peerUser(.init(userId: agent.user))
        }
        return .peerUser(.init(userId: TelegramIdentity.selfId))
    }

    private func inTopic(_ topic: Int32) -> Api.MessageReplyHeader {
        return .messageReplyHeader(.init(flags: bits(3, 4), replyToMsgId: topic, replyToPeerId: nil, replyFrom: nil, replyMedia: nil, replyToTopId: nil, quoteText: nil, quoteEntities: nil, quoteOffset: nil, todoItemId: nil, pollOption: nil, quoteRich: nil))
    }

    /// The service message a topic begins with, whose id is the topic's.
    func opening(of chat: Chat, _ side: Side = .forum) -> Api.Message {
        let topic = side == .forum ? chat.topic : chat.direct
        return .messageService(.init(flags: bits(1, 8), id: topic, fromId: .peerUser(.init(userId: TelegramIdentity.selfId)), peerId: self.peer(of: chat, side), savedPeerId: nil, replyTo: nil, date: chat.created, action: .messageActionTopicCreate(.init(flags: 0, title: chat.title, iconColor: self.color(of: chat), iconEmojiId: nil)), reactions: nil, ttlPeriod: nil))
    }

    private func peer(of chat: Chat, _ side: Side) -> Api.Peer {
        return side == .forum ? .peerChannel(.init(channelId: chat.channel)) : self.author(of: chat)
    }

    /// A topic's icon colour is the same wherever the chat is shown.
    private func color(of chat: Chat) -> Int32 {
        return topicColors[Int(UInt32(bitPattern: chat.topic) % UInt32(topicColors.count))]
    }

    /// `edited`: the message replaces one Telegram holds; like a datacenter's
    /// own rewrites of a message, it is not marked as edited by its author.
    /// `markdown`: an agent's reply, formatted as Telegram formats Markdown.
    /// `media`: the file it carries, and `group` the album it is in.
    func message(_ chat: Chat, _ side: Side = .forum, id: Int32, out: Bool, text: String, date: Int32, edited: Bool = false, markdown: Bool = false, blocks: [[String: Any]] = [], running: Bool = false, thinkingContext: TelegramRich.ThinkingContext? = nil, media: Api.MessageMedia? = nil, group: Int64? = nil, replyMarkup: Api.ReplyMarkup? = nil) -> Api.Message {
        let from: Api.Peer = out ? .peerUser(.init(userId: TelegramIdentity.selfId)) : self.author(of: chat)
        let formatted = markdown ? TelegramRich.format(text, blocks: blocks, running: running, thinkingContext: thinkingContext) : TelegramRich.Formatted(text: text, entities: [], rich: nil)
        let text = formatted.text
        return .message(.init(flags: bits(3, 8) | (out ? bits(1) : 0) | (replyMarkup == nil ? 0 : bits(6)) | (edited ? bits(15, 21) : 0) | (formatted.entities.isEmpty ? 0 : bits(7)) | (media == nil ? 0 : bits(9)) | (group == nil ? 0 : bits(17)), flags2: formatted.rich == nil ? 0 : bits(13), id: id, fromId: from, fromBoostsApplied: nil, fromRank: nil, peerId: self.peer(of: chat, side), savedPeerId: nil, fwdFrom: nil, viaBotId: nil, viaBusinessBotId: nil, guestchatViaFrom: nil, replyTo: self.inTopic(side == .forum ? chat.topic : chat.direct), date: date, message: text, media: media, replyMarkup: replyMarkup, entities: formatted.entities.isEmpty ? nil : formatted.entities, views: nil, forwards: nil, replies: nil, editDate: edited ? Int32(Date().timeIntervalSince1970) : nil, postAuthor: nil, groupedId: group, reactions: nil, restrictionReason: nil, ttlPeriod: nil, quickReplyShortcutId: nil, effect: nil, factcheck: nil, reportDeliveryUntilDate: nil, paidMessageStars: nil, suggestedPost: nil, scheduleRepeatPeriod: nil, summaryFromLanguage: nil, richMessage: formatted.rich))
    }

    /// One message of a chat as Telegram is given it.
    struct Entry {
        let id: Int32
        /// What a message is compared by: its text, and for a reply a mark of its thinking and tool calls.
        let text: String
        let message: Api.Message
        /// The same message as the one that replaces what Telegram holds.
        let edited: () -> Api.Message

        /// Whether the person wrote it.
        var out: Bool {
            if case let .message(data) = self.message {
                return data.flags & (1 << 1) != 0
            }
            return false
        }
    }

    /// A chat as messages, oldest first: the service message its topic opens
    /// with, then its turns as far as they have been read. A chat not read
    /// yet on that side has, in their place, the one line the computer's
    /// list gives for it: the last thing the person wrote there.
    func messages(of chat: Chat, _ side: Side = .forum) -> [Entry] {
        let topic = side == .forum ? chat.topic : chat.direct
        let opening = self.opening(of: chat, side)
        var result = [Entry(id: topic, text: "", message: opening, edited: { opening })]
        guard chat.total != nil, chat.shown.contains(side) else {
            if !chat.preview.isEmpty || chat.updated > chat.created {
                let id = self.line(chat, side)
                let preview = !chat.preview.isEmpty ? chat.preview : (chat.title.isEmpty ? "…" : chat.title)
                let date = chat.updated
                result.append(Entry(id: id, text: preview, message: self.message(chat, side, id: id, out: true, text: preview, date: date), edited: { [unowned self] in
                    self.message(chat, side, id: id, out: true, text: preview, date: date, edited: true)
                }))
            }
            return result
        }
        var shown: [(turn: Int, index: Int, row: Row, mark: String, overrides: [Int: TelegramRich.ThinkingDisplay])] = []
        for turn in chat.turns.keys.sorted() {
            for (index, row) in (chat.turns[turn] ?? []).enumerated() {
                let overrides: [Int: TelegramRich.ThinkingDisplay] = row.role == "user"
                    ? [:]
                    : self.thinkingOverrides(for: chat, turn: turn, rowIndex: index, blocks: row.blocks)
                let mark = row.role == "user" ? "" : TelegramRich.digest(row.blocks, running: row.running, thinkingOverrides: overrides)
                shown.append((turn, index, row, mark, overrides))
            }
        }
        // The list's line stood for the last message written by the second
        // the list gives the chat; a reply still being written is later.
        let written = shown.lastIndex(where: { !$0.row.content.isEmpty || !$0.mark.isEmpty || !$0.row.files.isEmpty })
        let final = shown.lastIndex(where: { (!$0.row.content.isEmpty || !$0.mark.isEmpty || !$0.row.files.isEmpty) && $0.row.date <= chat.updated })
        var before = topic
        for (place, item) in shown.enumerated() {
            let (turn, index, row, mark, overrides) = item
            let out = row.role == "user"
            // A row is dated when it was begun, and a reply is written for a
            // while after: the chat's last message is dated by the second
            // the list gives the chat, as the line was.
            let date = row.date == 0 || (place == final && place == written) ? chat.updated : row.date
            // A row has its id from when it is first there, written or not.
            let id = self.number(chat, side, .row(turn: turn, row: index), at: date, after: before, last: place == final)
            before = id
            // A message carries one file. What the person wrote goes with
            // the first of theirs, as a photo's caption does; a reply is
            // followed by its files. Each has its id from when the row does.
            let rides = out || (row.content.isEmpty && mark.isEmpty)
            var carried: [Int32] = []
            for file in row.files.indices {
                if rides && file == 0 {
                    carried.append(id)
                } else {
                    before = self.number(chat, side, .part(turn: turn, row: index, part: rides ? file : file + 1), at: date, after: before)
                    carried.append(before)
                }
            }
            if row.content.isEmpty && mark.isEmpty && row.files.isEmpty {
                continue
            }
            var media: [(media: Api.MessageMedia, kind: TelegramFileFacts.Kind)] = []
            for file in row.files {
                if let found = self.files.media(file, session: chat.id, date: date) {
                    media.append(found)
                }
            }
            if media.count != row.files.count || !rides || row.files.isEmpty {
                // Files the computer does not give are named where they stood.
                let named = media.count != row.files.count && rides && row.content.isEmpty
                let text = named ? row.files.map(\.name).joined(separator: "\n") : row.content
                if !text.isEmpty || !mark.isEmpty {
                    let thinkingCtx: TelegramRich.ThinkingContext? = out ? nil : TelegramRich.ThinkingContext(turn: turn, rowIndex: index, overrides: overrides)
                    result.append(Entry(id: id, text: text + mark, message: self.message(chat, side, id: id, out: out, text: text, date: date, markdown: !out, blocks: row.blocks, running: row.running, thinkingContext: thinkingCtx), edited: { [unowned self] in
                        self.message(chat, side, id: id, out: out, text: text, date: date, edited: true, markdown: !out, blocks: row.blocks, running: row.running, thinkingContext: thinkingCtx)
                    }))
                }
            }
            if media.count != row.files.count {
                continue
            }
            // Photos and videos sent together are an album, and so are files, ten at most.
            let pictures = media.allSatisfy({ $0.kind == .photo || $0.kind == .video })
            let grouped = media.count > 1 && (pictures || media.allSatisfy({ $0.kind == .file }))
            for (slot, file) in media.enumerated() {
                let own = carried[slot]
                let caption = rides && slot == 0 ? row.content : ""
                let group: Int64? = grouped ? (Int64(carried[slot - slot % 10]) | (Int64(1) << 32)) : nil
                result.append(Entry(id: own, text: caption + "\u{1}m" + row.files[slot].path, message: self.message(chat, side, id: own, out: out, text: caption, date: date, media: file.media, group: group), edited: { [unowned self] in
                    self.message(chat, side, id: own, out: out, text: caption, date: date, edited: true, media: file.media, group: group)
                }))
            }
        }
        for wait in chat.waits {
            let rendered = wait.render()
            let id = self.number(chat, side, .wait(index: wait.orderIndex), at: wait.createdAt, after: before)
            before = max(before, id)
            let date = wait.createdAt
            result.append(Entry(id: id, text: rendered.digest, message: self.message(chat, side, id: id, out: false, text: rendered.markdown, date: date, markdown: true, replyMarkup: rendered.replyMarkup), edited: { [unowned self] in
                self.message(chat, side, id: id, out: false, text: rendered.markdown, date: date, edited: true, markdown: true, replyMarkup: rendered.replyMarkup)
            }))
        }
        var seenIds = Set<Int32>()
        result = result.filter { seenIds.insert($0.id).inserted }
        if result.count > 2 {
            let openingEntry = result[0]
            let tail = result.dropFirst().sorted(by: { $0.id < $1.id })
            result = [openingEntry] + tail
        }
        return result
    }

    /// The message the chat list shows under a chat. What is handed to
    /// Telegram here is from then on what it holds.
    func last(of chat: Chat, _ side: Side = .forum) -> Entry {
        let entries = self.handed(chat, side)
        return entries[entries.count - 1]
    }

    /// A chat's messages, noted as handed to Telegram.
    private func handed(_ chat: Chat, _ side: Side) -> [Entry] {
        let entries = self.messages(of: chat, side)
        for entry in entries where chat[keyPath: side.told][entry.id] == nil {
            chat[keyPath: side.told][entry.id] = entry.text
        }
        if side == .agent, let agent = self.agent(chat.agent) {
            chat.toldAgent = agent.user
        }
        return entries
    }

    /// The ids a chat ends with, handed to Telegram as `last` does: its last
    /// message, and the last the person wrote. What the person wrote is read
    /// up to the second, not the first: Telegram compares a list's row with
    /// it both ways, so a reply's id there leaves the row with one tick.
    func ends(of chat: Chat, _ side: Side) -> (top: Int32, written: Int32) {
        let entries = self.handed(chat, side)
        return (entries[entries.count - 1].id, entries.last(where: \.out)?.id ?? 0)
    }

    /// The id of the chat's last message, without handing it to Telegram.
    func top(of chat: Chat, _ side: Side) -> Int32 {
        let entries = self.messages(of: chat, side)
        return entries[entries.count - 1].id
    }

    /// The id a chat is read up to when all of it is read.
    func end(of chat: Chat, _ side: Side) -> Int32 {
        return self.top(of: chat, side)
    }

    func topic(_ chat: Chat, _ side: Side = .forum) -> Api.ForumTopic {
        let (top, written) = self.ends(of: chat, side)
        let topic = side == .forum ? chat.topic : chat.direct
        return .forumTopic(.init(flags: bits(1) | (chat.pinned ? bits(3) : 0), id: topic, date: chat.created, peer: self.peer(of: chat, side), title: chat.title, iconColor: self.color(of: chat), iconEmojiId: nil, topMessage: top, readInboxMaxId: chat.unread ? topic : top, readOutboxMaxId: written, unreadCount: chat.unread ? 1 : 0, unreadMentionsCount: 0, unreadReactionsCount: 0, unreadPollVotesCount: 0, fromId: .peerUser(.init(userId: TelegramIdentity.selfId)), notifySettings: noNotifySettings, draft: nil))
    }

    /// The topic the message under a row lies in. Telegram has it with the
    /// row, in the same answer: the row's ticks and its first topic are read
    /// from it.
    func topic(under project: Project) -> Api.ForumTopic? {
        return self.chats(of: project).max(by: { $0.updated < $1.updated }).map { self.topic($0, .forum) }
    }

    func topic(under agent: Agent) -> Api.ForumTopic? {
        return self.chats(with: agent).map({ (chat: $0, top: self.top(of: $0, .agent)) }).max(by: { $0.top < $1.top }).map { self.topic($0.chat, .agent) }
    }

    /// The chat with an agent as a row of the Agents list (`folder_id == 1`).
    func dialog(_ agent: Agent) -> (dialog: Api.Dialog, top: Api.Message?) {
        let chats = self.chats(with: agent)
        // Telegram takes a chat's top message for its highest id: the last
        // message written in any of the chats.
        let last = chats.map({ (chat: $0, top: self.top(of: $0, .agent)) }).max(by: { $0.top < $1.top })
        let top = last.map { self.last(of: $0.chat, .agent) }
        let unread = Int32(chats.filter(\.unread).count)
        let highest = top?.id ?? 0
        let dialog = Api.Dialog.dialog(.init(flags: bits(4), peer: .peerUser(.init(userId: agent.user)), topMessage: top?.id ?? 0, readInboxMaxId: unread == 0 ? highest : 0, readOutboxMaxId: highest, unreadCount: unread, unreadMentionsCount: 0, unreadReactionsCount: 0, unreadPollVotesCount: 0, notifySettings: noNotifySettings, pts: nil, draft: nil, folderId: 1, ttlPeriod: nil))
        return (dialog, top?.message)
    }

    /// A project's row of the chat list, with the message shown under it.
    func dialog(_ project: Project) -> (dialog: Api.Dialog, top: Api.Message?) {
        let chats = self.chats(of: project)
        let newest = chats.max(by: { $0.updated < $1.updated })
        let top = newest.map { self.last(of: $0) }
        let unread = Int32(chats.filter(\.unread).count)
        let dialog = Api.Dialog.dialog(.init(flags: bits(0), peer: .peerChannel(.init(channelId: project.channel)), topMessage: top?.id ?? 0, readInboxMaxId: unread == 0 ? (top?.id ?? 0) : 0, readOutboxMaxId: top?.id ?? 0, unreadCount: unread, unreadMentionsCount: 0, unreadReactionsCount: 0, unreadPollVotesCount: 0, notifySettings: noNotifySettings, pts: self.pts(channel: project.channel), draft: nil, folderId: nil, ttlPeriod: nil))
        return (dialog, top?.message)
    }

    var state: Api.updates.State {
        return .state(.init(pts: self.currentPts, qts: 0, date: Int32(Date().timeIntervalSince1970), seq: 1, unreadCount: 0))
    }
}
