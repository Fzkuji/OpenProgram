import Foundation

/// A chat's turns as the computer has them, by the rules of the web client
/// (`apps/web/lib/chat/transcript/model`).
///
/// A read gives the newest turns. After it every change comes as a numbered
/// `transcript_update`, and the words of a reply being written as text frames,
/// each naming its block and its place there. What does not fit the rows held
/// was missed, and one read brings it. After a lost connection the read says
/// what is held (`position`), and the computer sends what came after it.
///
/// Nothing here is what Telegram shows: `TelegramWorld` makes its rows of the
/// turns that changed.
final class TelegramTranscript {
    /// Text that grows at its end. The computer counts it in UTF-16 units.
    struct Text {
        private(set) var value: String
        private(set) var length: Int

        init(_ value: String = "") {
            self.value = value
            self.length = value.utf16.count
        }

        mutating func append(_ more: String) {
            self.value += more
            self.length += more.utf16.count
        }

        func prefix(_ units: Int) -> String {
            return units >= self.length ? self.value : String(decoding: Array(self.value.utf16.prefix(units)), as: UTF16.self)
        }
    }

    struct Block {
        fileprivate(set) var fields: [String: Any]
        /// The text of a text or thinking block; nil for any other.
        fileprivate(set) var text: Text?

        var id: String {
            return self.fields["id"] as? String ?? ""
        }

        var type: String {
            return self.fields["type"] as? String ?? ""
        }

        fileprivate init(_ item: [String: Any]) {
            self.fields = item
            if ["text", "thinking"].contains(self.type) {
                self.text = Text(item["text"] as? String ?? "")
                self.fields["text"] = nil
            }
        }

        var json: [String: Any] {
            guard let text = self.text else {
                return self.fields
            }
            var json = self.fields
            json["text"] = text.value
            return json
        }
    }

    struct Row {
        let id: String
        fileprivate(set) var fields: [String: Any] { didSet { self.change() } }
        fileprivate(set) var blocks: [Block] { didSet { self.change() } }
        /// The texts of all its blocks, and its thoughts.
        fileprivate(set) var content: Text { didSet { self.change() } }
        fileprivate(set) var thinking: Text { didSet { self.change() } }
        /// Another one whenever something of the row is another.
        fileprivate(set) var version = Row.next()
        private static var versions = 0

        private static func next() -> Int {
            self.versions += 1
            return self.versions
        }

        private mutating func change() {
            self.version = Row.next()
        }

        fileprivate init?(_ item: [String: Any]) {
            guard let id = item["id"] as? String else {
                return nil
            }
            self.id = id
            self.blocks = (item["blocks"] as? [[String: Any]] ?? []).map(Block.init)
            self.content = Text(item["content"] as? String ?? "")
            self.thinking = Text(item["thinking"] as? String ?? "")
            // `tools` says of the calls what their blocks say.
            self.fields = item.filter { !["blocks", "content", "thinking", "tools"].contains($0.key) }
        }

        var role: String {
            return self.fields["role"] as? String ?? ""
        }

        /// Its run has not ended: it is written, or waits for the person.
        var isOpen: Bool {
            return ["pending", "running", "streaming", "paused", "cancelling"].contains(self.fields["status"] as? String ?? "")
        }

        fileprivate var isSettled: Bool {
            return ["done", "completed", "error", "cancelled", "interrupted"].contains(self.fields["status"] as? String ?? "")
        }

        /// The text block being written: the last one of a reply that runs.
        var writing: (block: Int, text: String)? {
            guard self.role == "assistant", self.isOpen, let last = self.blocks.last, last.type == "text", let text = last.text, text.length > 0 else {
                return nil
            }
            return (self.blocks.count - 1, text.value)
        }

        var json: [String: Any] {
            var json = self.fields
            json["blocks"] = self.blocks.map(\.json)
            json["content"] = self.content.value
            if self.thinking.length > 0 {
                json["thinking"] = self.thinking.value
            }
            return json
        }
    }

    struct Turn {
        let id: String
        fileprivate(set) var rows: [Row]

        fileprivate init?(_ item: [String: Any]) {
            guard let id = item["id"] as? String else {
                return nil
            }
            self.id = id
            self.rows = (item["rows"] as? [[String: Any]] ?? []).compactMap(Row.init)
        }

        /// The send of the person's that began it, as their client named it.
        var request: String? {
            return self.rows.first?.fields["clientRequestId"] as? String
        }
    }

    /// What a frame did to the turns held.
    enum Change {
        case none
        /// A text or a thought went on.
        case text(turn: Int, thinking: Bool)
        case rows(Set<Int>)
        /// Something before it was missed: the chat is to be read.
        case missed
    }

    /// The place in the chat of the first turn held.
    private(set) var first = 0
    private(set) var turns: [Turn] = []
    /// The last update taken; nil while the chat is not followed. Nothing is
    /// taken then, and a read begins it again.
    private(set) var revision: Int?
    /// Up to where the turns are the computer's. A Worker that does not send
    /// what came after it says none.
    private(set) var stamp: String?
    /// Text for a block that stands behind one still to come, by row.
    private var early: [String: [[String: Any]]] = [:]

    /// Where the next turn belongs.
    var end: Int {
        return self.first + self.turns.count
    }

    func turn(at place: Int) -> Turn? {
        let index = place - self.first
        return self.turns.indices.contains(index) ? self.turns[index] : nil
    }

    /// Nothing is held any more. The next turn belongs where it did.
    func clear() {
        self.leave()
        self.first = self.end
        self.turns = []
        self.stamp = nil
    }

    /// Nothing that comes is taken until the chat is read again.
    func leave() {
        self.revision = nil
        self.early = [:]
    }

    // MARK: Updates

    /// Takes a `transcript_update`.
    func take(update: [String: Any]) -> Change {
        guard let held = self.revision, let next = update["revision"] as? Int, next > held else {
            return .none
        }
        guard update["previous"] as? Int == held else {
            return .missed
        }
        var changed = Set<Int>()
        for change in update["changes"] as? [[String: Any]] ?? [] {
            guard self.take(change, &changed) else {
                return .missed
            }
        }
        self.revision = next
        if let stamp = update["stamp"] as? String {
            self.stamp = stamp
        }
        return changed.isEmpty ? .none : .rows(changed)
    }

    /// False when it does not go on from what is held.
    private func take(_ change: [String: Any], _ changed: inout Set<Int>) -> Bool {
        switch change["kind"] as? String {
        case "window_stale":
            return false
        case "turn_upsert":
            guard let item = change["turn"] as? [String: Any], let turn = Turn(item) else {
                return true
            }
            let after = change["afterTurnId"] as? String
            if let at = self.turns.firstIndex(where: { $0.id == turn.id }) {
                self.turns[at] = turn
                changed.insert(self.first + at)
            } else if after == self.turns.last?.id {
                self.turns.append(turn)
                changed.insert(self.end - 1)
            } else {
                // One behind a turn that is not held is older than those held.
                return after != nil && !self.turns.contains(where: { $0.id == after })
            }
            return turn.rows.allSatisfy { self.release($0.id) }
        case "row_upsert":
            guard let at = self.index(of: change["turnId"]), let item = change["row"] as? [String: Any], let row = Row(item) else {
                return true
            }
            if let held = self.turns[at].rows.firstIndex(where: { $0.id == row.id }) {
                self.turns[at].rows[held] = row
            } else {
                let after = self.turns[at].rows.firstIndex(where: { $0.id == change["afterRowId"] as? String })
                self.turns[at].rows.insert(row, at: after.map { $0 + 1 } ?? self.turns[at].rows.count)
            }
            changed.insert(self.first + at)
            return self.release(row.id)
        case "item_upsert" where change["list"] as? String == "attachCards":
            // A sub-agent of the reply, by its card.
            guard let at = self.index(of: change["turnId"]), let item = change["item"] as? [String: Any],
                  let row = self.turns[at].rows.firstIndex(where: { $0.id == change["rowId"] as? String }) else {
                return true
            }
            var cards = self.turns[at].rows[row].fields["attachCards"] as? [[String: Any]] ?? []
            if let held = cards.firstIndex(where: { $0["id"] as? String == item["id"] as? String }) {
                cards[held] = item
            } else {
                cards.append(item)
            }
            self.turns[at].rows[row].fields["attachCards"] = cards
            changed.insert(self.first + at)
            return true
        case "item_upsert":
            guard change["list"] as? String == "blocks", let at = self.index(of: change["turnId"]), let item = change["item"] as? [String: Any] else {
                return true
            }
            guard let row = self.turns[at].rows.firstIndex(where: { $0.id == change["rowId"] as? String }),
                  let index = change["index"] as? Int, index <= self.turns[at].rows[row].blocks.count else {
                return false
            }
            if index == self.turns[at].rows[row].blocks.count {
                self.turns[at].rows[row].blocks.append(Block(item))
            } else {
                self.turns[at].rows[row].blocks[index] = Block(item)
            }
            changed.insert(self.first + at)
            return self.release(self.turns[at].rows[row].id)
        case "row_patch":
            guard let at = self.index(of: change["turnId"]), let fields = change["fields"] as? [String: Any],
                  let row = self.turns[at].rows.firstIndex(where: { $0.id == change["rowId"] as? String }) else {
                return true
            }
            var next = self.turns[at].rows[row].json
            for (name, value) in fields {
                next[name] = value is NSNull ? nil : value
            }
            next["id"] = self.turns[at].rows[row].id
            if let next = Row(next) {
                self.turns[at].rows[row] = next
                changed.insert(self.first + at)
            }
            return true
        default:
            return true
        }
    }

    private func index(of turn: Any?) -> Int? {
        // It is nearly always the last one.
        return (turn as? String).flatMap { id in self.turns.lastIndex(where: { $0.id == id }) }
    }

    // MARK: Text as it is written

    /// Takes the text or the thought of a `stream_event`.
    func take(text frame: [String: Any]) -> Change {
        guard self.revision != nil, let id = frame["row_id"] as? String, let (at, row) = self.place(of: id), !self.turns[at].rows[row].isSettled,
              let index = frame["item_index"] as? Int else {
            return .none
        }
        if index > self.turns[at].rows[row].blocks.count {
            self.early[id, default: []].append(frame)
            return .none
        }
        guard let isNew = self.write(frame, at, row, index) else {
            return .missed
        }
        guard isNew else {
            return .none
        }
        return .text(turn: self.first + at, thinking: self.turns[at].rows[row].blocks[index].type == "thinking")
    }

    private func place(of row: String) -> (Int, Int)? {
        for at in self.turns.indices.reversed() {
            if let found = self.turns[at].rows.lastIndex(where: { $0.id == row }) {
                return (at, found)
            }
        }
        return nil
    }

    /// Whether the frame brought anything not held yet; nil: text before it was missed.
    private func write(_ frame: [String: Any], _ at: Int, _ row: Int, _ index: Int) -> Bool? {
        guard let event = frame["event"] as? [String: Any], let type = event["type"] as? String, let text = event["text"] as? String,
              let offset = frame["offset"] as? Int else {
            return false
        }
        let blocks = self.turns[at].rows[row].blocks
        // A block of another kind only stood in for this one.
        let isHeld = index < blocks.count && blocks[index].type == type
        let length = isHeld ? blocks[index].text?.length ?? 0 : 0
        guard offset <= length else {
            return nil
        }
        let more = offset == length ? text : String(decoding: Array(text.utf16.dropFirst(length - offset)), as: UTF16.self)
        guard !more.isEmpty else {
            return false
        }
        if !isHeld {
            var fields: [String: Any] = ["id": frame["item_id"] as? String ?? "", "type": type]
            for name in ["task", "step"] {
                fields[name] = event[name]
            }
            if index < blocks.count {
                self.turns[at].rows[row].blocks[index] = Block(fields)
            } else {
                self.turns[at].rows[row].blocks.append(Block(fields))
            }
        }
        self.turns[at].rows[row].blocks[index].text?.append(more)
        // The frame that begins a block says what stands between it and the text before.
        let whole = (length == 0 && offset == 0 ? event["separator"] as? String ?? "" : "") + more
        if type == "text" {
            self.turns[at].rows[row].content.append(whole)
        } else {
            self.turns[at].rows[row].thinking.append(whole)
        }
        return true
    }

    /// Takes the text that waited for a row's blocks, as far as they are here.
    /// False when some before it was missed.
    private func release(_ id: String) -> Bool {
        guard var waiting = self.early[id], let (at, row) = self.place(of: id) else {
            return true
        }
        if self.turns[at].rows[row].isSettled {
            self.early[id] = nil
            return true
        }
        while let next = waiting.firstIndex(where: { ($0["item_index"] as? Int ?? 0) <= self.turns[at].rows[row].blocks.count }) {
            let frame = waiting.remove(at: next)
            guard self.write(frame, at, row, frame["item_index"] as? Int ?? 0) != nil else {
                return false
            }
        }
        self.early[id] = waiting.isEmpty ? nil : waiting
        return true
    }

    // MARK: Reads

    /// What is held, for the `since` of a read; nil when it cannot be said.
    var position: [String: Any]? {
        guard let stamp = self.stamp, let first = self.turns.first, let last = self.turns.last else {
            return nil
        }
        var replies: [String: Any] = [:]
        for row in self.turns.flatMap(\.rows) where row.role == "assistant" && !row.isSettled {
            guard let block = row.blocks.last, !block.id.isEmpty else {
                continue
            }
            replies[row.id] = ["blocks": row.blocks.count, "last": block.id, "text": block.text?.length ?? 0,
                               "content": row.content.length, "thinking": row.thinking.length] as [String: Any]
        }
        return ["stamp": stamp, "first": first.id, "last": last.id, "replies": replies]
    }

    /// Takes the newest turns from a `session_loaded`: the places of those that
    /// changed, or nil when the answer names something that is not held. Then a
    /// read without `since` is needed.
    func take(read data: [String: Any]) -> Set<Int>? {
        let window = data["window"] as? [String: Any]
        let start = window?["start"] as? Int ?? 0
        var turns: [Turn] = []
        var changed = Set<Int>()
        let held = Dictionary(self.turns.flatMap(\.rows).map { ($0.id, $0) }, uniquingKeysWith: { _, last in last })
        for (offset, item) in (data["turns"] as? [[String: Any]] ?? []).enumerated() {
            guard var turn = Turn(item) else {
                continue
            }
            var isSame = self.turn(at: start + offset)?.id == turn.id && self.turn(at: start + offset)?.rows.count == turn.rows.count
            for (index, row) in turn.rows.enumerated() {
                if row.fields["same"] as? Bool == true {
                    guard let before = held[row.id] else {
                        return nil
                    }
                    turn.rows[index] = Self.around(row, before)
                } else if let kept = row.fields["kept"] as? [String: Any] {
                    guard let before = held[row.id], let next = Self.joined(row, before, kept) else {
                        return nil
                    }
                    turn.rows[index] = next
                    isSame = false
                } else {
                    isSame = false
                }
            }
            if !isSame {
                changed.insert(start + offset)
            }
            turns.append(turn)
        }
        // The turns before the window stay when the answer says that they are
        // the same. A Worker that says nothing of them has given what the
        // window has in common with the turns held.
        let isJoined = self.turns.isEmpty || start < self.first || start > self.end ? false : window?["joins"] as? Bool
            ?? (window?["stamp"] == nil && zip(self.turns.dropFirst(start - self.first), turns).allSatisfy { $0.id == $1.id })
        if isJoined {
            changed.formUnion((start + turns.count) ..< max(self.end, start + turns.count))
            self.turns = self.turns.prefix(start - self.first) + turns
        } else {
            changed.formUnion(self.first ..< self.end)
            changed.formUnion(start ..< start + turns.count)
            self.first = start
            self.turns = turns
        }
        self.revision = window?["revision"] as? Int
        self.stamp = window?["stamp"] as? String
        self.early = [:]
        return changed
    }

    /// Takes a page of older turns from a `session_history_page`: their places.
    func take(page data: [String: Any]) -> Set<Int> {
        let window = data["window"] as? [String: Any]
        let start = window?["start"] as? Int ?? 0
        let turns = (data["turns"] as? [[String: Any]] ?? []).compactMap(Turn.init)
        guard start < self.first, start + turns.count >= self.first else {
            return []
        }
        let places = start ..< self.first
        self.turns = turns.prefix(places.count) + self.turns
        self.first = start
        return Set(places)
    }

    /// The newest turns held, as a read would give them.
    func page(_ count: Int) -> [String: Any] {
        let turns = self.turns.suffix(count)
        var window: [String: Any] = ["start": self.end - turns.count, "total": self.end]
        window["stamp"] = self.stamp
        return ["window": window, "turns": turns.map { ["id": $0.id, "rows": $0.rows.map(\.json)] as [String: Any] }]
    }

    /// What the rows beside a row say of it: the answer names all of it.
    private static let aroundFields = ["order", "steeringReplyId", "continuedBy", "continues", "coveredBy", "siblingIndex", "siblingTotal", "prevSiblingId", "nextSiblingId"]

    private static func around(_ row: Row, _ held: Row) -> Row {
        var next = held
        for name in self.aroundFields {
            next.fields[name] = row.fields[name]
        }
        // None of it is shown on the phone.
        next.version = held.version
        return next
    }

    /// A reply that went on: what is held of it, and what the answer has after that.
    private static func joined(_ row: Row, _ held: Row, _ kept: [String: Any]) -> Row? {
        let count = kept["blocks"] as? Int ?? 0
        guard held.blocks.count >= count else {
            return nil
        }
        var next = row
        next.fields["kept"] = nil
        if let units = kept["text"] as? Int, units > 0 {
            guard held.blocks.count > count, let before = held.blocks[count].text, before.length >= units, !row.blocks.isEmpty else {
                return nil
            }
            next.blocks[0].text = Text(before.prefix(units) + (row.blocks[0].text?.value ?? ""))
        }
        next.blocks = held.blocks.prefix(count) + next.blocks
        for change in kept["changed"] as? [[String: Any]] ?? [] {
            guard let index = change["index"] as? Int, let block = change["block"] as? [String: Any], next.blocks.indices.contains(index) else {
                return nil
            }
            next.blocks[index] = Block(block)
        }
        if let units = kept["content"] as? Int, units > 0 {
            next.content = Text(held.content.prefix(units) + row.content.value)
        }
        if let units = kept["thinking"] as? Int, units > 0 {
            next.thinking = Text(held.thinking.prefix(units) + row.thinking.value)
        }
        return next
    }
}
