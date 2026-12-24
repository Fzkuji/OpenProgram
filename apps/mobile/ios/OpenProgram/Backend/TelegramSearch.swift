import Foundation
import TelegramApi

private func value(_ object: TLObjectBacked) -> TelegramAnswer {
    return .value(TelegramResponse.data(object))
}

/// Search in conversations: a computer searches its own, whether the phone
/// has read them or not, and names each conversation once, by the message
/// that says most about it or by its title.
extension TelegramWorld {
    /// A conversation a search found.
    struct Found {
        let chat: Chat
        /// The message it was found by; nil for its title.
        var message: (id: String, text: String, out: Bool, date: Int32)?
    }

    /// A search the computer is asked for. A second one with the same words
    /// is answered with it, and one with others takes its place.
    final class Search {
        let query: String
        var waiting: [([Found]?) -> Void]

        init(_ query: String, _ completion: @escaping ([Found]?) -> Void) {
            self.query = query
            self.waiting = [completion]
        }
    }

    /// As many conversations as one search names.
    private static var limit: Int { return 100 }

    /// `field` is the part of the screen that searches. Answered with nil
    /// when another search of the same field took the place of this one.
    func search(_ query: String, project: Project? = nil, agent: Agent? = nil, field: String, completion: @escaping ([Found]?) -> Void) {
        guard !self.isDemo, self.connected else {
            completion(self.held(query))
            return
        }
        if let search = self.searches[field], search.query == query {
            search.waiting.append(completion)
            return
        }
        let search = Search(query, completion)
        self.searches[field]?.waiting.forEach { $0(nil) }
        self.searches[field] = search
        var frame: [String: Any] = ["action": "search_messages", "query": query, "include_archived": false, "include_titles": true, "group_by_session": true, "limit": Self.limit, "search_scope": field]
        if let project, !project.isDefault {
            // What belongs to no project is shown in the default one, and the computer does not name that as its project.
            frame["project_id"] = project.id
        }
        if let agent {
            frame["agent_id"] = agent.id
        }
        self.request(frame) { [weak self] type, data in
            guard let self, self.searches[field] === search else {
                return
            }
            self.searches[field] = nil
            let found = type == "search_results" ? self.found(data) : self.held(query)
            search.waiting.forEach { $0(found) }
        }
    }

    private func found(_ data: [String: Any]) -> [Found] {
        return ((data["results"] as? [[String: Any]]) ?? []).compactMap { item in
            // One of a computer linked to this one is that computer's.
            guard item["machine_id"] == nil, let chat = (item["session_id"] as? String).flatMap({ self.chats[$0] }) else {
                return nil
            }
            guard item["match_kind"] as? String == "message", let id = item["message_id"] as? String, let text = item["preview"] as? String, !text.isEmpty else {
                return Found(chat: chat)
            }
            let date = (item["timestamp"] as? Double).map { Int32($0) } ?? chat.updated
            return Found(chat: chat, message: (id, text, item["role"] as? String == "user", date))
        }
    }

    /// What the phone holds of a computer that cannot be asked.
    private func held(_ query: String) -> [Found] {
        return self.chats.values.compactMap { chat in
            for turn in chat.turns.keys.sorted(by: >) {
                if let row = chat.turns[turn]?.last(where: { $0.content.localizedCaseInsensitiveContains(query) }) {
                    return Found(chat: chat, message: (row.id, row.content, row.role == "user", row.date == 0 ? chat.updated : row.date))
                }
            }
            return [chat.title, chat.preview, chat.last?.text ?? ""].contains(where: { $0.localizedCaseInsensitiveContains(query) }) ? Found(chat: chat) : nil
        }
    }

    /// A conversation a search found, as the message Telegram shows for it.
    /// Telegram keeps nothing of a search, so none of it is noted as handed.
    func message(_ found: Found, _ side: Side) -> Api.Message {
        let chat = found.chat
        let entries = self.messages(of: chat, side)
        guard let message = found.message else {
            return entries[entries.count - 1].message
        }
        let id = self.number(chat, side, .found(message: message.id), at: message.date, after: entries[0].id)
        return entries.first(where: { $0.id == id })?.message ?? self.message(chat, side, id: id, out: message.out, text: message.text, date: message.date)
    }

    /// Reads a chat back to a message a search found, which Telegram names by
    /// the number it was given then; the answer is the number it has now.
    func reach(_ chat: Chat, _ side: Side, _ id: Int32, completion: @escaping (Int32) -> Void) {
        let counted = self.counted(chat, side)
        guard case let .found(message) = self.catalogue.identity.spot(in: counted.space, id: id)?.spot else {
            completion(id)
            return
        }
        let first = chat.transcript.first
        let isRead = chat.turns.values.contains(where: { $0.contains(where: { $0.id == message }) })
        let earliest = chat.turns.min(by: { $0.key < $1.key })?.value.first?.date ?? 0
        guard !isRead, first > 0, earliest >= TelegramIdentity.second(of: id) else {
            // The rows have their numbers from here on.
            _ = self.messages(of: chat, side)
            completion(self.catalogue.identity.found(in: counted.space, chat: counted.chat, message: message) ?? id)
            return
        }
        self.read(chat, backTo: first - 1) { [weak self, weak chat] _ in
            guard let self, let chat, chat.transcript.first < first else {
                completion(id)
                return
            }
            self.reach(chat, side, id, completion: completion)
        }
    }
}

extension TelegramServer {
    /// The conversations with `query`, of every computer that has the row, or
    /// of all rows. Nil when the person has typed on.
    func search(_ query: String, in named: TelegramCatalogue.Named?, folder: Int32 = 0, completion: @escaping ([Api.Message]?, [TelegramWorld.Chat]) -> Void) {
        let side = named?.side ?? (folder == 1 ? .agent : .forum)
        let field = named?.row.key ?? "all\(folder)"
        var asked: [(world: TelegramWorld, project: TelegramWorld.Project?, agent: TelegramWorld.Agent?)] = []
        switch named {
        case let .forum(project):
            asked = project.parts.map { ($0.world, $0.project, nil) }
        case let .agent(agent):
            asked = self.catalogue.worlds.compactMap { world in world.agent(user: agent.user).map { (world, nil, $0) } }
        case nil:
            asked = self.catalogue.worlds.map { ($0, nil, nil) }
        }
        var left = asked.count
        var isLate = false
        var messages: [Api.Message] = []
        var chats: [TelegramWorld.Chat] = []
        guard left > 0 else {
            completion([], [])
            return
        }
        for (world, project, agent) in asked {
            world.search(query, project: project, agent: agent, field: field) { [weak self] found in
                left -= 1
                isLate = isLate || found == nil
                for item in found ?? [] where world.place(item.chat, side) != nil {
                    if let row = named?.row, self?.catalogue.rows(of: item.chat).contains(row) != true {
                        continue
                    }
                    messages.append(world.message(item, side))
                    chats.append(item.chat)
                }
                if left == 0 {
                    completion(isLate ? nil : messages, chats)
                }
            }
        }
    }

    func registerSearch() {
        let catalogue = self.catalogue

        // The search over the lists. All that is found is in the first
        // answer: a computer that is not connected is not waited for.
        self.on("messages.searchGlobal") { [weak self] request, reply in
            catalogue.whenReady {
                let query = request.string("q").trimmingCharacters(in: .whitespacesAndNewlines)
                var isText = true
                if let filter = request["filter"] as? Api.MessagesFilter {
                    if case .inputMessagesFilterEmpty = filter {
                    } else {
                        isText = false
                    }
                }
                // Bits 1 to 3: only channels, only groups, only people. Nothing here is a channel.
                guard let self, !query.isEmpty, isText, !request.flag(1), request.int32("offset_id") == 0 else {
                    reply(value(Api.messages.Messages.messages(.init(messages: [], topics: [], chats: [], users: []))))
                    return
                }
                self.search(query, in: nil, folder: request.int32("folder_id")) { messages, chats in
                    guard let messages else {
                        reply(.error(400, "SEARCH_REPLACED"))
                        return
                    }
                    let channels = Set(chats.map(\.channel))
                    reply(value(Api.messages.Messages.messages(.init(messages: messages, topics: [], chats: catalogue.projects.filter { channels.contains($0.channel) }.map(catalogue.channel), users: catalogue.users))))
                }
            }
        }
    }
}
