import Foundation
import TelegramApi

private func value(_ object: TLObjectBacked) -> TelegramAnswer {
    return .value(TelegramResponse.data(object))
}

private func now() -> Int32 {
    return Int32(Date().timeIntervalSince1970)
}

/// The messages that wait at the computer until the chat's branch is free are
/// Telegram's scheduled messages of the chat, on every phone and whoever sent
/// them: its screen for these reads, edits, deletes and sends them.
extension TelegramWorld {
    /// Below the words of a scheduled message: the names of its files, and why
    /// it waits for the person. Neither is part of what is edited.
    private static func foot(_ message: Wire.WaitingMessage) -> String {
        let names = (message.files ?? []).compactMap(\.name)
        return (names + [message.state == "held" ? message.note ?? "" : ""]).filter { !$0.isEmpty }.joined(separator: "\n")
    }

    /// One number for a waiting message on every start of the app.
    private static func number(_ message: String, in chat: String) -> Int32 {
        var hash: UInt64 = 0xcbf2_9ce4_8422_2325
        for byte in (chat + "|" + message).utf8 {
            hash = (hash ^ UInt64(byte)) &* 0x0000_0100_0000_01b3
        }
        return max(1, Int32(truncatingIfNeeded: (hash >> 32) & 0x7fff_ffff))
    }

    /// The waiting messages of a chat in the order they start in: Telegram
    /// orders them by their time, which is when each was written.
    func waitingEntries(of chat: Chat, _ side: Side) -> [Entry] {
        var last: Int32 = 0
        return chat.waiting.compactMap { message in
            guard let request = message.id else {
                return nil
            }
            let id = Self.number(request, in: chat.id)
            let date = max(last + 1, Int32(message.queuedAt ?? 0))
            last = date
            let text = [TelegramMarkers.split(message.text ?? "").text, Self.foot(message)].filter { !$0.isEmpty }.joined(separator: "\n\n")
            return Entry(id: id, text: text, mark: TelegramRich.mark("\(date) \(text)"), out: true, make: { [unowned self] _ in
                self.message(chat, side, id: id, out: true, text: text, date: date)
            })
        }
    }

    func waitingMessage(_ id: Int32, in chat: Chat) -> Wire.WaitingMessage? {
        return chat.waiting.first(where: { Self.number($0.id ?? "", in: chat.id) == id })
    }

    /// Has the computer send a waiting message now: into the turn it waits
    /// for, or else before the others.
    func sendNow(_ message: Wire.WaitingMessage, of chat: Chat, completion: @escaping (String?) -> Void) {
        let isBehindTurn = message.state != "held" && ["turn", "answer"].contains(message.waitsFor)
        self.change(waiting: message.id ?? "", of: chat, to: isBehindTurn ? "now" : "start", completion: completion)
    }

    /// Changes the words of a waiting message. Its files stay.
    func edit(_ message: Wire.WaitingMessage, of chat: Chat, text: String, withFile: Bool, completion: @escaping (String?) -> Void) {
        let zh = AppLanguage.isChinese
        guard !withFile else {
            completion(zh ? "可以修改消息的文字，不能更换它的文件。" : "The words of a message can be changed, not its file.")
            return
        }
        var words = text
        let foot = Self.foot(message)
        if !foot.isEmpty, let place = words.range(of: foot, options: .backwards) {
            words.removeSubrange(place)
        }
        words = words.trimmingCharacters(in: .whitespacesAndNewlines)
        guard words != TelegramMarkers.split(message.text ?? "").text else {
            // Only the time is another one.
            completion(TelegramServer.untimed)
            return
        }
        self.change(waiting: message.id ?? "", of: chat, to: "edit", text: words, completion: completion)
    }

    /// Has the computer change a waiting message. `completion` gets why it did
    /// not, or nil. The list it has then comes to every device by itself.
    func change(waiting message: String, of chat: Chat, to what: String, text: String? = nil, completion: @escaping (String?) -> Void) {
        let zh = AppLanguage.isChinese
        guard self.keepsMessages(in: chat) else {
            completion(zh ? "\(self.computer.displayName) 没有连接，等待中的消息没有更改。" : "\(self.computer.displayName) is not connected. The waiting message was not changed.")
            return
        }
        let command = Wire.WaitingMessageCommand(sessionId: chat.id, id: message, requestId: UUID().uuidString.lowercased(), do: what, text: text)
        self.request(command.json) { type, data in
            if type == "timeout" {
                completion(zh ? "电脑没有确认这次更改，请查看等待中的消息后再试。" : "The computer did not confirm the change. Look at the waiting messages before you try again.")
            } else if data["code"] != nil || data["error"] != nil {
                completion(AppLanguage.reason(data) ?? (zh ? "电脑没有更改这条等待中的消息。" : "The computer did not change this waiting message."))
            } else {
                completion(nil)
            }
        }
    }
}

extension TelegramServer {
    static var untimed: String {
        return TelegramCatalogue.zh ? "电脑不会定时发送消息。" : "The computer does not send messages at a set time."
    }

    func registerWaiting() {
        let catalogue = self.catalogue
        catalogue.waitingChanged = { [weak self] chat in
            self?.syncWaiting(chat)
        }

        /// Those of a row that `ids` names, or all.
        func found(_ request: TelegramRequest, _ ids: [Int32]? = nil) -> TelegramAnswer {
            guard let named = catalogue.named(request["peer"]) else {
                return .error(400, "PEER_ID_INVALID")
            }
            var messages: [Api.Message] = []
            for chat in catalogue.chats(named) where !chat.waiting.isEmpty && chat.world.place(chat, named.side) != nil {
                for entry in chat.world.waitingEntries(of: chat, named.side) where ids?.contains(entry.id) ?? true {
                    chat.toldWaiting[named.side, default: [:]][entry.id] = entry.mark
                    messages.append(entry.message)
                }
            }
            return value(Api.messages.Messages.messages(.init(messages: messages, topics: [], chats: catalogue.forums(named), users: catalogue.users)))
        }
        self.on("messages.getScheduledHistory") { request, reply in
            catalogue.whenReady { reply(found(request)) }
        }
        self.on("messages.getScheduledMessages") { request, reply in
            catalogue.whenReady { reply(found(request, request["id"] as? [Int32] ?? [])) }
        }

        /// Telegram takes the messages off its list with the answer; what the
        /// computer still has is given to it again.
        func change(_ request: TelegramRequest, _ make: @escaping (TelegramWorld.Chat, Wire.WaitingMessage, @escaping (String?) -> Void) -> Void) -> TelegramAnswer {
            guard let named = catalogue.named(request["peer"]) else {
                return .error(400, "PEER_ID_INVALID")
            }
            for id in request["id"] as? [Int32] ?? [] {
                guard let (chat, message) = catalogue.chats(named).lazy.compactMap({ chat in chat.world.waitingMessage(id, in: chat).map { (chat, $0) } }).first else {
                    continue
                }
                make(chat, message) { [weak self] refusal in
                    if let refusal {
                        catalogue.tell(refusal)
                    }
                    self?.queue.asyncAfter(deadline: .now() + 1) { [weak self] in
                        chat.toldWaiting[named.side]?[id] = nil
                        self?.syncWaiting(chat)
                    }
                }
            }
            return value(Api.Updates.updates(.init(updates: [], users: [], chats: [], date: now(), seq: 0)))
        }
        self.on("messages.sendScheduledMessages") { request in
            change(request) { chat, message, done in chat.world.sendNow(message, of: chat, completion: done) }
        }
        self.on("messages.deleteScheduledMessages") { request in
            change(request) { chat, message, done in chat.world.change(waiting: message.id ?? "", of: chat, to: "withdraw", completion: done) }
        }
    }

    /// `messages.editMessage` of a scheduled message, which names its time.
    func changeWaiting(_ request: TelegramRequest, reply: @escaping Reply) {
        let catalogue = self.catalogue
        let id = request.int32("id")
        guard let named = catalogue.named(request["peer"]),
              let (chat, message) = catalogue.chats(named).lazy.compactMap({ chat in chat.world.waitingMessage(id, in: chat).map { (chat, $0) } }).first else {
            reply(.error(400, "MESSAGE_ID_INVALID"))
            return
        }
        chat.world.edit(message, of: chat, text: request.written, withFile: request["media"] != nil) { refusal in
            if let refusal {
                catalogue.tell(refusal)
                reply(.error(400, "MESSAGE_NOT_MODIFIED"))
            } else {
                reply(value(Api.Updates.updates(.init(updates: [], users: [], chats: [], date: now(), seq: 0))))
            }
        }
    }

    /// Pushes how the waiting messages of a chat differ from what Telegram holds, on both sides.
    private func syncWaiting(_ chat: TelegramWorld.Chat) {
        for side in [TelegramWorld.Side.forum, .agent] {
            guard let place = chat.world.place(chat, side) else {
                continue
            }
            let entries = chat.world.waitingEntries(of: chat, side)
            let told = chat.toldWaiting[side] ?? [:]
            var updates = entries.filter { told[$0.id] != $0.mark }.map { Api.Update.updateNewScheduledMessage(.init(message: $0.message)) }
            let gone = told.keys.filter { id in !entries.contains(where: { $0.id == id }) }.sorted()
            if !gone.isEmpty {
                updates.append(.updateDeleteScheduledMessages(.init(flags: 0, peer: place.peer, messages: gone, sentMessages: nil)))
            }
            chat.toldWaiting[side] = Dictionary(entries.map { ($0.id, $0.mark) }, uniquingKeysWith: { $1 })
            if !updates.isEmpty {
                let forums = side == .forum ? self.catalogue.project(channel: chat.channel).map { [self.catalogue.channel($0)] } ?? [] : []
                self.push(.updates(.init(updates: updates, users: self.catalogue.users, chats: forums, date: now(), seq: 0)))
            }
        }
    }

    /// The chat is not shown on a side any more.
    func forgetWaiting(_ chat: TelegramWorld.Chat, _ side: TelegramWorld.Side) {
        guard let told = chat.toldWaiting.removeValue(forKey: side), !told.isEmpty else {
            return
        }
        let peer: Api.Peer = side == .forum ? .peerChannel(.init(channelId: chat.channel)) : .peerUser(.init(userId: chat.toldAgent))
        self.push(.updateShort(.init(update: .updateDeleteScheduledMessages(.init(flags: 0, peer: peer, messages: told.keys.sorted(), sentMessages: nil)), date: now())))
    }
}
