import Foundation

extension TelegramRich {
    /// The tools whose calls a reply's card shows as its focus and its steps,
    /// and not as calls.
    static let quietTools: Set<String> = ["update_focus", "update_steps"]

    /// What a message is compared by, instead of its text: Telegram is told
    /// of one when it is another. It counts in this run of the app alone.
    static func mark(_ text: String, steps: Int? = nil) -> Int {
        var hasher = Hasher()
        self.combine(text, into: &hasher)
        hasher.combine(steps)
        return hasher.finalize()
    }

    /// The same of what a reply shows beside its words: its thinking, its
    /// tool calls, what the person chose to see of them, and the details of
    /// its failure. Nil: none of it.
    static func steps(_ blocks: [[String: Any]], running: Bool, thinkingOverrides: [Int: ThinkingDisplay]) -> Int? {
        var hasher = Hasher()
        var isEmpty = true
        for block in blocks {
            switch block["type"] as? String {
            case "thinking":
                guard let text = block["text"] as? String, !text.isEmpty else {
                    continue
                }
                self.combine(text, into: &hasher)
            case "tool":
                let name = block["tool"] as? String ?? ""
                hasher.combine(name)
                self.combine(block["input"], into: &hasher)
                if !self.quietTools.contains(name) {
                    self.combine(block["result"], into: &hasher)
                    hasher.combine(block["running"] as? Bool == true)
                    hasher.combine(block["is_error"] as? Bool == true)
                    // A card with more of a call opened than its start is unfolded.
                    hasher.combine(TelegramToolResult.isOpened(block))
                    hasher.combine(TelegramToolResult.shown(block))
                    hasher.combine(TelegramToolResult.shown(block, .input))
                    hasher.combine(TelegramToolResult.isPartial(block))
                    hasher.combine(block["agent"] as? [String: String])
                    for said in block["conversation"] as? [[String: Any]] ?? [] {
                        self.combine(said["prompt"], into: &hasher)
                        self.combine(said["text"], into: &hasher)
                        hasher.combine(self.steps(said["blocks"] as? [[String: Any]] ?? [], running: said["running"] as? Bool == true, thinkingOverrides: [:]))
                    }
                }
            case "failure":
                self.combine(block["detail"], into: &hasher)
            default:
                continue
            }
            isEmpty = false
        }
        for (group, display) in thinkingOverrides.sorted(by: { $0.key < $1.key }) {
            hasher.combine(group)
            hasher.combine(display)
            isEmpty = false
        }
        guard !isEmpty else {
            return nil
        }
        hasher.combine(running)
        return hasher.finalize()
    }

    private static func combine(_ value: Any?, into hasher: inout Hasher) {
        if var text = value as? String {
            // By its bytes: a text as JSON gives it is slow to compare as a `String`.
            hasher.combine(text.utf8.count)
            text.withUTF8 { hasher.combine(bytes: UnsafeRawBufferPointer($0)) }
        } else if let value, !(value is NSNull) {
            hasher.combine(try? JSONSerialization.data(withJSONObject: value, options: [.sortedKeys, .fragmentsAllowed]))
        }
    }
}
