import Foundation

/// A sub-agent of a chat whose conversation the person opened under the call
/// that began it. It is a branch of the same chat, which the computer keeps
/// for this phone as a view of its own (`websocket_actions/sub_agent.py`).
final class TelegramSubAgent {
    let job: String
    let head: String
    let view: String
    let transcript = TelegramTranscript()
    /// The read whose answer is still wanted; nil when none is under way.
    private(set) var reading: Int?
    private var reads = 0

    init(job: String, head: String, of chat: TelegramWorld.Chat) {
        self.job = job
        self.head = head
        self.view = "\(chat.id)#sub-agent:\(job.isEmpty ? head : job)"
    }

    func startReading() -> Int {
        self.reads += 1
        self.reading = self.reads
        return self.reads
    }

    /// An answer that is still to come is not taken any more.
    func stopReading() {
        self.reading = nil
    }

    /// Its name in the phone's blocks, as the Web client names it (`subAgentKey`).
    static func key(_ card: [String: Any]) -> String? {
        guard card["rowKind"] as? String == "sub_agent_step", let attach = card["attach"] as? [String: Any] else {
            return nil
        }
        return [attach["job_id"], attach["head_id"]].compactMap { $0 as? String }.first { !$0.isEmpty }
    }

    /// The caller's words, without the line that says whom a message to an
    /// agent is from (`RECEIPT` of `sub-agent-transcripts.ts`).
    static func prompt(_ text: String) -> String {
        guard let receipt = text.range(of: "^\\[(task|message) from [^\\]\n]+\\][^\n]*\n+", options: .regularExpression) else {
            return text
        }
        return String(text[receipt.upperBound...])
    }
}

extension TelegramWorld {
    /// The blocks of a reply, each call that began a sub-agent with the agent
    /// it began (`agent`), and behind them the agents that no call names.
    static func withAgents(_ blocks: [[String: Any]], of row: TelegramTranscript.Row, runs: Bool) -> [[String: Any]] {
        let cards = row.fields["attachCards"] as? [[String: Any]] ?? []
        guard !cards.isEmpty else {
            return blocks
        }
        var blocks = blocks
        for card in cards {
            guard let key = TelegramSubAgent.key(card), let attach = card["attach"] as? [String: Any] else {
                continue
            }
            let agent = ["key": key, "job": attach["job_id"] as? String ?? "", "head": attach["head_id"] as? String ?? ""]
            if let owner = card["blockId"] as? String {
                if let index = blocks.firstIndex(where: { $0["id"] as? String == owner }) {
                    blocks[index]["agent"] = agent
                }
            } else if !runs {
                blocks.append(["type": "tool", "tool": "agent", "input": ["prompt": attach["prompt"] ?? "", "label": attach["label"] ?? ""], "agent": agent])
            }
        }
        return blocks
    }

    /// What of an agent is shown under its call; nil while it is not opened.
    func conversation(_ block: [String: Any], in chat: Chat, within: Set<String>) -> [[String: Any]]? {
        guard let key = (block["agent"] as? [String: String])?["key"], !within.contains(key), let agent = chat.agents[key] else {
            return nil
        }
        return agent.transcript.turns.flatMap(\.rows).compactMap { row in
            if row.role == "user" {
                return ["prompt": TelegramSubAgent.prompt(row.content.value)]
            }
            // Nothing of it is in a draft: it is shown with the passage it is at.
            guard let reply = self.row(row, Row.Source(version: row.version, isStale: chat.stale, isStopped: true), of: chat) else {
                return nil
            }
            return ["text": reply.content, "running": reply.running, "blocks": self.withResults([reply], of: chat, within: within.union([key]))[0].blocks]
        }
    }

    /// Opens the conversation of a sub-agent, or closes it again. `completion`
    /// gets why not, or nil once the chat's turns have it.
    func toggleAgent(_ key: String, in chat: Chat, completion: @escaping (String?) -> Void) {
        if let agent = chat.agents.removeValue(forKey: key) {
            agent.stopReading()
            self.close(agent, of: chat)
            self.showAgents(of: chat)
            return completion(nil)
        }
        guard let found = Self.agent(key, in: chat.turns.values.flatMap { $0 }.flatMap(\.blocks)) else {
            return completion(AppLanguage.isChinese ? "这条回复已变化，请重新打开对话。" : "This reply has changed. Open the chat again.")
        }
        self.read(TelegramSubAgent(job: found["job"] ?? "", head: found["head"] ?? "", of: chat), key, of: chat, completion: completion)
    }

    /// The agent a button names, which may stand in the conversation of another.
    private static func agent(_ key: String, in blocks: [[String: Any]]) -> [String: String]? {
        for block in blocks {
            if let agent = block["agent"] as? [String: String], agent["key"] == key {
                return agent
            }
            for said in block["conversation"] as? [[String: Any]] ?? [] {
                if let agent = self.agent(key, in: said["blocks"] as? [[String: Any]] ?? []) {
                    return agent
                }
            }
        }
        return nil
    }

    private func read(_ agent: TelegramSubAgent, _ key: String, of chat: Chat, completion: @escaping (String?) -> Void) {
        let zh = AppLanguage.isChinese
        let read = agent.startReading()
        self.request(["action": "load_sub_agent_transcript", "session_id": chat.id, "job_id": agent.job, "head_id": agent.head]) { [weak self, weak chat] type, data in
            guard let self, let chat, agent.reading == read else {
                return completion(nil)
            }
            agent.stopReading()
            if type == "timeout" {
                return completion(zh ? "电脑没有回应，请重试。" : "The computer did not answer. Try again.")
            }
            guard type == "sub_agent_transcript", data["error"] as? String == nil else {
                return completion(zh ? "电脑读不到这个子任务的对话。" : "The computer could not read this agent's conversation.")
            }
            guard !(data["turns"] as? [Any] ?? []).isEmpty, agent.transcript.take(read: data) != nil else {
                return completion(zh ? "这个子任务还没有写任何内容。" : "This agent has not written anything yet.")
            }
            chat.agents[key] = agent
            self.showAgents(of: chat)
            completion(nil)
        }
    }

    /// Reads the opened agents again that are not followed: after a lost
    /// connection, or once something of them was missed.
    func followAgents(of chat: Chat) {
        guard chat.opened else {
            return
        }
        for (key, agent) in chat.agents where agent.transcript.revision == nil && agent.reading == nil {
            self.read(agent, key, of: chat) { [weak self, weak chat] refusal in
                guard let self, let chat else {
                    return
                }
                guard refusal != nil else {
                    return self.agentsChanged(in: chat)
                }
                self.queue.asyncAfter(deadline: .now() + 15.0) { [weak self, weak chat] in
                    if let self, let chat, self.connected {
                        self.followAgents(of: chat)
                    }
                }
            }
        }
    }

    /// A frame for one of the chat's agents.
    func take(_ change: TelegramTranscript.Change, of agent: TelegramSubAgent, in chat: Chat) {
        switch change {
        case .none:
            break
        case .missed:
            agent.transcript.leave()
            self.followAgents(of: chat)
        case .rows, .text:
            self.agentsChanged(in: chat)
        }
    }

    /// Nothing of the chat is shown any more, or it is not connected.
    func leaveAgents(of chat: Chat, closes: Bool) {
        for agent in chat.agents.values where agent.transcript.revision != nil || agent.reading != nil {
            agent.stopReading()
            agent.transcript.leave()
            if closes {
                self.close(agent, of: chat)
            }
        }
    }

    private func close(_ agent: TelegramSubAgent, of chat: Chat) {
        self.connection.send(["action": "close_view", "session_id": chat.id, "view": agent.view])
    }

    /// Gives the turns with an opened agent what it says now.
    func showAgents(of chat: Chat) {
        for (turn, rows) in chat.turns where rows.contains(where: { $0.blocks.contains { $0["agent"] != nil } }) {
            chat.turns[turn] = self.withResults(rows, of: chat)
        }
    }
}
