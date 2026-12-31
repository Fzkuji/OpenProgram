import Foundation
import TelegramApi

/// The bits of a constructor's `flags`, by their numbers in Telegram's schema.
func bits(_ numbers: Int32...) -> Int32 {
    return numbers.reduce(0) { $0 | (1 << $1) }
}

/// Telegram's six topic icon colours.
private let topicColors: [Int32] = [0x6FB9F0, 0xFFD67E, 0xCB86DB, 0x8EEE98, 0xFF93B2, 0xFB6F5F]

/// One computer's things as the values of Telegram's API a datacenter sends.
extension TelegramWorld {
    /// Where a chat is shown: as a topic of its project's forum, and as a
    /// topic of the chat with its agent, which Telegram shows as a bot's
    /// chat with topics.
    enum Side {
        case forum
        case agent

        /// What Telegram holds of a chat there: its messages by their marks.
        var told: ReferenceWritableKeyPath<Chat, [Int32: Int]> {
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
            guard self.projects.contains(where: { $0.channel == chat.channel }) else {
                return nil
            }
            return Place(peer: .peerChannel(.init(channelId: chat.channel)), topic: chat.topic, sequence: chat.channel)
        case .agent:
            guard chat.direct != 0, let agent = self.agent(chat.agent) else {
                return nil
            }
            return Place(peer: .peerUser(.init(userId: agent.user)), topic: chat.direct, sequence: TelegramIdentity.account)
        }
    }

    /// Where a chat's messages are counted on one side, and the chat's name there.
    func counted(_ chat: Chat, _ side: Side) -> (space: Int64, chat: String) {
        return (side == .forum ? chat.channel : TelegramIdentity.account, TelegramIdentity.name(self.computer.id, chat.id))
    }

    /// The id of what stands at `spot` in a chat. `second` is when it was
    /// written and `after` the message before it in the chat; `last` says
    /// it is the message the list's line stood for.
    func number(_ chat: Chat, _ side: Side, _ spot: TelegramIdentity.Spot, at second: Int32, after: Int32, last: Bool = false, message: String? = nil) -> Int32 {
        let counted = self.counted(chat, side)
        return self.catalogue.identity.stamp(in: counted.space, of: counted.chat, spot, at: second, after: after, last: last, message: message)
    }

    /// The numbers a chat had, which stand for nothing from now on.
    func releaseNumbers(of chat: Chat, _ side: Side) -> [Int32] {
        let counted = self.counted(chat, side)
        let held = self.catalogue.identity.held(in: counted.space, chat: counted.chat)
        self.catalogue.identity.release(in: counted.space, chat: counted.chat)
        return held
    }

    /// The one line the chat list shows for a chat not read yet, or let go
    /// and written in since: it comes after the message `after`.
    private func line(_ chat: Chat, _ side: Side, at date: Int32, after: Int32) -> Entry {
        let counted = self.counted(chat, side)
        var (id, date) = (Int32(0), date)
        if !self.isListed, let top = self.catalogue.identity.top(in: counted.space, of: counted.chat) {
            // The list the phone kept may be from before that message.
            id = self.number(chat, side, top, at: date, after: after)
            date = max(date, TelegramIdentity.second(of: id))
        } else {
            id = self.number(chat, side, .line, at: date, after: after)
            if self.isLater(chat, side) {
                id = self.number(chat, side, .line, at: date, after: id)
            }
        }
        let text = chat.last?.text ?? (!chat.preview.isEmpty ? chat.preview : (chat.title.isEmpty ? "…" : chat.title))
        let out = chat.last?.isOut ?? true
        return Entry(id: id, text: text, out: out, make: { [unowned self, id, date] edited in
            if let row = self.kept(chat, side) {
                return self.message(chat, side, id: id, out: row.role == "user", text: row.content, date: date, edited: edited, formatted: row.role == "user" ? nil : Self.formatted(row))
            }
            return self.message(chat, side, id: id, out: out, text: text, date: date, edited: edited)
        })
    }

    /// The last message of a chat that was read in an earlier run of the app,
    /// where the list's line is that message: Telegram holds all of it.
    private func kept(_ chat: Chat, _ side: Side) -> Row? {
        let counted = self.counted(chat, side)
        guard case let .row(turn, index)? = self.catalogue.identity.top(in: counted.space, of: counted.chat), let row = self.keptRow(of: chat, turn: turn, index: index) else {
            return nil
        }
        // What the person sent with files is one message with the first of them.
        return row.running || row.content.isEmpty || row.role == "user" && !row.files.isEmpty ? nil : row
    }

    /// Whether the list's line is a message after the one it was when the chat
    /// was read, written in the same second: the words of the line are not in that one.
    private func isLater(_ chat: Chat, _ side: Side) -> Bool {
        guard self.isListed, let last = chat.last, chat.compared[side] != last else {
            return false
        }
        chat.compared[side] = last
        guard let row = self.kept(chat, side) else {
            return false
        }
        // The line has none of the marks of a reply's Markdown, and may end within a word.
        let content = row.content.filter { !"*~`".contains($0) }
        let words = last.text.split(whereSeparator: { !$0.isLetter && !$0.isNumber })
        return last.isOut != (row.role == "user") || !(last.text.hasSuffix("…") ? words.dropLast() : words).allSatisfy(content.contains)
    }

    /// Whether a number is a message's of the chat, and not only the list's line's.
    func isMessage(_ chat: Chat, _ side: Side, _ id: Int32) -> Bool {
        let counted = self.counted(chat, side)
        return self.catalogue.identity.isRow(in: counted.space, of: counted.chat, id: id)
    }

    private func settle(_ chat: Chat, _ side: Side, _ spot: TelegramIdentity.Spot, id: Int32) {
        let counted = self.counted(chat, side)
        self.catalogue.identity.settle(in: counted.space, of: counted.chat, spot, id: id, at: chat.updated)
    }

    static func user(_ agent: Agent) -> Api.User {
        let status: Api.UserStatus = .userStatusEmpty
        return .user(.init(flags: bits(0, 1, 6, 11, 12, 14, 15, 16) | (agent.photo == nil ? 0 : bits(5)), flags2: bits(8, 16, 17), id: agent.user, accessHash: 1, firstName: agent.name, lastName: nil, username: nil, phone: nil, photo: agent.photo.map { .userProfilePhoto(.init(flags: 0, photoId: $0, strippedThumb: nil, dcId: 2)) }, status: status, botInfoVersion: 1, restrictionReason: nil, botInlinePlaceholder: nil, langCode: nil, emojiStatus: nil, usernames: nil, storiesMaxId: nil, color: .peerColor(.init(flags: bits(0), color: agent.color, backgroundEmojiId: nil)), profileColor: nil, botActiveUsers: nil, botVerificationIcon: nil, sendPaidMessagesStars: nil, linkedCommunityId: nil))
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

    /// A topic's icon colour is the same wherever the chat is shown and each
    /// time: it follows the computer's id of the chat, and not the topic's
    /// number, which is another one on another phone.
    private func color(of chat: Chat) -> Int32 {
        var hash: UInt64 = 0xcbf2_9ce4_8422_2325
        for byte in chat.id.utf8 {
            hash = (hash ^ UInt64(byte)) &* 0x0000_0100_0000_01b3
        }
        return topicColors[Int((hash >> 32) % UInt64(topicColors.count))]
    }

    /// `edited`: the message replaces one Telegram holds; like a datacenter's
    /// own rewrites of a message, it is not marked as edited by its author.
    /// `formatted`: an agent's reply, as Telegram formats Markdown.
    /// `media`: the file it carries, and `group` the album it is in.
    func message(_ chat: Chat, _ side: Side = .forum, id: Int32, out: Bool, text: String, date: Int32, edited: Bool = false, formatted: TelegramRich.Formatted? = nil, media: Api.MessageMedia? = nil, group: Int64? = nil, replyMarkup: Api.ReplyMarkup? = nil) -> Api.Message {
        let from: Api.Peer = out ? .peerUser(.init(userId: TelegramIdentity.selfId)) : self.author(of: chat)
        let formatted = formatted ?? (out ? TelegramRich.written(text) : TelegramRich.Formatted(text: text, entities: [], rich: nil))
        let text = formatted.text
        return .message(.init(flags: bits(3, 8) | (out ? bits(1) : 0) | (replyMarkup == nil ? 0 : bits(6)) | (edited ? bits(15, 21) : 0) | (formatted.entities.isEmpty ? 0 : bits(7)) | (media == nil ? 0 : bits(9)) | (group == nil ? 0 : bits(17)), flags2: formatted.rich == nil ? 0 : bits(13), id: id, fromId: from, fromBoostsApplied: nil, fromRank: nil, peerId: self.peer(of: chat, side), savedPeerId: nil, fwdFrom: nil, viaBotId: nil, viaBusinessBotId: nil, guestchatViaFrom: nil, replyTo: self.inTopic(side == .forum ? chat.topic : chat.direct), date: date, message: text, media: media, replyMarkup: replyMarkup, entities: formatted.entities.isEmpty ? nil : formatted.entities, views: nil, forwards: nil, replies: nil, editDate: edited ? Int32(Date().timeIntervalSince1970) : nil, postAuthor: nil, groupedId: group, reactions: nil, restrictionReason: nil, ttlPeriod: nil, quickReplyShortcutId: nil, effect: nil, factcheck: nil, reportDeliveryUntilDate: nil, paidMessageStars: nil, suggestedPost: nil, scheduleRepeatPeriod: nil, summaryFromLanguage: nil, richMessage: formatted.rich))
    }

    /// One message of a chat as Telegram is given it.
    struct Entry {
        let id: Int32
        /// Its words.
        let text: String
        /// What it is compared by (`TelegramRich.mark`).
        let mark: Int
        /// Whether the person wrote it.
        let out: Bool
        /// The row of the chat it shows.
        let row: Row?
        /// The computer file path carried by this message when it represents a file attachment.
        let filePath: String?
        /// Builds it: most of a chat's messages Telegram has already.
        let make: (_ edited: Bool) -> Api.Message

        init(id: Int32, text: String, mark: Int? = nil, out: Bool, row: Row? = nil, filePath: String? = nil, make: @escaping (_ edited: Bool) -> Api.Message) {
            self.id = id
            self.text = text
            self.mark = mark ?? TelegramRich.mark(text)
            self.out = out
            self.row = row
            self.filePath = filePath
            self.make = make
        }

        /// It holds nothing but the message.
        var made: Entry {
            let message = self.message
            return Entry(id: self.id, text: self.text, mark: self.mark, out: self.out, filePath: self.filePath, make: { _ in message })
        }

        var message: Api.Message {
            return self.make(false)
        }

        /// The same message as the one that replaces what Telegram holds.
        var edited: Api.Message {
            return self.make(true)
        }
    }

    /// What marks a row, with what the person chose to see of a reply.
    private func mark(_ row: Row, of chat: Chat, turn: Int, index: Int) -> Row.Mark {
        let made = row.made
        if row.role == "user" {
            let mark = made.mark ?? Row.Mark(steps: nil, whole: TelegramRich.mark(row.content))
            made.mark = mark
            return mark
        }
        let context = TelegramRich.ThinkingContext(turn: turn, rowIndex: index, overrides: self.thinkingOverrides(for: chat, turn: turn, rowIndex: index, blocks: row.blocks))
        if made.context != context {
            made.context = context
            made.mark = nil
            made.formatted = nil
        }
        if let mark = made.mark {
            return mark
        }
        let steps = TelegramRich.steps(row.blocks, running: row.running, thinkingOverrides: context.overrides)
        let mark = Row.Mark(steps: steps, whole: TelegramRich.mark(row.content, steps: steps))
        made.mark = mark
        return mark
    }

    /// A reply's row, formatted once.
    private static func formatted(_ row: Row) -> TelegramRich.Formatted {
        if let formatted = row.made.formatted {
            return formatted
        }
        let formatted = TelegramRich.format(row.content, blocks: row.blocks, running: row.running, thinkingContext: row.made.context)
        if TelegramRich.isAvailable {
            row.made.formatted = formatted
        }
        return formatted
    }

    /// A chat as messages, oldest first: the service message its topic opens
    /// with, then its turns as far as they have been read. A chat not read
    /// yet on that side has, in their place, the one line the computer's
    /// list gives for it: how the last message begins, whoever wrote it. For
    /// turns that were let go the last messages stand (`Chat.released`).
    func messages(of chat: Chat, _ side: Side = .forum) -> [Entry] {
        let topic = side == .forum ? chat.topic : chat.direct
        var result = [Entry(id: topic, text: "", out: false, make: { [unowned self] _ in self.opening(of: chat, side) })]
        guard chat.total != nil, chat.shown.contains(side) else {
            if chat.last != nil || !chat.preview.isEmpty || chat.updated > chat.created {
                result.append(self.line(chat, side, at: chat.updated, after: topic))
            }
            if let failure = chat.failure {
                let id = self.number(chat, side, .failure, at: chat.updated, after: result[result.count - 1].id)
                let date = chat.updated
                result.append(Entry(id: id, text: failure.text, out: false, make: { [unowned self] edited in
                    self.message(chat, side, id: id, out: false, text: failure.text, date: date, edited: edited, replyMarkup: failure.button)
                }))
            }
            return result
        }
        var before = topic
        if let released = chat.released {
            result += released.last[side] ?? []
            before = result[result.count - 1].id
            if let later = released.later {
                result.append(self.line(chat, side, at: later, after: before))
                before = result[result.count - 1].id
            }
        }
        var shown: [(turn: Int, index: Int, row: Row, mark: Row.Mark, isEmpty: Bool)] = []
        for turn in chat.turns.keys.sorted() {
            for (index, row) in (chat.turns[turn] ?? []).enumerated() {
                let mark = self.mark(row, of: chat, turn: turn, index: index)
                shown.append((turn, index, row, mark, row.content.isEmpty && mark.steps == nil))
            }
        }
        // The list's line stood for the last message written by the second
        // the list gives the chat; a reply still being written is later, and
        // so is what the person writes here before the computer has it.
        let written = shown.lastIndex(where: { !$0.isEmpty || !$0.row.files.isEmpty })
        let final = shown.lastIndex(where: { $0.turn != chat.live && (!$0.isEmpty || !$0.row.files.isEmpty) && $0.row.date <= chat.updated })
        var reached: Int32 = 0
        for (place, item) in shown.enumerated() {
            let (turn, _, row, mark, isEmpty) = item
            let index = TelegramWorld.spot(of: item.index, in: chat.turns[turn] ?? [])
            let out = row.role == "user"
            // A row is dated when it was begun, and a reply is written for a
            // while after: the chat's last message is dated by the second
            // the list gives the chat, as the line was.
            // Telegram orders by it before the number: one that was begun
            // before the message it now follows is dated by that message.
            let date = max(reached, row.date == 0 || (place == final && place == written) ? chat.updated : row.date)
            reached = date
            // A row has its id from when it is first there, written or not.
            let id = self.number(chat, side, .row(turn: turn, row: index), at: date, after: before, last: place == final, message: row.id)
            before = id
            if place == final && place == written && !row.running {
                self.settle(chat, side, .row(turn: turn, row: index), id: id)
            }
            // A message carries one file. What the person wrote goes with
            // the first of theirs, as a photo's caption does; a reply is
            // followed by its files. Each has its id from when the row does.
            let rides = out || isEmpty
            var carried: [Int32] = []
            for file in row.files.indices {
                if rides && file == 0 {
                    carried.append(id)
                } else {
                    before = self.number(chat, side, .part(turn: turn, row: index, part: rides ? file : file + 1), at: date, after: before)
                    carried.append(before)
                }
            }
            if isEmpty && row.files.isEmpty {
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
                if !text.isEmpty || mark.steps != nil {
                    result.append(Entry(id: id, text: text, mark: named ? nil : mark.whole, out: out, row: row, make: { [unowned self] edited in
                        self.message(chat, side, id: id, out: out, text: text, date: date, edited: edited, formatted: out || named ? nil : Self.formatted(row))
                    }))
                }
            }
            if media.count != row.files.count {
                continue
            }
            // Photos and videos sent together are an album, and so are files, as many as one message carries.
            let pictures = media.allSatisfy({ $0.kind == .photo || $0.kind == .video })
            let grouped = media.count > 1 && (pictures || media.allSatisfy({ $0.kind == .file }))
            for (slot, file) in media.enumerated() {
                let own = carried[slot]
                let caption = rides && slot == 0 ? row.content : ""
                let group: Int64? = grouped ? (Int64(carried[slot - slot % TelegramUploads.count]) | (Int64(1) << 32)) : nil
                result.append(Entry(id: own, text: caption, mark: TelegramRich.mark(row.files[slot].path, steps: caption.isEmpty ? nil : mark.whole), out: out, row: row, filePath: row.files[slot].path, make: { [unowned self] edited in
                    self.message(chat, side, id: own, out: out, text: caption, date: date, edited: edited, media: file.media, group: group)
                }))
            }
        }
        for wait in chat.waits {
            let id = self.number(chat, side, .wait(id: wait.id), at: wait.createdAt, after: before)
            before = max(before, id)
            result.append(self.entry(of: wait, in: chat, side, id: id))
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

    private func entry(of wait: TelegramWaitItem, in chat: Chat, _ side: Side, id: Int32) -> Entry {
        let rendered = wait.render(in: chat)
        let date = wait.createdAt
        return Entry(id: id, text: rendered.digest, mark: rendered.mark, out: false, make: { [unowned self] edited in
            self.message(chat, side, id: id, out: false, text: "", date: date, edited: edited, formatted: rendered.formatted, replyMarkup: rendered.replyMarkup)
        })
    }

    /// The messages of open requests that Telegram has from an earlier run of
    /// the app, of a chat not read in this one.
    func heldWaits(of chat: Chat, _ side: Side) -> [Entry] {
        guard !chat.waits.isEmpty else {
            return []
        }
        let counted = self.counted(chat, side)
        let identity = self.catalogue.identity
        let held = identity.held(in: counted.space, chat: counted.chat)
        return chat.waits.compactMap { wait in
            held.first(where: { identity.spot(in: counted.space, id: $0)?.spot == .wait(id: wait.id) }).map { self.entry(of: wait, in: chat, side, id: $0) }
        }
    }

    /// The messages of a chat that have a number already, read here or not.
    func heldMessages(of chat: Chat, _ side: Side) -> [Entry] {
        let counted = self.counted(chat, side)
        let held = Set(self.catalogue.identity.held(in: counted.space, chat: counted.chat))
        let shown = chat.shown
        defer { chat.shown = shown }
        chat.shown = [.forum, .agent]
        return self.messages(of: chat, side).dropFirst().filter { held.contains($0.id) }
    }

    /// The message the chat list shows under a chat. What is handed to
    /// Telegram here is from then on what it holds.
    func last(of chat: Chat, _ side: Side = .forum) -> Entry {
        let entries = self.handed(chat, side)
        return entries[entries.count - 1]
    }

    /// A chat's messages, noted as handed to Telegram. The turns it is owed
    /// are not, nor those later than what it has of a chat that was cut: it
    /// is told them (`Chat.isOwed`, `Chat.isCut`).
    private func handed(_ chat: Chat, _ side: Side) -> [Entry] {
        let entries = self.messages(of: chat, side)
        let topic = side == .forum ? chat.topic : chat.direct
        let held = !chat.isRead(side) ? nil : chat.isOwed ? 0 : chat.isCut ? chat[keyPath: side.told].keys.filter({ $0 != topic }).min() : nil
        for entry in entries where chat[keyPath: side.told][entry.id] == nil && (held.map { entry.id < $0 } ?? true) {
            chat[keyPath: side.told][entry.id] = entry.mark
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

    /// Telegram is given the chat as it is read or unread now.
    func noteUnread(_ chat: Chat, _ side: Side) {
        if chat.unread {
            chat.news.insert(side)
        } else {
            chat.news.remove(side)
        }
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
        self.noteUnread(chat, side)
        let topic = side == .forum ? chat.topic : chat.direct
        return .forumTopic(.init(flags: bits(1) | (chat.pinned ? bits(3) : 0), id: topic, date: chat.created, peer: self.peer(of: chat, side), title: chat.title, iconColor: self.color(of: chat), iconEmojiId: nil, topMessage: top, readInboxMaxId: chat.unread ? topic : top, readOutboxMaxId: written, unreadCount: chat.unread ? 1 : 0, unreadMentionsCount: 0, unreadReactionsCount: 0, unreadPollVotesCount: 0, fromId: .peerUser(.init(userId: TelegramIdentity.selfId)), notifySettings: self.catalogue.notifySettings(chat), draft: nil))
    }
}

/// The rows of Telegram's lists, whichever computers they come from.
extension TelegramCatalogue {
    /// The peer a call names: a project's forum or the chat with an agent.
    enum Named {
        case forum(Project)
        case agent(TelegramWorld.Agent)

        var side: TelegramWorld.Side {
            if case .forum = self {
                return .forum
            }
            return .agent
        }

        var row: Row {
            switch self {
            case let .forum(project):
                return .forum(project.channel)
            case let .agent(agent):
                return .agent(agent.user)
            }
        }
    }

    /// The rows a chat is in.
    func rows(of chat: TelegramWorld.Chat) -> [Row] {
        var rows: [Row] = chat.world.place(chat, .forum) == nil ? [] : [.forum(chat.channel)]
        if chat.world.place(chat, .agent) != nil, let agent = chat.world.agent(chat.agent) {
            rows.append(.agent(agent.user))
        }
        return rows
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
    func chat(_ named: Named?, message id: Int32) -> TelegramWorld.Chat? {
        switch named {
        case let .forum(project):
            return self.chat(channel: project.channel, message: id)
        case let .agent(agent):
            return self.chat(directMessage: id).flatMap { $0.world.agent($0.agent)?.user == agent.user ? $0 : nil }
        case nil:
            return self.chat(directMessage: id)
        }
    }

    /// The chat a call names by its peer and its topic there.
    func chat(_ named: Named, topic: Int32) -> TelegramWorld.Chat? {
        switch named {
        case let .forum(project):
            return self.chat(channel: project.channel, topic: topic)
        case let .agent(agent):
            return self.chat(direct: topic).flatMap { $0.world.agent($0.agent)?.user == agent.user ? $0 : nil }
        }
    }

    func chats(_ named: Named) -> [TelegramWorld.Chat] {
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

    /// How many chats of a row are unread.
    func unread(in row: Row) -> Int32 {
        return Int32(self.worlds.lazy.flatMap(\.chats.values).filter { chat in
            guard chat.unread else {
                return false
            }
            switch row {
            case let .forum(channel):
                return chat.channel == channel
            case let .agent(user):
                return chat.direct != 0 && chat.world.agent(chat.agent)?.user == user
            }
        }.count)
    }

    func sequence(_ named: Named) -> Int64 {
        if case let .forum(project) = named {
            return project.channel
        }
        return TelegramIdentity.account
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

    /// The account: the person holding the phone.
    var selfUser: Api.User {
        let name = self.only?.computer.displayName ?? "OpenProgram"
        return .user(.init(flags: bits(0, 1, 10, 11, 12), flags2: 0, id: TelegramIdentity.selfId, accessHash: 1, firstName: name, lastName: nil, username: nil, phone: nil, photo: nil, status: nil, botInfoVersion: nil, restrictionReason: nil, botInlinePlaceholder: nil, langCode: nil, emojiStatus: nil, usernames: nil, storiesMaxId: nil, color: nil, profileColor: nil, botActiveUsers: nil, botVerificationIcon: nil, sendPaidMessagesStars: nil, linkedCommunityId: nil))
    }

    var users: [Api.User] {
        return [self.selfUser] + self.agents.map(TelegramWorld.user)
    }

    /// A project: a forum the account runs the topics of: it makes, renames,
    /// pins and deletes them. Its members are the computer's agents and its
    /// name is the computer's, so the forum's rights say members are not
    /// added, nothing is pinned in a chat and its info is not changed here.
    /// Its title counts its chats, which Telegram takes from here as they come and go.
    func channel(_ project: Project) -> Api.Chat {
        let date = self.begun(project.channel) ?? 1_700_000_000
        return .channel(.init(flags: bits(8, 13, 14, 17, 18, 30), flags2: bits(19), id: project.channel, accessHash: 1, title: project.name, username: nil, photo: .chatPhotoEmpty, date: date, restrictionReason: nil, adminRights: .chatAdminRights(.init(flags: bits(3, 13))), bannedRights: nil, defaultBannedRights: .chatBannedRights(.init(flags: bits(10, 15, 17), untilDate: 0)), participantsCount: self.count(in: project.channel), usernames: nil, storiesMaxId: nil, color: nil, profileColor: nil, emojiStatus: nil, level: nil, subscriptionUntilDate: nil, botVerificationIcon: nil, sendPaidMessagesStars: nil, linkedMonoforumId: nil, linkedCommunityId: nil, pinnedMsgId: nil))
    }

    /// The topic the message under a row lies in. Telegram has it with the
    /// row, in the same answer: the row's ticks and its first topic are read
    /// from it.
    func topic(under project: Project) -> Api.ForumTopic? {
        return self.chats(of: project).max(by: { $0.updated < $1.updated }).map { $0.world.topic($0, .forum) }
    }

    func topic(under agent: TelegramWorld.Agent) -> Api.ForumTopic? {
        return self.chats(with: agent).map({ (chat: $0, top: $0.world.top(of: $0, .agent)) }).max(by: { $0.top < $1.top }).map { $0.chat.world.topic($0.chat, .agent) }
    }

    /// The chat with an agent as a row of the Agents list (`folder_id == 1`).
    /// The number on a row counts its unread chats and no messages: a row is
    /// read up to its top message, also with a number on it, and Telegram
    /// does not take that message for one that has just come.
    func dialog(_ agent: TelegramWorld.Agent) -> (dialog: Api.Dialog, top: Api.Message?) {
        let chats = self.chats(with: agent)
        // Telegram takes a chat's top message for its highest id: the last
        // message written in any of the chats.
        let last = chats.map({ (chat: $0, top: $0.world.top(of: $0, .agent)) }).max(by: { $0.top < $1.top })
        let top = last.map { $0.chat.world.last(of: $0.chat, .agent) }
        let unread = self.unread(in: .agent(agent.user))
        let highest = top?.id ?? 0
        let dialog = Api.Dialog.dialog(.init(flags: bits(4) | (self.arrangement.agents.contains(agent.user) ? bits(2) : 0), peer: .peerUser(.init(userId: agent.user)), topMessage: top?.id ?? 0, readInboxMaxId: highest, readOutboxMaxId: highest, unreadCount: unread, unreadMentionsCount: 0, unreadReactionsCount: 0, unreadPollVotesCount: 0, notifySettings: self.notifySettings(.agent(agent.user)), pts: nil, draft: nil, folderId: 1, ttlPeriod: nil))
        return (dialog, top?.message)
    }

    /// A project's row of the chat list, with the message shown under it.
    func dialog(_ project: Project) -> (dialog: Api.Dialog, top: Api.Message?) {
        let chats = self.chats(of: project)
        let newest = chats.max(by: { $0.updated < $1.updated })
        let top = newest.map { $0.world.last(of: $0) }
        let unread = self.unread(in: .forum(project.channel))
        let dialog = Api.Dialog.dialog(.init(flags: bits(0) | (self.arrangement.projects.contains(project.channel) ? bits(2) : 0), peer: .peerChannel(.init(channelId: project.channel)), topMessage: top?.id ?? 0, readInboxMaxId: top?.id ?? 0, readOutboxMaxId: top?.id ?? 0, unreadCount: unread, unreadMentionsCount: 0, unreadReactionsCount: 0, unreadPollVotesCount: 0, notifySettings: self.notifySettings(.forum(project.channel)), pts: self.pts(channel: project.channel), draft: nil, folderId: nil, ttlPeriod: nil))
        return (dialog, top?.message)
    }

    var state: Api.updates.State {
        return .state(.init(pts: self.currentPts, qts: 0, date: Int32(Date().timeIntervalSince1970), seq: 1, unreadCount: 0))
    }
}
