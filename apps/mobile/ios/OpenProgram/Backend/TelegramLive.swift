import Foundation
import TelegramApi

private func value(_ object: TLObjectBacked) -> TelegramAnswer {
    return .value(TelegramResponse.data(object))
}

private func now() -> Int32 {
    return Int32(Date().timeIntervalSince1970)
}

/// What changes while the app is open: the person sends, an agent answers as
/// the computer streams it, and chats change on the computer. Each chat keeps
/// what Telegram holds of it on each side (`told`, `toldDirect`); `sync`
/// pushes the difference, as the updates a datacenter sends for new, edited
/// and deleted messages: a forum's in the forum's sequence, those of a chat
/// with an agent in the account's.
extension TelegramServer {
    func registerLive() {
        let world = self.world
        world.touched = { [weak self] chat in
            self?.sync(chat)
        }
        world.removed = { [weak self] chat in
            self?.forget(chat)
        }
        world.working = { [weak self] chat, working in
            self?.typing(chat, working)
        }
        // A reply as it is written: Telegram's draft of a bot's message, with
        // its Stop button. The message that ends the turn takes its place;
        // a stopped draft stays until then, since the computer keeps what
        // was written of a stopped reply.
        world.streamed = { [weak self] chat, id in
            self?.pushTyping(chat, .sendMessageTextDraftAction(.init(flags: bits(0, 1), randomId: id, text: .textWithEntities(.init(text: chat.draftText, entities: [])))))
        }
        world.streamEnded = { [weak self] chat, id in
            self?.pushTyping(chat, .sendMessageStopDraftAction(.init(randomId: id)))
        }

        self.on("messages.sendMessage") { [weak self] request, reply in
            self?.deliver(request, text: request.string("message"), files: [], randoms: [request.int64("random_id")], reply: reply)
        }
        // A forum joined, renamed or left, as Telegram is told of a group
        // one was added to or removed from: the chat list takes it from
        // the forum sent along.
        world.joined = { [weak self] project in
            self?.push(.updates(.init(updates: [.updateChannel(.init(channelId: project.channel))], users: world.users, chats: [world.channel(project)], date: now(), seq: 0)))
        }
        world.left = { [weak self] project in
            self?.push(.updates(.init(updates: [.updateChannel(.init(channelId: project.channel))], users: [], chats: [.channelForbidden(.init(flags: 0, id: project.channel, accessHash: 1, title: project.name, untilDate: nil))], date: now(), seq: 0)))
        }
        world.retitled = { [weak self] chat in
            for side in [TelegramWorld.Side.forum, .agent] {
                if let place = world.place(chat, side) {
                    self?.push(.updateShort(.init(update: .updateEditForumTopic(.init(flags: bits(0), peer: place.peer, topicId: place.topic, title: chat.title, iconEmojiId: nil, closed: nil, hidden: nil)), date: now())))
                }
            }
        }
        world.repinned = { [weak self] chat in
            for side in [TelegramWorld.Side.forum, .agent] {
                if let place = world.place(chat, side) {
                    self?.push(.updateShort(.init(update: .updatePinnedForumTopic(.init(flags: chat.pinned ? bits(0) : 0, peer: place.peer, topicId: place.topic)), date: now())))
                }
            }
        }

        func nothing() -> TelegramAnswer {
            return value(Api.Updates.updates(.init(updates: [], users: [], chats: [], date: now(), seq: 0)))
        }

        // A new topic is a new chat: of the project, or with the agent, which
        // is then a chat of the computer's default project. A message written
        // to an agent outside any topic begins one, named by its first words
        // until the computer names it.
        self.on("messages.createForumTopic") { [weak self] request, reply in
            world.whenReady {
                guard let named = world.named(request["peer"]) else {
                    TelegramServerLog.write("createForumTopic: PEER_ID_INVALID")
                    reply(.error(400, "PEER_ID_INVALID"))
                    return
                }
                let side = named.side
                let chat: TelegramWorld.Chat
                switch named {
                case let .forum(project):
                    chat = world.create(in: project, title: request.string("title"), untitled: request.int32("flags") & bits(4) != 0)
                case let .agent(agent):
                    guard let project = world.defaultProject else {
                        TelegramServerLog.write("createForumTopic: no defaultProject for agent \(agent.id)")
                        reply(.error(400, "PEER_ID_INVALID"))
                        return
                    }
                    chat = world.create(in: project, title: request.string("title"), agent: agent, untitled: request.int32("flags") & bits(4) != 0)
                }
                guard let place = world.place(chat, side) else {
                    TelegramServerLog.write("createForumTopic: no place for \(chat.id) on \(side)")
                    reply(.error(400, "PEER_ID_INVALID"))
                    return
                }
                TelegramServerLog.write("createForumTopic \(side) \(chat.id.suffix(6)) topic \(place.topic) title \(chat.title)")
                chat[keyPath: side.told][place.topic] = ""
                let opening = world.opening(of: chat, side)
                let pts = world.nextPts(channel: place.sequence)
                let update: Api.Update = side == .forum ? .updateNewChannelMessage(.init(message: opening, pts: pts, ptsCount: 1)) : .updateNewMessage(.init(message: opening, pts: pts, ptsCount: 1))
                world.record(update, channel: place.sequence, pts: pts)
                reply(value(Api.Updates.updates(.init(updates: [.updateMessageID(.init(id: place.topic, randomId: request.int64("random_id"))), update], users: world.users, chats: world.forums(named), date: chat.created, seq: 0))))
                self?.sync(chat)
            }
        }

        /// The chat a call names by `peer` and the topic under `key`.
        func chat(_ request: TelegramRequest, _ key: String) -> TelegramWorld.Chat? {
            return world.named(request["peer"]).flatMap { world.chat($0, topic: request.int32(key)) }
        }

        self.on("messages.editForumTopic") { request in
            if let chat = chat(request, "topic_id"), let title = request["title"] as? String {
                chat.untitled = false
                world.rename(chat, title: title)
                world.retitled?(chat)
            }
            return nothing()
        }
        self.on("messages.updatePinnedForumTopic") { request in
            if let chat = chat(request, "topic_id"), let pinned = request["pinned"] as? Api.Bool {
                if case .boolTrue = pinned {
                    world.pin(chat, true)
                } else {
                    world.pin(chat, false)
                }
                world.repinned?(chat)
            }
            return nothing()
        }
        self.on("messages.deleteTopicHistory") { request in
            if let chat = chat(request, "top_msg_id") {
                world.delete(chat)
            }
            return value(Api.messages.AffectedHistory.affectedHistory(.init(pts: world.currentPts, ptsCount: 0, offset: 0)))
        }
        self.on("messages.setTyping") { request in
            // The draft's Stop button.
            if let action = request["action"] as? Api.SendMessageAction, case .sendMessageStopDraftAction = action, let chat = chat(request, "top_msg_id") {
                world.stop(chat)
            }
            return value(Api.Bool.boolTrue)
        }
        self.on("messages.readDiscussion") { [weak self] request in
            if let named = world.named(request["peer"]), let chat = world.chat(named, topic: request.int32("msg_id")) {
                chat.facing = named.side
                guard chat.unread else {
                    return value(Api.Bool.boolTrue)
                }
                chat.unread = false
                world.connection.send(["action": "mark_session_read", "session_id": chat.id])
                // Read in one place, it is read in the other.
                let other: TelegramWorld.Side = named.side == .forum ? .agent : .forum
                if let place = world.place(chat, other) {
                    self?.pushRead(chat, other, place, upTo: world.end(of: chat, other))
                }
            }
            return value(Api.Bool.boolTrue)
        }
        // The chat with an agent read as a whole: nothing is kept of that,
        // a chat is read where it is opened.
        self.on("messages.readHistory") { _ in
            value(Api.messages.AffectedMessages.affectedMessages(.init(pts: world.currentPts, ptsCount: 0)))
        }
    }

    private func ackAndDiscardTransient(text: String, chat: TelegramWorld.Chat, named: TelegramWorld.Named, randoms: [Int64], reply: @escaping Reply) {
        guard let place = self.world.place(chat, named.side) else {
            return
        }
        let nowSec = Int32(Date().timeIntervalSince1970)
        let tempId = max(self.world.top(of: chat, named.side), 1) + 10_000_000 + Int32.random(in: 1 ... 999_999)
        var updates: [Api.Update] = []
        if let random = randoms.first {
            updates.append(.updateMessageID(.init(id: tempId, randomId: random)))
        }
        let msg = self.world.message(chat, named.side, id: tempId, out: true, text: text, date: nowSec)
        let pts = self.world.nextPts(channel: place.sequence)
        let update: Api.Update = named.side == .forum ? .updateNewChannelMessage(.init(message: msg, pts: pts, ptsCount: 1)) : .updateNewMessage(.init(message: msg, pts: pts, ptsCount: 1))
        updates.append(update)
        reply(value(Api.Updates.updates(.init(updates: updates, users: self.world.users, chats: self.world.forums(named), date: nowSec, seq: 0))))
        self.pushGone([tempId], named.side, channel: chat.channel)
    }

    private func handleSlashCommand(_ text: String, chat: TelegramWorld.Chat, named: TelegramWorld.Named, randoms: [Int64], reply: @escaping Reply) -> Bool {
        let lower = text.lowercased()
        let cmd: String
        if lower == "/settings" || lower.hasPrefix("/settings@") {
            cmd = "settings"
        } else if lower == "/changes" || lower.hasPrefix("/changes@") {
            cmd = "changes"
        } else if lower == "/files" || lower.hasPrefix("/files@") {
            cmd = "files"
        } else if lower == "/share" || lower.hasPrefix("/share@") {
            cmd = "share"
        } else if lower == "/export" || lower.hasPrefix("/export@") {
            cmd = "export"
        } else {
            return false
        }
        self.ackAndDiscardTransient(text: text, chat: chat, named: named, randoms: randoms, reply: reply)
        DispatchQueue.main.async {
            OpenProgramHooksSetup.open(command: cmd, chatId: chat.id, projectId: chat.project)
        }
        return true
    }

    /// Sends what the person wrote, and the files with it, into the topic
    /// the call names. Telegram gave each message it sent a number of its
    /// own (`randoms`); the answer says which message each has become.
    func deliver(_ request: TelegramRequest, text: String, files: [TelegramUpload], randoms: [Int64], reply: @escaping Reply) {
        let world = self.world
        world.whenReady {
            guard let named = world.named(request["peer"]) else {
                TelegramServerLog.write("deliver: PEER_ID_INVALID peer=\(String(describing: request["peer"]))")
                reply(.error(400, "PEER_ID_INVALID"))
                return
            }
            // A message is sent into a topic by replying in it.
            var within: Int32?
            var resolvedChat: TelegramWorld.Chat?
            if let to = request["reply_to"] as? Api.InputReplyTo, case let .inputReplyToMessage(data) = to {
                within = data.topMsgId ?? data.replyToMsgId
                if let top = data.topMsgId {
                    resolvedChat = world.chat(named, message: top)
                }
                if resolvedChat == nil {
                    resolvedChat = world.chat(named, message: data.replyToMsgId)
                    if resolvedChat != nil {
                        within = data.replyToMsgId
                    }
                }
            }
            var openingUpdates: [Api.Update] = []
            if resolvedChat == nil {
                let firstLine = text.trimmingCharacters(in: .whitespacesAndNewlines).components(separatedBy: .newlines).first ?? ""
                let autoTitle = firstLine.isEmpty ? "New Chat" : String(firstLine.prefix(48))
                switch named {
                case let .forum(project):
                    let created = world.create(in: project, title: autoTitle, untitled: true)
                    if let place = world.place(created, .forum) {
                        created[keyPath: TelegramWorld.Side.forum.told][place.topic] = ""
                        let opening = world.opening(of: created, .forum)
                        let pts = world.nextPts(channel: place.sequence)
                        let update: Api.Update = .updateNewChannelMessage(.init(message: opening, pts: pts, ptsCount: 1))
                        world.record(update, channel: place.sequence, pts: pts)
                        openingUpdates.append(update)
                        resolvedChat = created
                    }
                case let .agent(agent):
                    if let project = world.defaultProject {
                        let created = world.create(in: project, title: autoTitle, agent: agent, untitled: true)
                        if let place = world.place(created, .agent) {
                            created[keyPath: TelegramWorld.Side.agent.told][place.topic] = ""
                            let opening = world.opening(of: created, .agent)
                            let pts = world.nextPts(channel: place.sequence)
                            let update: Api.Update = .updateNewMessage(.init(message: opening, pts: pts, ptsCount: 1))
                            world.record(update, channel: place.sequence, pts: pts)
                            openingUpdates.append(update)
                            resolvedChat = created
                        }
                    }
                }
            }
            guard let chat = resolvedChat else {
                TelegramServerLog.write("deliver: TOPIC_ID_INVALID side=\(named.side) within=\(String(describing: within))")
                reply(.error(400, "TOPIC_ID_INVALID"))
                return
            }
            let side = named.side
            chat.facing = side
            let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
            if files.isEmpty, self.handleSlashCommand(trimmed, chat: chat, named: named, randoms: randoms, reply: reply) {
                return
            }
            world.read(chat, side) { _ in
                self.sync(chat)
                if files.isEmpty, let wait = world.openCustomQuestion(in: chat), !trimmed.isEmpty {
                    world.answerWait(wait, in: chat, answer: trimmed, summary: trimmed)
                    self.sync(chat)
                    self.ackAndDiscardTransient(text: text, chat: chat, named: named, randoms: randoms, reply: reply)
                    return
                }
                world.send(chat, side, text: text, files: files, random: randoms.first ?? 0) { sent in
                    let entries = sent.map { sent in world.messages(of: chat, side).filter({ sent.ids.contains($0.id) }) } ?? []
                    guard let sent, let place = world.place(chat, side), let last = entries.last else {
                        TelegramServerLog.write("deliver: MESSAGE_NOT_TAKEN side=\(side) chat=\(chat.id.suffix(6)) within=\(String(describing: within)) sent=\(sent != nil) entries=\(entries.count)")
                        // Telegram marks the message as not sent, to be sent again.
                        reply(.error(400, "MESSAGE_NOT_TAKEN"))
                        return
                    }
                    var updates: [Api.Update] = openingUpdates
                    for (index, entry) in entries.enumerated() where index < randoms.count {
                        updates.append(.updateMessageID(.init(id: entry.id, randomId: randoms[index])))
                    }
                    for entry in entries {
                        chat[keyPath: side.told][entry.id] = entry.text
                        let pts = world.nextPts(channel: place.sequence)
                        let update: Api.Update = side == .forum ? .updateNewChannelMessage(.init(message: entry.message, pts: pts, ptsCount: 1)) : .updateNewMessage(.init(message: entry.message, pts: pts, ptsCount: 1))
                        world.record(update, channel: place.sequence, pts: pts)
                        updates.append(update)
                    }
                    reply(value(Api.Updates.updates(.init(updates: updates, users: world.users, chats: world.forums(named), date: sent.date, seq: 0))))
                    self.pushTaken(chat, side, place, upTo: last.id)
                    // Where the chat is shown besides, the message is news.
                    self.sync(chat)
                }
            }
        }
    }

    /// Pushes what a chat is now and Telegram does not hold yet, on both sides.
    func sync(_ chat: TelegramWorld.Chat) {
        self.sync(chat, .forum)
        self.sync(chat, .agent)
    }

    private func sync(_ chat: TelegramWorld.Chat, _ side: TelegramWorld.Side) {
        let world = self.world
        guard let place = world.place(chat, side) else {
            return
        }
        var forums: [Api.Chat] = []
        if side == .forum, let project = world.project(channel: chat.channel) {
            forums = [world.channel(project)]
        }
        if side == .agent, case let .peerUser(owner) = place.peer {
            if chat.toldAgent != 0 && chat.toldAgent != owner.userId {
                // The chat is another agent's now: with the one before it is gone.
                self.forget(chat, .agent)
            }
            chat.toldAgent = owner.userId
        }
        let told = side.told
        let entries = world.messages(of: chat, side)
        var present = Set<Int32>()
        var shownLine = false
        var added: [Int32] = []
        var edited: [Int32] = []
        var written: Int32?
        for entry in entries {
            present.insert(entry.id)
            if let held = chat[keyPath: told][entry.id] {
                if held != entry.text {
                    chat[keyPath: told][entry.id] = entry.text
                    let message = entry.edited()
                    edited.append(entry.id)
                    self.push(channel: place.sequence, users: world.users, chats: forums) { pts in
                        side == .forum ? .updateEditChannelMessage(.init(message: message, pts: pts, ptsCount: 1)) : .updateEditMessage(.init(message: message, pts: pts, ptsCount: 1))
                    }
                }
            } else {
                added.append(entry.id)
                if entry.out {
                    written = entry.id
                }
                chat[keyPath: told][entry.id] = entry.text
                let pts = world.nextPts(channel: place.sequence)
                let new: Api.Update = side == .forum ? .updateNewChannelMessage(.init(message: entry.message, pts: pts, ptsCount: 1)) : .updateNewMessage(.init(message: entry.message, pts: pts, ptsCount: 1))
                world.record(new, channel: place.sequence, pts: pts)
                var updates = [new]
                if side != chat.facing {
                    // Telegram tells of a message that is unread where it
                    // arrives. The person has this chat in the other place:
                    // here it arrives with that place read up to it, in one
                    // push, so one message is told of once. The topic's own
                    // unread mark is not this one and stays.
                    switch side {
                    case .forum:
                        updates.append(.updateReadChannelInbox(.init(flags: 0, folderId: nil, channelId: chat.channel, maxId: entry.id, stillUnreadCount: 0, pts: pts)))
                    case .agent:
                        let next = world.nextPts(channel: place.sequence)
                        let read: Api.Update = .updateReadHistoryInbox(.init(flags: 0, folderId: nil, peer: place.peer, topMsgId: nil, maxId: entry.id, stillUnreadCount: 0, pts: next, ptsCount: 1))
                        world.record(read, channel: place.sequence, pts: next)
                        updates.append(read)
                    }
                }
                self.push(.updates(.init(updates: updates, users: world.users, chats: forums, date: now(), seq: 0)))
                if chat.total == nil || !chat.shown.contains(side) {
                    shownLine = shownLine || entry.id != place.topic
                }
            }
        }
        let gone = chat[keyPath: told].keys.filter({ !present.contains($0) }).sorted()
        if !added.isEmpty || !edited.isEmpty || !gone.isEmpty {
            TelegramServerLog.write("sync \(side) \(chat.id.suffix(6)) topic \(place.topic) of \(entries.count): new \(added) edited \(edited) gone \(gone)")
        }
        if !gone.isEmpty {
            for id in gone {
                chat[keyPath: told][id] = nil
            }
            self.pushGone(gone, side, channel: chat.channel)
        }
        if shownLine && !chat.unread {
            // The computer's line for a chat that is read there is not an unread message here.
            self.pushRead(chat, side, place, upTo: world.end(of: chat, side))
        }
        if let written {
            self.pushTaken(chat, side, place, upTo: written)
        }
    }

    /// What the person wrote in a chat, up to `id`, is with the computer:
    /// the agent it is for has read it, wherever it was written.
    private func pushTaken(_ chat: TelegramWorld.Chat, _ side: TelegramWorld.Side, _ place: TelegramWorld.Place, upTo id: Int32) {
        switch side {
        case .forum:
            self.push(.updateShort(.init(update: .updateReadChannelDiscussionOutbox(.init(channelId: chat.channel, topMsgId: place.topic, readMaxId: id)), date: now())))
        case .agent:
            self.push(channel: TelegramWorld.account) { pts in
                .updateReadHistoryOutbox(.init(peer: place.peer, maxId: id, pts: pts, ptsCount: 1))
            }
        }
    }

    private func pushGone(_ gone: [Int32], _ side: TelegramWorld.Side, channel: Int64) {
        switch side {
        case .forum:
            self.push(channel: channel) { pts in
                .updateDeleteChannelMessages(.init(channelId: channel, messages: gone, pts: pts, ptsCount: 1))
            }
        case .agent:
            self.push(channel: TelegramWorld.account) { pts in
                .updateDeleteMessages(.init(messages: gone, pts: pts, ptsCount: 1))
            }
        }
    }

    /// Chats deleted on the computer while the app was closed are deleted
    /// here as the chat list is read again.
    func pushGoneWhileAway() {
        for (space, ids) in self.world.takeGone() {
            TelegramServerLog.write("gone while away in \(space): \(ids)")
            self.pushGone(ids, space == TelegramWorld.account ? .agent : .forum, channel: space)
        }
    }

    /// A chat's incoming messages are read up to `id`.
    private func pushRead(_ chat: TelegramWorld.Chat, _ side: TelegramWorld.Side, _ place: TelegramWorld.Place, upTo id: Int32) {
        switch side {
        case .forum:
            self.push(.updateShort(.init(update: .updateReadChannelDiscussionInbox(.init(flags: 0, channelId: chat.channel, topMsgId: place.topic, readMaxId: id, broadcastId: nil, broadcastPost: nil)), date: now())))
        case .agent:
            self.push(channel: TelegramWorld.account) { pts in
                .updateReadHistoryInbox(.init(flags: bits(1), folderId: nil, peer: place.peer, topMsgId: place.topic, maxId: id, stillUnreadCount: 0, pts: pts, ptsCount: 1))
            }
        }
    }

    /// A chat that is gone: so are its messages.
    private func forget(_ chat: TelegramWorld.Chat) {
        self.typing(chat, false)
        self.forget(chat, .forum)
        self.forget(chat, .agent)
    }

    private func forget(_ chat: TelegramWorld.Chat, _ side: TelegramWorld.Side) {
        let gone = chat[keyPath: side.told].keys.sorted()
        TelegramServerLog.write("forget \(side) \(chat.id.suffix(6)): \(gone)")
        chat[keyPath: side.told] = [:]
        if side == .forum && self.world.project(channel: chat.channel) == nil {
            return
        }
        if !gone.isEmpty {
            self.pushGone(gone, side, channel: chat.channel)
        }
    }

    /// "… is typing" under a chat while its agent works. Telegram drops the
    /// line a few seconds after an update, so it is said again while it holds.
    private func typing(_ chat: TelegramWorld.Chat, _ working: Bool) {
        if working {
            if self.working.insert(chat.id).inserted {
                self.sayTyping(chat)
            }
        } else if self.working.remove(chat.id) != nil {
            self.pushTyping(chat, .sendMessageCancelAction)
        }
    }

    private func pushTyping(_ chat: TelegramWorld.Chat, _ action: Api.SendMessageAction) {
        let author = self.world.author(of: chat)
        if self.world.place(chat, .forum) != nil {
            self.push(.updateShort(.init(update: .updateChannelUserTyping(.init(flags: bits(0), channelId: chat.channel, topMsgId: chat.topic, fromId: author, action: action)), date: now())))
        }
        if self.world.place(chat, .agent) != nil, case let .peerUser(agent) = author {
            self.push(.updateShort(.init(update: .updateUserTyping(.init(flags: bits(0), userId: agent.userId, topMsgId: chat.direct, action: action)), date: now())))
        }
    }

    private func sayTyping(_ chat: TelegramWorld.Chat) {
        guard self.working.contains(chat.id) else {
            return
        }
        self.pushTyping(chat, .sendMessageTypingAction)
        self.queue.asyncAfter(deadline: .now() + 4.0) { [weak self, weak chat] in
            if let self, let chat {
                self.sayTyping(chat)
            }
        }
    }
}
