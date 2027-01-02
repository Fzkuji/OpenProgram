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
        let catalogue = self.catalogue
        catalogue.touched = { [weak self] chat in
            self?.sync(chat)
        }
        catalogue.removed = { [weak self] chat in
            self?.forget(chat)
        }
        catalogue.gone = { [weak self] chat in
            self?.forget(chat, gone: true)
        }
        catalogue.listed = { [weak self] in
            self?.pushGoneWhileAway()
        }
        catalogue.recounted = { [weak self] rows in
            for row in rows {
                self?.pushUnread(row)
            }
        }
        // Telegram says that a chat is read when there is something unread
        // of it. One that is unread at the computer alone, as when the
        // person left while the reply was being written, is read as it is opened.
        catalogue.seen = { [weak self] chat, row in
            var side = TelegramWorld.Side.agent
            if case .forum = row {
                side = .forum
            }
            if chat.unread, !chat.news.contains(side) {
                self?.read(chat, side)
            }
        }
        catalogue.working = { [weak self] chat, working in
            self?.typing(chat, working)
        }
        // A reply as it is written: Telegram's draft of a bot's message, with
        // its Stop button. Its first passage is shown until the reply's message
        // takes its place, and so stays when it is stopped. A later passage goes
        // into a message that is there already, which does not take the draft
        // away: that one goes when it is stopped, as the message has its text then.
        catalogue.streamed = { [weak self] chat, id in
            let flags = chat.world.hasMessage(ofDraftIn: chat) ? bits(0) : bits(0, 1)
            let formatted = chat.drafted.format(chat.draftText)
            if let rich = formatted.rich {
                self?.pushTyping(chat, .sendMessageRichMessageDraftAction(.init(flags: flags, randomId: id, richMessage: rich)))
            } else {
                self?.pushTyping(chat, .sendMessageTextDraftAction(.init(flags: flags, randomId: id, text: .textWithEntities(.init(text: formatted.text, entities: formatted.entities)))))
            }
        }
        catalogue.streamEnded = { [weak self] chat, id in
            self?.pushTyping(chat, .sendMessageStopDraftAction(.init(randomId: id)))
        }

        self.on("messages.sendMessage") { [weak self] request, reply in
            self?.deliver(request, text: request.written, files: [], randoms: [request.int64("random_id")], reply: reply)
        }
        self.on("messages.editMessage") { [weak self] request, reply in
            catalogue.whenReady {
                if request["schedule_date"] != nil {
                    self?.changeWaiting(request, reply: reply)
                } else {
                    self?.change(request, reply: reply)
                }
            }
        }
        self.on("messages.transcribeAudio") { request, reply in
            catalogue.whenReady {
                let msgId = request.int32("msg_id")
                guard let named = catalogue.named(request["peer"]),
                      let chat = catalogue.chat(named, message: msgId),
                      let found = chat.world.audioAttachment(in: chat, side: named.side, telegramMessageId: msgId) else {
                    reply(.error(400, "MSG_ID_INVALID"))
                    return
                }
                let attachment = found.attachment
                if attachment.status == "completed", !attachment.text.isEmpty {
                    reply(value(Api.messages.TranscribedAudio.transcribedAudio(.init(
                        flags: 0,
                        transcriptionId: attachment.transcriptionId,
                        text: attachment.text,
                        trialRemainsNum: nil,
                        trialRemainsUntilDate: nil
                    ))))
                    return
                }
                if attachment.status == "pending" || attachment.status == "transcribing" || chat.transcribingAttachments.contains(attachment.attachmentId) {
                    reply(value(Api.messages.TranscribedAudio.transcribedAudio(.init(
                        flags: bits(0),
                        transcriptionId: attachment.transcriptionId,
                        text: attachment.text,
                        trialRemainsNum: nil,
                        trialRemainsUntilDate: nil
                    ))))
                    return
                }
                let segmentAllowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "-._~"))
                func encodeSegment(_ raw: String) -> String? {
                    guard !raw.isEmpty, raw != ".", raw != "..",
                          !raw.contains("/"), !raw.contains("\\"),
                          let encoded = raw.addingPercentEncoding(withAllowedCharacters: segmentAllowed),
                          !encoded.isEmpty else {
                        return nil
                    }
                    return encoded
                }
                guard let encodedSession = encodeSegment(chat.id),
                      let encodedAttachment = encodeSegment(attachment.attachmentId) else {
                    reply(.error(400, "MSG_ID_INVALID"))
                    return
                }
                let path = "/api/sessions/\(encodedSession)/audio/\(encodedAttachment)/transcribe"
                let attachmentId = attachment.attachmentId
                chat.transcribingAttachments.insert(attachmentId)
                chat.world.connection.http(path, body: ["force": true], timeout: 120) { response in
                    chat.transcribingAttachments.remove(attachmentId)
                    guard let payload = response as? [String: Any],
                          let raw = (payload["public_attachment"] as? [String: Any]) ?? (payload["attachment"] as? [String: Any]),
                          let updated = TelegramWorld.AudioAttachment(raw) else {
                        reply(.error(500, "TRANSCRIPTION_FAILED"))
                        return
                    }
                    chat.world.applyAudioAttachmentUpdate(chat, msgId: found.rowId, attachment: updated)
                    let display = updated.telegramDisplay ?? (flags: Int32(0), text: updated.text)
                    reply(value(Api.messages.TranscribedAudio.transcribedAudio(.init(
                        flags: display.flags,
                        transcriptionId: updated.transcriptionId,
                        text: display.text,
                        trialRemainsNum: nil,
                        trialRemainsUntilDate: nil
                    ))))
                }
            }
        }
        // A forum joined, renamed or left, as Telegram is told of a group
        // one was added to or removed from: the chat list takes it from
        // the forum sent along.
        catalogue.joined = { [weak self] project in
            self?.push(.updates(.init(updates: [.updateChannel(.init(channelId: project.channel))], users: catalogue.users, chats: [catalogue.channel(project)], date: now(), seq: 0)))
        }
        catalogue.left = { [weak self] project in
            self?.push(.updates(.init(updates: [.updateChannel(.init(channelId: project.channel))], users: [], chats: [.channelForbidden(.init(flags: 0, id: project.channel, accessHash: 1, title: project.name, untilDate: nil))], date: now(), seq: 0)))
        }
        catalogue.retitled = { [weak self] chat in
            for side in [TelegramWorld.Side.forum, .agent] {
                if let place = chat.world.place(chat, side) {
                    self?.push(.updateShort(.init(update: .updateEditForumTopic(.init(flags: bits(0), peer: place.peer, topicId: place.topic, title: chat.title, iconEmojiId: nil, closed: nil, hidden: nil)), date: now())))
                }
            }
        }
        catalogue.repinned = { [weak self] chat in
            for side in [TelegramWorld.Side.forum, .agent] {
                if let place = chat.world.place(chat, side) {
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
            catalogue.whenReady {
                guard let named = catalogue.named(request["peer"]) else {
                    TelegramServerLog.write("createForumTopic: PEER_ID_INVALID")
                    reply(.error(400, "PEER_ID_INVALID"))
                    return
                }
                let side = named.side
                let untitled = request.int32("flags") & bits(4) != 0
                let title = request.string("title")
                // A chat that a command begins is not named by it.
                guard let chat = self?.begin(named, title: untitled && Self.command(title) != nil ? TelegramWorld.unnamed : title, untitled: untitled) else {
                    TelegramServerLog.write("createForumTopic: no computer for \(named.row)")
                    reply(.error(400, "PEER_ID_INVALID"))
                    return
                }
                guard let place = chat.world.place(chat, side) else {
                    TelegramServerLog.write("createForumTopic: no place for \(chat.id) on \(side)")
                    reply(.error(400, "PEER_ID_INVALID"))
                    return
                }
                TelegramServerLog.write("createForumTopic \(side) \(chat.id.suffix(6)) topic \(place.topic) title \(chat.title)")
                chat[keyPath: side.told][place.topic] = TelegramRich.mark("")
                let opening = chat.world.opening(of: chat, side)
                let pts = catalogue.nextPts(channel: place.sequence)
                let update: Api.Update = side == .forum ? .updateNewChannelMessage(.init(message: opening, pts: pts, ptsCount: 1)) : .updateNewMessage(.init(message: opening, pts: pts, ptsCount: 1))
                catalogue.record(update, channel: place.sequence, pts: pts)
                reply(value(Api.Updates.updates(.init(updates: [.updateMessageID(.init(id: place.topic, randomId: request.int64("random_id"))), update], users: catalogue.users, chats: catalogue.forums(named), date: chat.created, seq: 0))))
                self?.sync(chat)
            }
        }

        /// The chat a call names by `peer` and the topic under `key`.
        func chat(_ request: TelegramRequest, _ key: String) -> TelegramWorld.Chat? {
            return catalogue.named(request["peer"]).flatMap { catalogue.chat($0, topic: request.int32(key)) }
        }

        self.on("messages.editForumTopic") { request in
            // A computer keeps a chat's name. It has no icon and is not closed.
            guard let chat = chat(request, "topic_id"), let title = request["title"] as? String else {
                return .error(400, "TOPIC_NOT_MODIFIED")
            }
            chat.untitled = false
            chat.world.rename(chat, title: title)
            catalogue.retitled?(chat)
            return nothing()
        }
        self.on("messages.deleteTopicHistory") { request in
            if let chat = chat(request, "top_msg_id") {
                chat.world.delete(chat)
            }
            return value(Api.messages.AffectedHistory.affectedHistory(.init(pts: catalogue.currentPts, ptsCount: 0, offset: 0)))
        }
        self.on("messages.setTyping") { request in
            // The draft's Stop button.
            if let action = request["action"] as? Api.SendMessageAction, case .sendMessageStopDraftAction = action, let chat = chat(request, "top_msg_id") {
                chat.world.stop(chat)
            }
            return value(Api.Bool.boolTrue)
        }
        self.on("messages.readDiscussion") { [weak self] request in
            if let named = catalogue.named(request["peer"]), let chat = catalogue.chat(named, topic: request.int32("msg_id")) {
                chat.news.remove(named.side)
                self?.read(chat, named.side)
            }
            return value(Api.Bool.boolTrue)
        }
        // A row read from the list, with all its unread chats: Telegram marks
        // the row alone, and is told of each chat.
        self.on("messages.markDialogUnread") { [weak self] request in
            guard !request.flag(0), let input = request["peer"] as? Api.InputDialogPeer, case let .inputDialogPeer(data) = input, let named = catalogue.named(data.peer) else {
                // No computer keeps that a chat is unread once more.
                return .error(400, "PEER_ID_INVALID")
            }
            for chat in catalogue.chats(named) where chat.unread {
                chat.world.markRead(chat)
                for side in [TelegramWorld.Side.forum, .agent] {
                    if let place = chat.world.place(chat, side) {
                        self?.pushRead(chat, side, place, upTo: chat.world.end(of: chat, side))
                    }
                }
                chat.isRecounted = false
                catalogue.recount(catalogue.rows(of: chat))
            }
            return value(Api.Bool.boolTrue)
        }
        // How far Telegram has read a row as a whole, as where all chats of
        // it are shown: a chat is read by itself, or with the call above, and
        // the row's number is that of the chats which are unread still.
        self.on("channels.readHistory") { [weak self] request in
            self?.readRow(catalogue.named(request["channel"])?.row, upTo: request.int32("max_id"))
            return value(Api.Bool.boolTrue)
        }
        self.on("messages.readHistory") { [weak self] request in
            self?.readRow(catalogue.named(request["peer"])?.row, upTo: request.int32("max_id"))
            return value(Api.messages.AffectedMessages.affectedMessages(.init(pts: catalogue.currentPts, ptsCount: 0)))
        }
    }

    private func readRow(_ row: TelegramCatalogue.Row?, upTo id: Int32) {
        guard let row else {
            return
        }
        self.readRows[row] = max(self.readRows[row] ?? 0, id)
        self.catalogue.recount([row])
    }

    /// The person has read a chat on one side.
    private func read(_ chat: TelegramWorld.Chat, _ side: TelegramWorld.Side) {
        chat.facing = side
        let wasUnread = chat.unread
        if wasUnread {
            chat.world.markRead(chat)
        }
        // Read in one place, it is read in the other.
        let other: TelegramWorld.Side = side == .forum ? .agent : .forum
        if wasUnread || chat.news.contains(other), let place = chat.world.place(chat, other) {
            self.pushRead(chat, other, place, upTo: chat.world.end(of: chat, other))
        }
        // Telegram takes a chat it reads off no row's number.
        chat.isRecounted = false
        self.catalogue.recount(self.catalogue.rows(of: chat))
    }

    /// A new chat in a row of the list, on the computer the person sees there.
    private func begin(_ named: TelegramCatalogue.Named, title: String, untitled: Bool, message: Int64 = 0) -> TelegramWorld.Chat? {
        guard let home = self.catalogue.home(of: named.row) else {
            return nil
        }
        let draftChoices = self.catalogue.takeDraftChoices(for: named.row, on: home.world.computer.id)
        var agent: TelegramWorld.Agent?
        if case let .agent(of) = named {
            // Its id is the computer's own.
            agent = home.world.agent(user: of.user)
        } else if let picked = draftChoices.last(where: { if case .agent = $0 { return true }; return false }),
                  case let .agent(agentId) = picked {
            agent = home.world.agent(agentId)
        }
        let chat = home.world.create(in: home.project, title: title, agent: agent, untitled: untitled, message: message)
        if !draftChoices.isEmpty {
            home.world.restore(draftChoices, in: chat)
            home.world.keepBegun(chat)
        }
        return chat
    }

    private func ackAndDiscardTransient(text: String, chat: TelegramWorld.Chat, named: TelegramCatalogue.Named, randoms: [Int64], after openings: [Api.Update], reply: @escaping Reply) {
        guard let place = chat.world.place(chat, named.side) else {
            return
        }
        let nowSec = Int32(Date().timeIntervalSince1970)
        let first = max(chat.world.top(of: chat, named.side), 1) + 10_000_000 + Int32.random(in: 1 ... 999_999)
        let ids = randoms.indices.map { first + Int32($0) }
        var updates = openings + zip(ids, randoms).map { .updateMessageID(.init(id: $0, randomId: $1)) }
        for id in ids {
            let msg = chat.world.message(chat, named.side, id: id, out: true, text: text, date: nowSec)
            let pts = self.catalogue.nextPts(channel: place.sequence)
            updates.append(named.side == .forum ? .updateNewChannelMessage(.init(message: msg, pts: pts, ptsCount: 1)) : .updateNewMessage(.init(message: msg, pts: pts, ptsCount: 1)))
        }
        reply(value(Api.Updates.updates(.init(updates: updates, users: self.catalogue.users, chats: self.catalogue.forums(named), date: nowSec, seq: 0))))
        self.pushGone(ids, named.side, channel: chat.channel)
    }

    /// The command of the app that `text` is, which opens a screen of the chat.
    private static func command(_ text: String) -> String? {
        let lower = text.lowercased()
        return ["settings", "changes", "files", "trust", "share", "export"].first { lower == "/" + $0 || lower.hasPrefix("/" + $0 + "@") }
    }

    /// Why a message with these files, or as the call has it, is not sent;
    /// nil when it can be.
    private static func refusal(_ request: TelegramRequest, _ files: [TelegramUpload]) -> String? {
        let zh = TelegramCatalogue.zh
        if request["schedule_date"] != nil {
            return (zh ? "消息未发送：" : "Message not sent. ") + self.untimed
        }
        if request["rich_message"] != nil && request.string("message").isEmpty {
            return zh ? "消息未发送：电脑只接收文字和文件。" : "Message not sent. The computer takes text and files only."
        }
        if files.reduce(0, { $0 + $1.data.count }) > TelegramUploads.limitTogether {
            return zh ? "消息未发送：一条消息的文件合计不能超过 64 MB。" : "Message not sent. The files of one message can have 64 MB together."
        }
        return nil
    }

    static var tooLarge: String {
        return TelegramCatalogue.zh ? "消息未发送：每个文件不能超过 32 MB。" : "Message not sent. A file can have up to 32 MB."
    }

    /// Sends what the person wrote, and the files with it, into the topic
    /// the call names. Telegram gave each message it sent a number of its
    /// own (`randoms`); the answer says which message each has become.
    func deliver(_ request: TelegramRequest, text: String, files: [TelegramUpload], randoms: [Int64], reply: @escaping Reply) {
        let catalogue = self.catalogue
        if let refusal = Self.refusal(request, files) {
            reply(.error(400, "MESSAGE_NOT_TAKEN"))
            catalogue.tell(refusal)
            return
        }
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        let command = files.isEmpty ? Self.command(trimmed) : nil
        catalogue.whenReady {
            guard let named = catalogue.named(request["peer"]) else {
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
                    resolvedChat = catalogue.chat(named, message: top)
                }
                // A message of another project or agent it answers names no chat here.
                if resolvedChat == nil, data.replyToPeerId == nil {
                    resolvedChat = catalogue.chat(named, message: data.replyToMsgId)
                    if resolvedChat != nil {
                        within = data.replyToMsgId
                    }
                }
            }
            let firstLine = command == nil ? trimmed.components(separatedBy: .newlines)[0] : ""
            var openingUpdates: [Api.Update] = []
            // Telegram names a topic by the first 16 characters of the message that begins it.
            if let begun = resolvedChat, begun.untitled, begun.title.count <= 16, firstLine.count > begun.title.count, firstLine.hasPrefix(begun.title) {
                begun.title = String(firstLine.prefix(48))
                catalogue.retitled?(begun)
            }
            if resolvedChat == nil {
                let message = randoms.first ?? 0
                let autoTitle = firstLine.isEmpty ? TelegramWorld.unnamed : String(firstLine.prefix(48))
                // Sent again by a Telegram that has no answer for it, as after
                // the app was closed, the message is in the chat it began.
                var begun = message == 0 ? nil : catalogue.chats(named).first(where: { $0.begunBy == message })
                if begun == nil {
                    begun = self.begin(named, title: autoTitle, untitled: true, message: message)
                }
                if let begun, let place = begun.world.place(begun, named.side) {
                    begun[keyPath: named.side.told][place.topic] = TelegramRich.mark("")
                    let opening = begun.world.opening(of: begun, named.side)
                    let pts = catalogue.nextPts(channel: place.sequence)
                    let update: Api.Update = named.side == .forum ? .updateNewChannelMessage(.init(message: opening, pts: pts, ptsCount: 1)) : .updateNewMessage(.init(message: opening, pts: pts, ptsCount: 1))
                    catalogue.record(update, channel: place.sequence, pts: pts)
                    openingUpdates.append(update)
                    resolvedChat = begun
                }
            }
            guard let chat = resolvedChat else {
                TelegramServerLog.write("deliver: TOPIC_ID_INVALID side=\(named.side) within=\(String(describing: within))")
                reply(.error(400, "TOPIC_ID_INVALID"))
                return
            }
            let side = named.side
            chat.facing = side
            // The next chat begun here runs where the person wrote last.
            catalogue.choose(chat.world.computer.id, for: named.row)
            if let command {
                self.ackAndDiscardTransient(text: trimmed, chat: chat, named: named, randoms: randoms, after: openingUpdates, reply: reply)
                DispatchQueue.main.async(execute: OpenProgramHooksSetup.opening(command, of: chat))
                return
            }
            // The message it answers, of this chat or of another: any but the one a topic opens with.
            var answered: (id: Int32, words: String?, chat: TelegramWorld.Chat, side: TelegramWorld.Side)?
            if let to = request["reply_to"] as? Api.InputReplyTo, case let .inputReplyToMessage(data) = to,
               let place = data.replyToPeerId.map({ catalogue.named($0) }) ?? named, let other = catalogue.chat(place, message: data.replyToMsgId),
               data.replyToMsgId != (place.side == .forum ? other.topic : other.direct) {
                answered = (data.replyToMsgId, data.quoteText, other, place.side)
            }
            let deliver = {
                chat.world.read(chat, side) { _ in
                    self.sync(chat)
                    if files.isEmpty, let wait = chat.world.openCustomQuestion(in: chat), !trimmed.isEmpty {
                        if let answered = wait.type(trimmed) {
                            chat.world.answerWait(wait, in: chat, answer: answered.answer, summary: answered.summary)
                        }
                        self.sync(chat)
                        self.ackAndDiscardTransient(text: text, chat: chat, named: named, randoms: randoms, after: openingUpdates, reply: reply)
                        return
                    }
                    let quote = answered.flatMap { $0.chat.world.quote(of: $0.id, words: $0.words, in: $0.chat, $0.side) }
                    chat.world.send(chat, side, text: [quote, text].compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: "\n\n"), files: files, random: randoms.first ?? 0) { sent in
                        if let sent, sent.ids.isEmpty, chat.world.place(chat, side) != nil {
                            // Withdrawn on another device, or the chat was put away with it.
                            self.ackAndDiscardTransient(text: text, chat: chat, named: named, randoms: randoms, after: openingUpdates, reply: reply)
                            return
                        }
                        let entries = sent.map { sent in chat.world.messages(of: chat, side).filter({ sent.ids.contains($0.id) }) } ?? []
                        guard let sent, let place = chat.world.place(chat, side), let last = entries.last else {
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
                            chat[keyPath: side.told][entry.id] = entry.mark
                            let pts = catalogue.nextPts(channel: place.sequence)
                            let update: Api.Update = side == .forum ? .updateNewChannelMessage(.init(message: entry.message, pts: pts, ptsCount: 1)) : .updateNewMessage(.init(message: entry.message, pts: pts, ptsCount: 1))
                            catalogue.record(update, channel: place.sequence, pts: pts)
                            updates.append(update)
                        }
                        reply(value(Api.Updates.updates(.init(updates: updates, users: catalogue.users, chats: catalogue.forums(named), date: sent.date, seq: 0))))
                        self.pushTaken(chat, side, place, upTo: last.id)
                        chat.world.reviewFolder(of: chat)
                        // Where the chat is shown besides, the message is news.
                        self.sync(chat)
                    }
                }
            }
            if let answered, answered.chat !== chat {
                answered.chat.world.read(answered.chat, answered.side) { _ in deliver() }
            } else {
                deliver()
            }
        }
    }

    /// The person changed the words of a message of theirs: the computer
    /// answers the new ones on a branch of their own. What it does not take
    /// stays as it was, and Telegram is told why.
    private func change(_ request: TelegramRequest, reply: @escaping Reply) {
        let catalogue = self.catalogue
        guard let named = catalogue.named(request["peer"]), let chat = catalogue.chat(named, message: request.int32("id")) else {
            reply(.error(400, "MESSAGE_ID_INVALID"))
            return
        }
        let row = chat.world.messages(of: chat, named.side).first(where: { $0.id == request.int32("id") && $0.out })?.row
        chat.world.edit(chat, row, text: request.written, withFile: request["media"] != nil) { refusal in
            if let refusal {
                catalogue.tell(refusal)
                reply(.error(400, "MESSAGE_NOT_MODIFIED"))
            } else {
                reply(value(Api.Updates.updates(.init(updates: [], users: [], chats: [], date: now(), seq: 0))))
            }
        }
    }

    /// Pushes what a chat is now and Telegram does not hold yet, on both sides.
    func sync(_ chat: TelegramWorld.Chat) {
        self.sync(chat, .forum)
        self.sync(chat, .agent)
        chat.readThere = false
        if chat.isRecounted {
            chat.isRecounted = false
            self.catalogue.recount(self.catalogue.rows(of: chat))
        }
        chat.world.pushAudioTranscriptions(chat)
    }

    private func sync(_ chat: TelegramWorld.Chat, _ side: TelegramWorld.Side) {
        let catalogue = self.catalogue
        guard let place = chat.world.place(chat, side) else {
            return
        }
        // Sent along with what is new. Most of what is looked at here is not.
        lazy var forums: [Api.Chat] = side == .forum ? catalogue.project(channel: chat.channel).map { [catalogue.channel($0)] } ?? [] : []
        lazy var users = catalogue.users
        if side == .agent, case let .peerUser(owner) = place.peer {
            if chat.toldAgent != 0 && chat.toldAgent != owner.userId {
                // The chat is another agent's now: with the one before it is gone.
                self.forget(chat, .agent)
            }
            chat.toldAgent = owner.userId
        }
        let told = side.told
        let entries = chat.world.messages(of: chat, side)
        let present = Set(entries.lazy.map(\.id))
        // The line of a chat read in an earlier run of the app is a message Telegram holds with those before it: it stays
        // under a later line, until the chat is read. Any other line is all Telegram has of a chat not read here.
        let isLine = !chat.isRead(side)
        let gone = chat[keyPath: told].keys.filter({ !present.contains($0) && !chat.world.isBefore(chat, side, $0) && !(isLine && chat.world.isMessage(chat, side, $0)) }).sorted()
        // A message that is written anew stands at a later second than the rows after it had. Telegram finds a row of an
        // open chat by its time, among rows in the order of their numbers: those rows go first, or it does not find them.
        if let last = gone.last, entries.contains(where: { $0.id < last && (chat[keyPath: told][$0.id] ?? $0.mark) != $0.mark }) {
            self.take(gone, from: chat, side)
        }
        var shownLine = false
        var added: [Int32] = []
        var edited: [Int32] = []
        var written: Int32?
        for entry in entries {
            if let held = chat[keyPath: told][entry.id] {
                if held != entry.mark {
                    chat[keyPath: told][entry.id] = entry.mark
                    let message = entry.edited
                    edited.append(entry.id)
                    self.push(channel: place.sequence, edited: entry.id, users: users, chats: forums) { pts in
                        side == .forum ? .updateEditChannelMessage(.init(message: message, pts: pts, ptsCount: 1)) : .updateEditMessage(.init(message: message, pts: pts, ptsCount: 1))
                    }
                }
            } else {
                added.append(entry.id)
                let isReply = !entry.out && entry.id != place.topic
                // Read at the computer already, or shown here before it said so.
                let isRead = isReply && isLine && !chat.unread
                if entry.out {
                    written = entry.id
                } else if isReply && !isRead {
                    if isLine, chat.news.contains(side), let held = chat[keyPath: told].keys.max() {
                        // This line comes in place of the one that was unread.
                        self.pushRead(chat, side, place, upTo: held)
                        chat.isRecounted = true
                    }
                    chat.news.insert(side)
                }
                chat[keyPath: told][entry.id] = entry.mark
                let pts = catalogue.nextPts(channel: place.sequence)
                let new: Api.Update = side == .forum ? .updateNewChannelMessage(.init(message: entry.message, pts: pts, ptsCount: 1)) : .updateNewMessage(.init(message: entry.message, pts: pts, ptsCount: 1))
                catalogue.record(new, channel: place.sequence, pts: pts)
                var updates = [new]
                if side != chat.facing || isRead {
                    // Telegram tells of a message that is unread where it
                    // arrives. The person has this chat in the other place,
                    // or has read it at the computer: here it arrives with
                    // the row read up to it, in one push, so one message is
                    // told of once. The topic's own unread mark is not this
                    // one and stays, and so do the row's other unread chats.
                    switch side {
                    case .forum:
                        updates.append(.updateReadChannelInbox(.init(flags: 0, folderId: nil, channelId: chat.channel, maxId: entry.id, stillUnreadCount: catalogue.unread(in: .forum(chat.channel)), pts: pts)))
                    case .agent:
                        let next = catalogue.nextPts(channel: place.sequence)
                        let read: Api.Update = .updateReadHistoryInbox(.init(flags: 0, folderId: nil, peer: place.peer, topMsgId: nil, maxId: entry.id, stillUnreadCount: catalogue.unread(in: .agent(chat.toldAgent)), pts: next, ptsCount: 1))
                        catalogue.record(read, channel: place.sequence, pts: next)
                        updates.append(read)
                    }
                }
                self.push(.updates(.init(updates: updates, users: users, chats: forums, date: now(), seq: 0)))
                if isLine {
                    shownLine = shownLine || entry.id != place.topic
                }
            }
        }
        if !added.isEmpty || !edited.isEmpty || !gone.isEmpty {
            TelegramServerLog.write("sync \(side) \(chat.id.suffix(6)) topic \(place.topic) of \(entries.count): new \(added) edited \(edited) gone \(gone)")
        }
        self.take(gone.filter({ chat[keyPath: told][$0] != nil }), from: chat, side)
        if !chat.unread && (shownLine || chat.readThere && chat.news.contains(side)) {
            // The computer's line for a chat that is read there is not an unread message here,
            // and what was unread is read once the computer says so.
            self.pushRead(chat, side, place, upTo: chat.world.end(of: chat, side))
            chat.isRecounted = true
        }
        // Telegram has the list's line of a chat it has not opened yet, and with it that nothing the person wrote is
        // read. The messages it then reads do not say it: it is told once, as the chat is read here.
        let last = chat.isRead(side) ? entries.last(where: { $0.out && chat[keyPath: told][$0.id] != nil })?.id : nil
        if let written = written ?? last.flatMap({ $0 > chat.taken[side] ?? 0 ? $0 : nil }) {
            self.pushTaken(chat, side, place, upTo: written)
        }
        if isLine {
            self.renew(chat, side, place, chat.world.heldWaits(of: chat, side))
        }
    }

    /// Messages Telegram holds from an earlier run of the app are given to it
    /// as this one writes them, once: the buttons under a request that still
    /// waits, and all of the demo, whose language may be another by now.
    private func renew(_ chat: TelegramWorld.Chat, _ side: TelegramWorld.Side, _ place: TelegramWorld.Place, _ entries: [TelegramWorld.Entry]) {
        for entry in entries where chat.renewed[side, default: []].insert(entry.id).inserted {
            let message = entry.edited
            self.push(channel: place.sequence, edited: entry.id, users: self.catalogue.users, chats: side == .forum ? self.catalogue.project(channel: chat.channel).map { [self.catalogue.channel($0)] } ?? [] : []) { pts in
                side == .forum ? .updateEditChannelMessage(.init(message: message, pts: pts, ptsCount: 1)) : .updateEditMessage(.init(message: message, pts: pts, ptsCount: 1))
            }
        }
    }

    /// Rows of a chat that are no more.
    private func take(_ gone: [Int32], from chat: TelegramWorld.Chat, _ side: TelegramWorld.Side) {
        guard !gone.isEmpty else {
            return
        }
        for id in gone {
            chat[keyPath: side.told][id] = nil
        }
        chat.clearPushedTranscriptions(for: side, ids: gone)
        self.pushGone(gone, side, channel: chat.channel)
    }

    /// What the person wrote in a chat, up to `id`, is with the computer:
    /// the agent it is for has read it, wherever it was written.
    private func pushTaken(_ chat: TelegramWorld.Chat, _ side: TelegramWorld.Side, _ place: TelegramWorld.Place, upTo id: Int32) {
        // Telegram takes a whole row for read as the person writes in one chat of it.
        chat.isRecounted = true
        chat.taken[side] = id
        switch side {
        case .forum:
            self.push(.updateShort(.init(update: .updateReadChannelDiscussionOutbox(.init(channelId: chat.channel, topMsgId: place.topic, readMaxId: id)), date: now())))
        case .agent:
            self.push(channel: TelegramIdentity.account) { pts in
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
            self.push(channel: TelegramIdentity.account) { pts in
                .updateDeleteMessages(.init(messages: gone, pts: pts, ptsCount: 1))
            }
        }
    }

    /// Chats deleted on the computer while the app was closed are deleted
    /// here once Telegram has read the chat list again and the computer has
    /// given its own: whichever is later.
    func pushGoneWhileAway() {
        guard self.chatListRead else {
            return
        }
        for world in self.catalogue.worlds where world.isDemoAgain {
            for chat in world.chats.values {
                for side in [TelegramWorld.Side.forum, .agent] {
                    if let place = world.place(chat, side) {
                        self.renew(chat, side, place, world.heldMessages(of: chat, side))
                    }
                }
            }
        }
        for (space, ids) in self.catalogue.takeGone() {
            TelegramServerLog.write("gone while away in \(space): \(ids)")
            self.pushGone(ids, space == TelegramIdentity.account ? .agent : .forum, channel: space)
        }
    }

    /// The number on a row of the list: how many of its chats are unread.
    private func pushUnread(_ row: TelegramCatalogue.Row) {
        let unread = self.catalogue.unread(in: row)
        switch row {
        case let .forum(channel):
            guard let project = self.catalogue.project(channel: channel) else {
                return
            }
            var update = Api.Update.updateChannel(.init(channelId: channel))
            if let chat = self.catalogue.chats(of: project).first {
                let highest = max(self.catalogue.highest(beside: chat, .forum), self.readRows[row] ?? 0)
                update = .updateReadChannelInbox(.init(flags: 0, folderId: nil, channelId: channel, maxId: highest, stillUnreadCount: unread, pts: self.catalogue.pts(channel: channel)))
            }
            // The forum sent along says how many chats it has.
            self.push(.updates(.init(updates: [update], users: [], chats: [self.catalogue.channel(project)], date: now(), seq: 0)))
        case let .agent(user):
            guard let chat = self.catalogue.agent(user: user).flatMap({ self.catalogue.chats(with: $0).first }) else {
                return
            }
            let highest = max(self.catalogue.highest(beside: chat, .agent), self.readRows[row] ?? 0)
            self.push(channel: TelegramIdentity.account) { pts in
                .updateReadHistoryInbox(.init(flags: 0, folderId: nil, peer: .peerUser(.init(userId: user)), topMsgId: nil, maxId: highest, stillUnreadCount: unread, pts: pts, ptsCount: 1))
            }
        }
    }

    /// A chat's incoming messages are read up to `id`.
    private func pushRead(_ chat: TelegramWorld.Chat, _ side: TelegramWorld.Side, _ place: TelegramWorld.Place, upTo id: Int32) {
        chat.news.remove(side)
        switch side {
        case .forum:
            self.push(.updateShort(.init(update: .updateReadChannelDiscussionInbox(.init(flags: 0, channelId: chat.channel, topMsgId: place.topic, readMaxId: id, broadcastId: nil, broadcastPost: nil)), date: now())))
        case .agent:
            self.push(channel: TelegramIdentity.account) { pts in
                .updateReadHistoryInbox(.init(flags: bits(1), folderId: nil, peer: place.peer, topMsgId: place.topic, maxId: id, stillUnreadCount: 0, pts: pts, ptsCount: 1))
            }
        }
    }

    /// A chat that is not shown any more: neither are its messages. One that
    /// is `gone` from its computer has no numbers either, and what Telegram
    /// holds of it from an earlier run goes too.
    private func forget(_ chat: TelegramWorld.Chat, gone: Bool = false) {
        if gone {
            TelegramGlance.drop(chat)
        }
        self.typing(chat, false)
        self.forget(chat, .forum, gone: gone)
        self.forget(chat, .agent, gone: gone)
    }

    private func forget(_ chat: TelegramWorld.Chat, _ side: TelegramWorld.Side, gone all: Bool = false) {
        var held = Set(chat[keyPath: side.told].keys)
        if all {
            held.formUnion(chat.world.releaseNumbers(of: chat, side))
        }
        let gone = held.sorted()
        TelegramServerLog.write("forget \(side) \(chat.id.suffix(6)): \(gone)")
        chat[keyPath: side.told] = [:]
        chat.clearPushedTranscriptions(for: side)
        self.forgetWaiting(chat, side)
        if side == .forum && self.catalogue.project(channel: chat.channel) == nil {
            return
        }
        if !gone.isEmpty {
            self.pushGone(gone, side, channel: chat.channel)
        }
        if side == .forum {
            self.catalogue.recount([.forum(chat.channel)])
        }
    }

    /// "… is typing" under a chat while its agent works. Telegram drops the
    /// line a few seconds after an update, so it is said again while it holds.
    private func typing(_ chat: TelegramWorld.Chat, _ working: Bool) {
        if working {
            if !chat.typing {
                chat.typing = true
                self.sayTyping(chat)
            }
        } else if chat.typing {
            chat.typing = false
            self.pushTyping(chat, .sendMessageCancelAction)
        }
    }

    private func pushTyping(_ chat: TelegramWorld.Chat, _ action: Api.SendMessageAction) {
        let author = chat.world.author(of: chat)
        if chat.world.place(chat, .forum) != nil {
            self.push(.updateShort(.init(update: .updateChannelUserTyping(.init(flags: bits(0), channelId: chat.channel, topMsgId: chat.topic, fromId: author, action: action)), date: now())))
        }
        if chat.world.place(chat, .agent) != nil, case let .peerUser(agent) = author {
            self.push(.updateShort(.init(update: .updateUserTyping(.init(flags: bits(0), userId: agent.userId, topMsgId: chat.direct, action: action)), date: now())))
        }
    }

    private func sayTyping(_ chat: TelegramWorld.Chat) {
        guard chat.typing else {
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
