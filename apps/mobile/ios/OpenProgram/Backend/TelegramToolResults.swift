import Foundation

/// How much of a tool call's result its card shows. A message begins with the
/// start of each result; the rest is shown in steps as it is asked for, and
/// what the computer left out of the chat's rows is read from it then.
struct TelegramToolResult {
    static let start = 1500
    static let step = 16000

    /// Characters of the result shown.
    var shown: Int
    /// The whole result, once the computer has given it.
    var text: String?

    static func key(_ row: TelegramWorld.Row, _ block: [String: Any]) -> String? {
        return (block["tool_call_id"] as? String).map { row.id + "|" + $0 }
    }

    /// The computer has more of the result than the block.
    static func isPartial(_ block: [String: Any]) -> Bool {
        return (block["truncated"] as? Bool) == true || block["full_output"] is [String: Any]
    }

    /// Characters of a block's result its card shows.
    static func shown(_ block: [String: Any]) -> Int {
        return (block["shown"] as? Int) ?? self.start
    }

    static func text(of value: Any?) -> String {
        if let value = value as? String {
            return value
        }
        guard let value, !(value is NSNull), let data = try? JSONSerialization.data(withJSONObject: value, options: [.prettyPrinted, .sortedKeys, .fragmentsAllowed]) else {
            return ""
        }
        return String(data: data, encoding: .utf8) ?? ""
    }
}

extension TelegramWorld {
    /// Rows as the computer gives them, with what was asked for of their results.
    func withResults(_ rows: [Row], of chat: Chat) -> [Row] {
        guard !chat.results.isEmpty else {
            return rows
        }
        return rows.map { row in
            var row = row
            row.blocks = row.blocks.map { block in
                guard let key = TelegramToolResult.key(row, block), let result = chat.results[key] else {
                    return block
                }
                var block = block
                block["shown"] = result.shown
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

    /// Shows the next part of a tool call's result. `completion` gets why not,
    /// or nil once the chat's turns have it.
    func showMore(_ chat: Chat, turn: Int, row index: Int, block place: Int, completion: @escaping (String?) -> Void) {
        let zh = Locale.preferredLanguages.first?.hasPrefix("zh") == true
        guard let rows = chat.turns[turn], rows.indices.contains(index), rows[index].blocks.indices.contains(place),
              let key = TelegramToolResult.key(rows[index], rows[index].blocks[place]) else {
            completion(zh ? "这条回复已变化，请重新打开对话。" : "This reply has changed. Open the chat again.")
            return
        }
        let block = rows[index].blocks[place]
        // The first press goes from the start of the result to one step of it.
        let shown = TelegramToolResult.shown(block) / TelegramToolResult.step * TelegramToolResult.step + TelegramToolResult.step
        let show = { [weak self, weak chat] (text: String?) in
            guard let self, let chat else {
                completion(nil)
                return
            }
            chat.results[key] = TelegramToolResult(shown: shown, text: text ?? chat.results[key]?.text)
            for (turn, rows) in chat.turns where rows.contains(where: { key.hasPrefix($0.id + "|") }) {
                chat.turns[turn] = self.withResults(rows, of: chat)
            }
            completion(nil)
        }
        guard TelegramToolResult.isPartial(block), TelegramToolResult.text(of: block["result"]).count < shown else {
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
