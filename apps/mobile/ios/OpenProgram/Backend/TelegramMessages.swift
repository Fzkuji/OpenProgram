import Foundation
import TelegramApi

private func value(_ object: TLObjectBacked) -> TelegramAnswer {
    return .value(TelegramResponse.data(object))
}

/// A chat's messages: its turns on the computer, read when Telegram asks. A
/// chat is asked for as a topic of its project's forum and as a topic of the
/// chat with its agent; the answers differ only in the peer and the ids.
extension TelegramServer {
    func registerMessages() {
        let catalogue = self.catalogue

        /// The part of a history a request names, as a datacenter cuts it: the
        /// messages before `offset_id` (`offset`), newest first, moved by `add_offset`,
        /// `limit` of them, and of those the ones between `min_id` and `max_id`;
        /// `end` is how far into the history the page reaches.
        func cut(_ newestFirst: [TelegramWorld.Entry], _ request: TelegramRequest, offset: Int32? = nil) -> (entries: [TelegramWorld.Entry], end: Int) {
            let offsetId = offset ?? request.int32("offset_id")
            var start = 0
            if offsetId != 0 {
                start = newestFirst.firstIndex(where: { $0.id < offsetId }) ?? newestFirst.count
            }
            start += Int(request.int32("add_offset"))
            let end = start + Int(max(1, request.int32("limit")))
            var slice = start < newestFirst.count && end > 0 ? Array(newestFirst[max(0, start) ..< min(newestFirst.count, end)]) : []
            let maxId = request.int32("max_id")
            let minId = request.int32("min_id")
            if maxId != 0 {
                slice.removeAll(where: { $0.id >= maxId })
            }
            if minId != 0 {
                slice.removeAll(where: { $0.id <= minId })
            }
            return (slice, end)
        }

        /// A chat's messages on one side, newest first. The topic's opening
        /// message is left out while it is under turns not read yet.
        func held(_ chat: TelegramWorld.Chat, _ side: TelegramWorld.Side) -> [TelegramWorld.Entry] {
            var all = chat.world.messages(of: chat, side)
            if (chat.turns.keys.min() ?? 0) > 0 {
                all.removeFirst()
            }
            return all.reversed()
        }

        /// One page of a chat the way `messages.getReplies` cuts it.
        func page(_ chat: TelegramWorld.Chat, _ named: TelegramCatalogue.Named, _ request: TelegramRequest, offset: Int32, attempt: Int, reply: @escaping Reply) {
            let newestFirst = held(chat, named.side)
            let oldest = chat.turns.keys.min() ?? 0
            let addOffset = request.int32("add_offset")
            let limit = Int(max(1, request.int32("limit")))
            let slice = cut(newestFirst, request, offset: offset)
            let needMoreForAround = addOffset < 0 && (slice.entries.isEmpty || (slice.end >= newestFirst.count && slice.entries.count < min(20, max(1, limit / 2))))
            let needMoreForRange = addOffset >= 0 && slice.entries.isEmpty
            if oldest > 0 && attempt < 3 && (needMoreForAround || needMoreForRange) {
                // Fetch older turns only when the requested slice is empty (or too small for around-anchor).
                chat.world.read(chat, backTo: oldest - 1) { ok in
                    if !ok && slice.entries.isEmpty {
                        reply(.error(500, "SESSION_LOAD_FAILED"))
                        return
                    }
                    page(chat, named, request, offset: offset, attempt: (chat.turns.keys.min() ?? 0) < oldest ? attempt + 1 : 3, reply: reply)
                }
                return
            }
            TelegramServerLog.write("replies \(named.side) \(chat.id.suffix(6)) topic \(request.int32("msg_id")) off \(request.int32("offset_id")) add \(addOffset) lim \(limit) -> \(slice.entries.count) (oldest \(oldest))")
            reply(value(catalogue.page(named, count: newestFirst.count + oldest * 2, messages: slice.entries.map(\.message), topics: [chat.world.topic(chat, named.side)])))
        }

        self.on("messages.getReplies") { [weak self] request, reply in
            catalogue.whenReady {
                guard let named = catalogue.named(request["peer"]), let chat = catalogue.chat(named, topic: request.int32("msg_id")) else {
                    reply(.error(400, "MSG_ID_INVALID"))
                    return
                }
                // One that cannot be read says why, and Telegram is answered
                // with that: it repeats a call that fails without an end.
                chat.world.read(chat, named.side) { _ in
                    if chat.released != nil {
                        // What Telegram asks for is not here, and it has the rest.
                        reply(.error(500, "SESSION_LOAD_FAILED"))
                        return
                    }
                    chat.world.reach(chat, named.side, request.int32("offset_id")) { offset in
                        page(chat, named, request, offset: offset, attempt: 0) { answer in
                            reply(answer)
                            self?.sync(chat)
                        }
                    }
                }
            }
        }
        // A topic as Telegram opens it: its first message and how far it is read.
        self.on("messages.getDiscussionMessage") { request, reply in
            catalogue.whenReady {
                guard let named = catalogue.named(request["peer"]), let chat = catalogue.chat(named, topic: request.int32("msg_id")) else {
                    reply(.error(400, "MSG_ID_INVALID"))
                    return
                }
                let side = named.side
                let (top, written) = chat.world.ends(of: chat, side)
                chat.world.noteUnread(chat, side)
                let topic = side == .forum ? chat.topic : chat.direct
                reply(value(Api.messages.DiscussionMessage.discussionMessage(.init(flags: bits(0, 1, 2), messages: [chat.world.opening(of: chat, side)], maxId: top, readInboxMaxId: chat.unread ? topic : top, readOutboxMaxId: written, unreadCount: chat.unread ? 1 : 0, chats: catalogue.forums(named), users: catalogue.users))))
            }
        }
        func matchesFilter(_ entry: TelegramWorld.Entry, filter: Api.MessagesFilter?, query: String) -> Bool {
            guard case let .message(msgData) = entry.message else {
                return false
            }
            if !query.isEmpty {
                var textMatched = entry.text.localizedCaseInsensitiveContains(query) || msgData.message.localizedCaseInsensitiveContains(query)
                if !textMatched, let media = msgData.media, case let .messageMediaDocument(docMedia) = media, let doc = docMedia.document, case let .document(docData) = doc {
                    for attr in docData.attributes {
                        if case let .documentAttributeFilename(fn) = attr, fn.fileName.localizedCaseInsensitiveContains(query) {
                            textMatched = true
                            break
                        }
                    }
                }
                if !textMatched {
                    return false
                }
            }
            guard let filter else {
                return !query.isEmpty
            }
            let media = msgData.media
            func documentInfo() -> (mimeType: String, attributes: [Api.DocumentAttribute])? {
                guard let media, case let .messageMediaDocument(docMedia) = media, let doc = docMedia.document, case let .document(docData) = doc else {
                    return nil
                }
                return (docData.mimeType, docData.attributes)
            }
            switch filter {
            case .inputMessagesFilterEmpty:
                return !query.isEmpty
            case .inputMessagesFilterPhotoVideo:
                if let media, case .messageMediaPhoto = media {
                    return true
                }
                if let doc = documentInfo() {
                    if doc.mimeType.hasPrefix("image/") || doc.mimeType.hasPrefix("video/") {
                        return true
                    }
                    return doc.attributes.contains(where: { if case .documentAttributeVideo = $0 { return true }; return false })
                }
                return false
            case .inputMessagesFilterPhotos:
                if let media, case .messageMediaPhoto = media {
                    return true
                }
                if let doc = documentInfo(), doc.mimeType.hasPrefix("image/") {
                    return true
                }
                return false
            case .inputMessagesFilterVideo:
                if let doc = documentInfo() {
                    return doc.mimeType.hasPrefix("video/") || doc.attributes.contains(where: { if case .documentAttributeVideo = $0 { return true }; return false })
                }
                return false
            case .inputMessagesFilterDocument:
                guard let doc = documentInfo() else {
                    return false
                }
                let isVoice = doc.attributes.contains(where: {
                    if case let .documentAttributeAudio(audio) = $0 {
                        return (audio.flags & (1 << 10)) != 0
                    }
                    return false
                })
                let isVideo = doc.attributes.contains(where: {
                    if case .documentAttributeVideo = $0 { return true }
                    return false
                })
                return !isVoice && !isVideo
            case .inputMessagesFilterVoice, .inputMessagesFilterRoundVoice:
                guard let doc = documentInfo() else {
                    return false
                }
                return doc.attributes.contains(where: {
                    if case let .documentAttributeAudio(audio) = $0 {
                        return (audio.flags & (1 << 10)) != 0
                    }
                    return false
                })
            case .inputMessagesFilterMusic:
                guard let doc = documentInfo() else {
                    return false
                }
                return doc.attributes.contains(where: {
                    if case let .documentAttributeAudio(audio) = $0 {
                        return (audio.flags & (1 << 10)) == 0
                    }
                    return false
                })
            case .inputMessagesFilterGif:
                if let doc = documentInfo() {
                    return doc.attributes.contains(where: {
                        if case .documentAttributeAnimated = $0 { return true }
                        return false
                    }) || doc.mimeType == "image/gif"
                }
                return false
            case .inputMessagesFilterUrl:
                // What Telegram itself lists under Links: a text with an address
                // written out, or with words that are a link.
                return (msgData.entities ?? []).contains { entity in
                    switch entity {
                    case .messageEntityUrl, .messageEntityTextUrl, .messageEntityEmail:
                        return true
                    default:
                        return false
                    }
                }
            default:
                return false
            }
        }

        // Words in the chats of a project or with an agent are looked up by the
        // computers; in one chat, and by the kind of a file, what is read is searched.
        self.on("messages.search") { [weak self] request, reply in
            catalogue.whenReady {
                guard let named = catalogue.named(request["peer"]) else {
                    reply(value(Api.messages.Messages.messages(.init(messages: [], topics: [], chats: [], users: []))))
                    return
                }
                let side = named.side
                let query = request.string("q")
                let filter = request["filter"] as? Api.MessagesFilter
                let topic = request["top_msg_id"] as? Int32

                var isText = !query.isEmpty
                if let filter {
                    if case .inputMessagesFilterEmpty = filter {
                    } else {
                        isText = false
                    }
                }
                if topic == nil, isText {
                    guard let self, request.int32("offset_id") == 0 else {
                        reply(value(catalogue.page(named, count: 0, messages: [], topics: [])))
                        return
                    }
                    self.search(query, in: named) { messages, _ in
                        reply(messages.map { value(catalogue.page(named, count: $0.count, messages: $0, topics: [])) } ?? .error(400, "SEARCH_REPLACED"))
                    }
                    return
                }

                func runSearch() {
                    var found: [TelegramWorld.Entry] = []
                    for chat in catalogue.chats(named) where chat.isRead(side) {
                        let own = side == .forum ? chat.topic : chat.direct
                        if topic == nil || own == topic {
                            found += chat.world.messages(of: chat, side).filter { $0.id != own && matchesFilter($0, filter: filter, query: query) }
                        }
                    }
                    found.sort(by: { $0.id > $1.id })
                    let slice = cut(found, request)
                    reply(value(catalogue.page(named, count: found.count, messages: slice.entries.map(\.message), topics: [])))
                }

                if let topic, let targetChat = catalogue.chat(named, topic: topic), !targetChat.isRead(side) {
                    targetChat.world.read(targetChat, side) { _ in
                        runSearch()
                    }
                } else {
                    runSearch()
                }
            }
        }
        self.on("messages.getScheduledHistory") { _ in
            value(Api.messages.Messages.messages(.init(messages: [], topics: [], chats: [], users: [])))
        }
        self.on("messages.getHistory") { request, reply in
            catalogue.whenReady {
                guard let named = catalogue.named(request["peer"]) else {
                    reply(.error(400, "PEER_ID_INVALID"))
                    return
                }
                // A forum, or the chat with an agent, as one chat: the last
                // message of each of its chats. Asked for what is newer than
                // the newest, the answer is empty, which is what tells
                // Telegram there is nothing newer.
                let side = named.side
                let chats = catalogue.chats(named)
                let all = chats.map({ (chat: $0, id: $0.world.top(of: $0, side)) }).sorted(by: { $0.id > $1.id })
                let offsetId = request.int32("offset_id")
                var start = 0
                if offsetId != 0 {
                    start = all.firstIndex(where: { $0.id < offsetId }) ?? all.count
                }
                start += Int(request.int32("add_offset"))
                let end = start + Int(max(1, request.int32("limit")))
                var part = start < all.count && end > 0 ? Array(all[max(0, start) ..< min(all.count, end)]) : []
                let maxId = request.int32("max_id")
                let minId = request.int32("min_id")
                if maxId != 0 {
                    part.removeAll(where: { $0.id >= maxId })
                }
                if minId != 0 {
                    part.removeAll(where: { $0.id <= minId })
                }
                // The chat with an agent is shown as this history, each
                // message under its topic, so the topics come with it.
                let tops = part.map { $0.chat.world.last(of: $0.chat, side) }
                let topics: [Api.ForumTopic] = part.map { $0.chat.world.topic($0.chat, side) }
                TelegramServerLog.write("history \(side) offset \(request.int32("offset_id")) add \(request.int32("add_offset")) limit \(request.int32("limit")): \(tops.map(\.id))")
                reply(value(catalogue.page(named, count: chats.count, messages: tops.map(\.message), topics: topics)))
            }
        }

        /// The messages with these ids, of the chats their numbers name.
        func byId(_ named: TelegramCatalogue.Named?, _ wanted: [Int32], reply: @escaping Reply, answer: @escaping ([Api.Message]) -> TelegramAnswer) {
            let side: TelegramWorld.Side = named?.side ?? .agent
            // A message's number names its chat; read the chats it takes.
            var chats: [TelegramWorld.Chat] = []
            var of: [Int32: TelegramWorld.Chat] = [:]
            for number in wanted {
                if let chat = catalogue.chat(named, message: number) {
                    of[number] = chat
                    if !chats.contains(where: { $0 === chat }) {
                        chats.append(chat)
                    }
                }
            }
            // A chat is read only for a message that is not held of it: its
            // opening and the list's line are answered as they stand.
            let unread = chats.filter { chat in
                guard !chat.isRead(side) else {
                    return false
                }
                let held = Set(chat.world.messages(of: chat, side).map(\.id))
                return wanted.contains(where: { of[$0] === chat && !held.contains($0) })
            }
            var left = unread.count
            let finish = { [weak self] in
                var messages: [Api.Message] = []
                for chat in chats {
                    if unread.contains(where: { $0 === chat }) {
                        self?.sync(chat)
                    }
                    let held = chat.world.messages(of: chat, side)
                    for number in wanted where of[number] === chat {
                        if let found = held.first(where: { $0.id == number }) {
                            messages.append(found.message)
                        }
                    }
                }
                reply(answer(messages))
            }
            if left == 0 {
                finish()
                return
            }
            for chat in unread {
                chat.world.read(chat, side) { _ in
                    left -= 1
                    if left == 0 {
                        finish()
                    }
                }
            }
        }

        func ids(_ request: TelegramRequest) -> [Int32] {
            var wanted: [Int32] = []
            for input in (request["id"] as? [Any]) ?? [] {
                if let input = input as? Api.InputMessage, case let .inputMessageID(data) = input {
                    wanted.append(data.id)
                }
            }
            return wanted
        }

        self.on("channels.getMessages") { request, reply in
            catalogue.whenReady {
                guard let named = catalogue.named(request["channel"]) else {
                    reply(.error(400, "CHANNEL_INVALID"))
                    return
                }
                byId(named, ids(request), reply: reply) { messages in
                    value(catalogue.page(named, count: messages.count, messages: messages, topics: []))
                }
            }
        }
        // Messages by the account's own ids: those of the chats with agents.
        self.on("messages.getMessages") { request, reply in
            catalogue.whenReady {
                byId(nil, ids(request), reply: reply) { messages in
                    value(Api.messages.Messages.messages(.init(messages: messages, topics: [], chats: [], users: catalogue.users)))
                }
            }
        }
    }
}
