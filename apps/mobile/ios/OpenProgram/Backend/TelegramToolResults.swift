import Foundation

/// How much of a tool call's input and result its card shows. A message begins
/// with the start of each; the rest is shown in steps as it is asked for, and
/// what the computer left out of a result in the chat's rows is read from it then.
struct TelegramToolResult {
    /// What of a call "Show more" is about.
    enum Part: String {
        case input, result

        /// Where a block notes how much of it is shown.
        fileprivate var key: String {
            return self == .input ? "shown_input" : "shown"
        }
    }

    static let start = 1500
    static let step = 16000

    /// Characters shown, of the parts more was asked for of.
    var shown: [Part: Int] = [:]
    /// The whole result, once the computer has given it.
    var text: String?

    static func key(_ row: TelegramWorld.Row, _ block: [String: Any]) -> String? {
        return (block["tool_call_id"] as? String).map { row.id + "|" + $0 }
    }

    /// The computer has more of the result than the block.
    static func isPartial(_ block: [String: Any]) -> Bool {
        return (block["truncated"] as? Bool) == true || block["full_output"] is [String: Any]
    }

    /// Characters of a part of a call its card shows.
    static func shown(_ block: [String: Any], _ part: Part = .result) -> Int {
        return (block[part.key] as? Int) ?? self.start
    }

    /// More of the call than its start was asked for, or what its agent said.
    static func isOpened(_ block: [String: Any]) -> Bool {
        return block["conversation"] != nil || block[Part.input.key] != nil || block[Part.result.key] != nil
    }

    static func text(of value: Any?) -> String {
        if let value = value as? String {
            return value
        }
        guard let value, !(value is NSNull), let data = try? JSONSerialization.data(withJSONObject: value, options: [.prettyPrinted, .sortedKeys, .fragmentsAllowed, .withoutEscapingSlashes]) else {
            return ""
        }
        return String(data: data, encoding: .utf8) ?? ""
    }
}

extension TelegramWorld {
    /// Rows as the computer gives them, with what was asked for of their
    /// results and of the agents they began. `within`: the agents whose
    /// conversation the rows are, which is not shown in itself.
    func withResults(_ rows: [Row], of chat: Chat, within: Set<String> = []) -> [Row] {
        guard !chat.results.isEmpty || !chat.agents.isEmpty || rows.contains(where: { $0.blocks.contains { $0["conversation"] != nil } }) else {
            return rows
        }
        return rows.map { row in
            guard row.blocks.contains(where: { block in
                let agent = (block["agent"] as? [String: String])?["key"]
                return block["conversation"] != nil || agent.map { chat.agents[$0] != nil } ?? false || TelegramToolResult.key(row, block).map { chat.results[$0] != nil } ?? false
            }) else {
                return row
            }
            var row = row
            row.blocks = row.blocks.map { block in
                var block = block
                block["conversation"] = self.conversation(block, in: chat, within: within)
                guard let key = TelegramToolResult.key(row, block), let result = chat.results[key] else {
                    return block
                }
                for (part, shown) in result.shown {
                    block[part.key] = shown
                }
                if let text = result.text {
                    block["result"] = text
                    block["truncated"] = nil
                    block["full_output"] = nil
                }
                return block
            }
            return row
        }
    }

    /// Shows the next step of a tool call's input or result. `completion` gets
    /// why not, or nil once the chat's turns have it.
    func showMore(_ chat: Chat, turn: Int, row index: Int, block place: Int, part: TelegramToolResult.Part, completion: @escaping (String?) -> Void) {
        let zh = AppLanguage.isChinese
        guard let rows = chat.turns[turn], rows.indices.contains(index), rows[index].blocks.indices.contains(place),
              let key = TelegramToolResult.key(rows[index], rows[index].blocks[place]) else {
            completion(zh ? "这条回复已变化，请重新打开对话。" : "This reply has changed. Open the chat again.")
            return
        }
        let block = rows[index].blocks[place]
        // The first press goes from the start to one step.
        let shown = TelegramToolResult.shown(block, part) / TelegramToolResult.step * TelegramToolResult.step + TelegramToolResult.step
        let show = { [weak self, weak chat] (text: String?) in
            guard let self, let chat else {
                completion(nil)
                return
            }
            var result = chat.results[key] ?? TelegramToolResult()
            result.shown[part] = shown
            result.text = text ?? result.text
            chat.results[key] = result
            for (turn, rows) in chat.turns where rows.contains(where: { key.hasPrefix($0.id + "|") }) {
                chat.turns[turn] = self.withResults(rows, of: chat)
            }
            completion(nil)
        }
        guard part == .result, TelegramToolResult.isPartial(block), TelegramToolResult.text(of: block["result"]).count < shown else {
            show(nil)
            return
        }
        guard let message = block["message_id"] as? String, let node = block["node_id"] as? String else {
            completion(zh ? "电脑没有保存完整输出。" : "The computer did not keep the whole output.")
            return
        }
        self.request(["action": "get_full_tool_output", "session_id": chat.id, "message_id": message, "node_id": node]) { type, data in
            if type == "full_tool_output", data["error"] == nil {
                show(TelegramToolResult.text(of: data["result"]))
            } else if type == "timeout" {
                completion(zh ? "电脑没有回应，请重试。" : "The computer did not answer. Try again.")
            } else {
                completion(zh ? "电脑上找不到完整输出。" : "The computer does not have the whole output.")
            }
        }
    }
}
