import Foundation

/// The numbers Telegram knows OpenProgram's things by. A project is a forum
/// (a channel id), a chat is a topic in it and in the chat with its agent, an
/// agent is a user; Telegram keeps what it has read under these numbers, so
/// each is given once and kept in a file.
///
/// Telegram shows messages in the order of their ids, which a datacenter
/// gives out as messages are written, and it can show a forum, or the chat
/// with an agent, as one chat with every topic's messages in it. So a message
/// is numbered by its second, by the next free number when that one is
/// taken, and keeps the number it was given. A forum counts its own messages;
/// the chats with agents share the account's.
///
/// A forum may hold the chats of several computers, and two computers may
/// have a chat with the same id. So everything is named by its computer and
/// its id there (`name`).
final class TelegramIdentity {
    /// What a number stands for in its chat: the message its topic opens
    /// with, the list's line of a chat not read yet, a row of a turn, or one
    /// more of the files a row carries (a message has one), or that the
    /// chat could not be read.
    enum Spot: Equatable {
        case opening
        case line
        case row(turn: Int, row: Int)
        case part(turn: Int, row: Int, part: Int)
        /// A request, by its id on the computer: the same in every run of the app.
        case wait(id: String)
        case failure
        /// A message a search found, by its id on the computer. Where in the
        /// chat it stands is known once the chat is read back to it.
        case found(message: String)

        fileprivate static let openingName = "o"
        fileprivate static let lineName = "l"
        private static let foundName = "s."

        fileprivate var name: String {
            switch self {
            case .opening:
                return Spot.openingName
            case .line:
                return Spot.lineName
            case let .row(turn, row):
                return "\(turn).\(row)"
            case let .part(turn, row, part):
                return "\(turn).\(row).\(part)"
            case let .wait(id):
                return "w.\(id)"
            case .failure:
                return "f"
            case let .found(message):
                return Spot.foundName + message
            }
        }

        fileprivate init?(name: String) {
            if name == Spot.openingName {
                self = .opening
                return
            }
            if name == Spot.lineName {
                self = .line
                return
            }
            if name.hasPrefix(Spot.foundName) {
                self = .found(message: String(name.dropFirst(Spot.foundName.count)))
                return
            }
            if name.hasPrefix("w.") {
                self = .wait(id: String(name.dropFirst(2)))
                return
            }
            if name == "f" {
                self = .failure
                return
            }
            let parts = name.split(separator: ".").compactMap { Int($0) }
            switch parts.count {
            case 2:
                self = .row(turn: parts[0], row: parts[1])
            case 3:
                self = .part(turn: parts[0], row: parts[1], part: parts[2])
            default:
                return nil
            }
        }
    }

    private struct Stamps: Codable {
        var opening: Int32
        /// The second the list's line stands at, and its id.
        var line: [Int32]?
        /// The row that line is since the chat was read.
        var top: String?
        var rows: [String: Int32] = [:]
        /// The messages searches found, by their ids on the computer.
        var found: [String: Int32]?
    }

    private struct Stored: Codable {
        var counting: Int?
        /// How a forum's chats are named. Without it: by their id alone,
        /// from when a forum was one computer's project (`nameByComputer`).
        var naming: Int?
        /// By project; those shown as one row have the same number.
        var channels: [String: Int64] = [:]
        /// The highest forum number given: the number of a row that joined
        /// another is not given again, since Telegram may hold it.
        var lastChannel: Int64?
        var users: [String: Int64] = [:]
        /// By where the messages are counted, then by chat.
        var numbers: [String: [String: Stamps]]?
    }

    /// One change of the numbers, as a line of the journal has it.
    private enum Change {
        case channel(String, Int64)
        case user(String, Int64)
        /// A chat's numbers, all at once.
        case chat(Int64, String, Stamps)
        case line(Int64, String, second: Int32, id: Int32)
        /// `top`: it is the row the list's line is since the chat was read.
        case row(Int64, String, String, id: Int32, top: Bool)
        case found(Int64, String, message: String, id: Int32)
        case renamed(Int64, String, to: String)
        case released(Int64, String)

        var fields: [Any] {
            switch self {
            case let .channel(project, channel):
                return ["channel", channel, project]
            case let .user(name, user):
                return ["user", user, name]
            case let .chat(space, chat, held):
                return ["chat", space, chat, held.opening, held.line ?? [], held.top ?? "", held.rows, held.found ?? [:]]
            case let .line(space, chat, second, id):
                return ["line", space, chat, second, id]
            case let .row(space, chat, row, id, top):
                return ["row", space, chat, row, id, top]
            case let .found(space, chat, message, id):
                return ["found", space, chat, message, id]
            case let .renamed(space, chat, to):
                return ["renamed", space, chat, to]
            case let .released(space, chat):
                return ["released", space, chat]
            }
        }

        init?(_ fields: [Any]) {
            guard fields.count > 2, let kind = fields[0] as? String, let number = fields[1] as? Int64, let name = fields[2] as? String else {
                return nil
            }
            switch kind {
            case "channel":
                self = .channel(name, number)
            case "user":
                self = .user(name, number)
            case "chat":
                guard fields.count > 7, let opening = fields[3] as? Int32, let line = fields[4] as? [Int32], let top = fields[5] as? String, let rows = fields[6] as? [String: Int32], let found = fields[7] as? [String: Int32] else {
                    return nil
                }
                self = .chat(number, name, Stamps(opening: opening, line: line.isEmpty ? nil : line, top: top.isEmpty ? nil : top, rows: rows, found: found.isEmpty ? nil : found))
            case "line":
                guard fields.count > 4, let second = fields[3] as? Int32, let id = fields[4] as? Int32 else {
                    return nil
                }
                self = .line(number, name, second: second, id: id)
            case "row":
                guard fields.count > 5, let row = fields[3] as? String, let id = fields[4] as? Int32, let top = fields[5] as? Bool else {
                    return nil
                }
                self = .row(number, name, row, id: id, top: top)
            case "found":
                guard fields.count > 4, let message = fields[3] as? String, let id = fields[4] as? Int32 else {
                    return nil
                }
                self = .found(number, name, message: message, id: id)
            case "renamed":
                guard fields.count > 3, let to = fields[3] as? String else {
                    return nil
                }
                self = .renamed(number, name, to: to)
            case "released":
                self = .released(number, name)
            default:
                return nil
            }
        }
    }

    static let selfId: Int64 = 100
    /// Where the messages of the chats with agents are counted; a forum's
    /// are counted under its channel id.
    static let account: Int64 = 0

    /// Seconds are counted from 2020, which leaves ids until 2088.
    private static let epoch: Int32 = 1_577_836_800
    /// The way of numbering the file is written in.
    private static let counting = 2
    private static let naming = 1

    /// What a project, a chat or an agent of a computer is called here.
    static func name(_ computer: String, _ id: String) -> String {
        return computer + "/" + id
    }

    private static var folder: URL? {
        return FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
    }

    /// All numbers, as they were when it was written.
    private static var file: URL? {
        return self.folder?.appendingPathComponent("telegram-identity.json")
    }

    /// A line for each change since: a file that has every number of every
    /// chat is not written again for one message.
    private static var journalFile: URL? {
        return self.folder?.appendingPathComponent("telegram-identity.log")
    }

    /// After so many lines both are put together, and as the app starts after so many.
    private static let lineLimit = (running: 20_000, starting: 1000)

    /// What `renew` read, for the one that is made next: the file is large,
    /// and both are run before the first screen.
    private static var read: Stored?

    /// What `Stored` holds, but the numbers.
    private var stored = Stored(counting: TelegramIdentity.counting, naming: TelegramIdentity.naming)
    /// The numbers, by where the messages are counted, then by chat.
    private var numbers: [Int64: [String: Stamps]] = [:]
    /// The numbers given, and what each stands for (`Spot.name`).
    private var taken: [Int64: [Int32: (chat: String, spot: String)]] = [:]
    private let writing = DispatchQueue(label: "ai.openprogram.telegram.identity", qos: .utility)
    /// How many lines the journal has.
    private var lines = 0
    /// Used on `writing`.
    private var journal: FileHandle?

    /// Telegram keeps what it read under the numbers it was given. Numbers
    /// of another way of counting stand for nothing now, so what Telegram
    /// kept under them goes with them, and it reads the computer again. So it
    /// does when the numbers are gone and what Telegram kept is not.
    static func renew(rootPath: String) {
        guard let url = self.file else {
            return
        }
        guard FileManager.default.fileExists(atPath: url.path) else {
            try? FileManager.default.removeItem(atPath: rootPath)
            return
        }
        guard let data = try? Data(contentsOf: url) else {
            return
        }
        if let stored = try? JSONDecoder().decode(Stored.self, from: data), stored.counting == self.counting {
            self.read = stored
            return
        }
        try? FileManager.default.removeItem(at: url)
        if let journal = self.journalFile {
            try? FileManager.default.removeItem(at: journal)
        }
        try? FileManager.default.removeItem(atPath: rootPath)
    }

    init() {
        if let folder = TelegramIdentity.folder {
            try? FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        }
        let read = TelegramIdentity.read ?? TelegramIdentity.file.flatMap { try? Data(contentsOf: $0) }.flatMap { try? JSONDecoder().decode(Stored.self, from: $0) }
        TelegramIdentity.read = nil
        var isWhole = false
        if let stored = read, stored.counting == TelegramIdentity.counting {
            isWhole = stored.naming != nil
            self.stored = stored
            self.stored.numbers = nil
            for (name, chats) in stored.numbers ?? [:] {
                if let space = Int64(name) {
                    self.numbers[space] = chats
                }
            }
            if stored.naming == nil {
                self.nameByComputer()
            }
        }
        if !self.readJournal() || !isWhole {
            self.gather()
        }
        for (space, chats) in self.numbers {
            var taken: [Int32: (chat: String, spot: String)] = [:]
            for (chat, held) in chats {
                for (message, id) in held.found ?? [:] {
                    taken[id] = (chat, Spot.found(message: message).name)
                }
                taken[held.opening] = (chat, Spot.openingName)
                if let line = held.line, line.count == 2 {
                    taken[line[1]] = (chat, Spot.lineName)
                }
                for (name, id) in held.rows {
                    taken[id] = (chat, name)
                }
            }
            self.taken[space] = taken
        }
    }

    /// Every number stays: only what a forum's chats are called changes.
    private func nameByComputer() {
        self.stored.naming = TelegramIdentity.naming
        for (project, channel) in self.stored.channels {
            guard let computer = project.split(separator: "/", maxSplits: 1).first.map(String.init), let chats = self.numbers[channel] else {
                continue
            }
            self.numbers[channel] = Dictionary(uniqueKeysWithValues: chats.map { (TelegramIdentity.name(computer, $0.key), $0.value) })
        }
    }

    // MARK: The files

    /// Takes the changes since the file was written. One it has already is
    /// made again, which changes nothing. False when the two are to be put together.
    private func readJournal() -> Bool {
        guard let url = TelegramIdentity.journalFile, let data = try? Data(contentsOf: url) else {
            return false
        }
        for line in data.split(separator: UInt8(ascii: "\n")) {
            if let fields = (try? JSONSerialization.jsonObject(with: line)) as? [Any], let change = Change(fields) {
                self.make(change)
                self.lines += 1
            }
        }
        // The app may have been ended while it wrote the last line.
        guard self.lines < TelegramIdentity.lineLimit.starting, data.isEmpty || data.last == UInt8(ascii: "\n") else {
            return false
        }
        self.journal = try? FileHandle(forWritingTo: url)
        _ = try? self.journal?.seekToEnd()
        return self.journal != nil
    }

    private func make(_ change: Change) {
        switch change {
        case let .channel(project, channel):
            self.stored.lastChannel = max(self.stored.lastChannel ?? 1000, self.stored.channels.values.max() ?? 1000, channel)
            self.stored.channels[project] = channel
        case let .user(name, user):
            self.stored.users[name] = user
        case let .chat(space, chat, held):
            self.numbers[space, default: [:]][chat] = held
        case let .line(space, chat, second, id):
            self.numbers[space]?[chat]?.line = [second, id]
            self.numbers[space]?[chat]?.top = nil
        case let .row(space, chat, row, id, top):
            self.numbers[space]?[chat]?.rows[row] = id
            if top {
                self.numbers[space]?[chat]?.top = row
            }
        case let .found(space, chat, message, id):
            var found = self.numbers[space]?[chat]?.found ?? [:]
            found[message] = id
            self.numbers[space]?[chat]?.found = found
        case let .renamed(space, chat, to):
            if let held = self.numbers[space]?.removeValue(forKey: chat) {
                self.numbers[space]?[to] = held
            }
        case let .released(space, chat):
            self.numbers[space]?[chat] = nil
        }
    }

    private func change(_ change: Change) {
        self.make(change)
        self.lines += 1
        if self.lines > TelegramIdentity.lineLimit.running {
            self.gather()
            return
        }
        self.writing.async {
            if let line = try? JSONSerialization.data(withJSONObject: change.fields) {
                try? self.journal?.write(contentsOf: line + [UInt8(ascii: "\n")])
            }
        }
    }

    /// Waits until every number given is written.
    func finish() {
        self.writing.sync {}
    }

    /// Writes all numbers to the file and begins the journal anew.
    private func gather() {
        var stored = self.stored
        stored.numbers = Dictionary(uniqueKeysWithValues: self.numbers.map { (String($0.key), $0.value) })
        self.lines = 0
        self.writing.async {
            guard let file = TelegramIdentity.file, let url = TelegramIdentity.journalFile else {
                return
            }
            do {
                try JSONEncoder().encode(stored).write(to: file, options: .atomic)
                try Data().write(to: url)
            } catch {
                // The journal still has what the file has not.
            }
            try? self.journal?.close()
            self.journal = try? FileHandle(forWritingTo: url)
            _ = try? self.journal?.seekToEnd()
        }
    }

    /// The computers whose things have numbers.
    var computers: Set<String> {
        return Set((Array(self.stored.channels.keys) + Array(self.stored.users.keys)).filter { $0.contains("/") }.compactMap { $0.split(separator: "/", maxSplits: 1).first.map(String.init) })
    }

    /// The forums the rows of the project list are. A row is one project, or
    /// the same project on several computers; `rows` names the projects of
    /// each and has every row shown, because a number goes to one of them.
    ///
    /// When rows become one, the lowest number stays, which is the oldest,
    /// and the others' chats are numbered in its forum. When a row becomes
    /// two, the first of them keeps the number.
    func channels(of rows: [[String]]) -> [Int64] {
        var given = Set<Int64>()
        var result: [Int64] = []
        for row in rows {
            let held = row.compactMap { self.stored.channels[$0] }.filter { !given.contains($0) }
            let channel = held.min() ?? max(self.stored.lastChannel ?? 1000, self.stored.channels.values.max() ?? 1000) + 1
            given.insert(channel)
            result.append(channel)
            for project in row where self.stored.channels[project] != channel {
                if let before = self.stored.channels[project], let computer = project.split(separator: "/", maxSplits: 1).first {
                    self.move(chatsOf: String(computer), from: before, to: channel)
                }
                self.change(.channel(project, channel))
            }
        }
        return result
    }

    /// The chats keep their numbers in the other forum as far as they are free there.
    private func move(chatsOf computer: String, from: Int64, to: Int64) {
        for (chat, held) in self.numbers[from] ?? [:] where chat.hasPrefix(computer + "/") {
            self.release(in: from, chat: chat)
            var moved = held
            var last: Int32 = 1
            func place(_ id: Int32, _ spot: Spot) -> Int32 {
                last = max(id, last + 1)
                while self.taken[to]?[last] != nil {
                    last += 1
                }
                self.taken[to, default: [:]][last] = (chat, spot.name)
                return last
            }
            moved.opening = place(held.opening, .opening)
            // In the order they are shown. The line may be a row's as well.
            var line = held.line
            var places: [Int32: Int32] = [:]
            for (name, id) in held.rows.sorted(by: { $0.value < $1.value }) {
                guard let spot = Spot(name: name) else {
                    continue
                }
                let new = place(id, spot)
                moved.rows[name] = new
                places[id] = new
                if held.top == name, line != nil {
                    line?[1] = new
                }
            }
            if held.top == nil, let id = line?.last {
                line?[1] = place(id, .line)
            }
            moved.line = line
            // One that is no row yet has another number the next time a search finds it.
            moved.found = held.found?.compactMapValues { places[$0] }
            self.change(.chat(to, chat, moved))
        }
    }

    /// The user an agent is. A built-in agent is the same one on every
    /// computer: it has the lowest number, the oldest, that one of them gave.
    func user(computer: String, agent: String, isBuiltIn: Bool = false) -> Int64 {
        let key = TelegramIdentity.name(computer, agent)
        let shared = "*" + agent
        if let id = isBuiltIn ? self.stored.users[shared] : self.stored.users[key] {
            return id
        }
        let given = isBuiltIn ? self.stored.users.filter { $0.key.split(separator: "/", maxSplits: 1).last.map(String.init) == agent }.values.min() : nil
        // One that stopped being built in leaves the shared number.
        let id = given ?? (self.stored.users.values.max() ?? 1000) + 1
        self.change(.user(isBuiltIn ? shared : key, id))
        return id
    }

    /// The first free number of `space` at `second` or later, above `after`.
    private func free(in space: Int64, at second: Int32, after: Int32) -> Int32 {
        var id = max(second > TelegramIdentity.epoch ? second - TelegramIdentity.epoch : 1, after + 1)
        while self.taken[space]?[id] != nil {
            id += 1
        }
        return id
    }

    /// The topic a chat is where its messages are counted in `space`,
    /// numbered by the second the chat was begun. Topic 1 is Telegram's
    /// General topic, which no chat is.
    func topic(in space: Int64, of chat: String, begun: Int32) -> Int32 {
        if let held = self.numbers[space]?[chat] {
            return held.opening
        }
        let id = self.free(in: space, at: begun, after: 1)
        self.taken[space, default: [:]][id] = (chat, Spot.openingName)
        self.change(.chat(space, chat, Stamps(opening: id)))
        return id
    }

    /// The number of a message: the one it was given, or one at its second
    /// above `after`, the message before it in its chat. The list's line
    /// moves with the second it stands at; the number it leaves is not given
    /// again while the app runs, since Telegram may hold the line under it
    /// until it is told otherwise.
    ///
    /// The line stands for the chat's last message, so when the chat is
    /// read the row it stood for (`last`) has the line's number: the line
    /// becomes that message instead of being deleted. Telegram drops a
    /// topic that is left without a message, and the rows reach it after
    /// the deletion would.
    ///
    /// `message` is a row's id on the computer. A search may have found it
    /// before the chat was read: the row has the number given to it then.
    func stamp(in space: Int64, of chat: String, _ spot: Spot, at second: Int32, after: Int32, last: Bool = false, message: String? = nil) -> Int32 {
        // The chat's table is not taken out: it would be copied for each number.
        guard let opening = self.numbers[space]?[chat]?.opening else {
            return 0
        }
        let line = self.numbers[space]?[chat]?.line
        let id: Int32
        switch spot {
        case .opening:
            return opening
        case .line:
            if let line, line.count == 2, line[0] == second, line[1] > after {
                return line[1]
            }
            // Messages written within one second have numbers ahead of the clock: a later line is above the one before.
            let before = line.flatMap { $0.count == 2 && $0[0] < second ? $0[1] : nil } ?? 0
            id = self.free(in: space, at: second, after: max(after, opening, before))
            self.change(.line(space, chat, second: second, id: id))
        case let .found(message):
            if let id = self.found(in: space, chat: chat, message: message) {
                return id
            }
            id = self.free(in: space, at: second, after: max(after, opening))
            self.change(.found(space, chat, message: message, id: id))
        case .row, .part, .wait, .failure:
            let found = message.flatMap { self.found(in: space, chat: chat, message: $0) }
            if let id = self.numbers[space]?[chat]?.rows[spot.name] {
                if let message, let found, found != id {
                    self.change(.found(space, chat, message: message, id: id))
                }
                return id
            }
            let isLine = last && line?.count == 2 && line![1] > after && self.numbers[space]?[chat]?.top == nil
            if isLine {
                id = line![1]
            } else if let found, found > after {
                id = found
            } else {
                id = self.free(in: space, at: second, after: max(after, opening))
            }
            self.change(.row(space, chat, spot.name, id: id, top: isLine))
            if let message, let found, found != id {
                self.change(.found(space, chat, message: message, id: id))
            }
        }
        self.taken[space, default: [:]][id] = (chat, spot.name)
        return id
    }

    /// The list's line of `second` is the row `spot`, the chat's last
    /// message: an app started again has one message of the two.
    func settle(in space: Int64, of chat: String, _ spot: Spot, id: Int32, at second: Int32) {
        guard let held = self.numbers[space]?[chat], held.line != [second, id] || held.top != spot.name else {
            return
        }
        self.change(.line(space, chat, second: second, id: id))
        self.change(.row(space, chat, spot.name, id: id, top: true))
    }

    /// The row the list's line is, as far as the chat was read.
    func top(in space: Int64, of chat: String) -> Spot? {
        return self.numbers[space]?[chat]?.top.flatMap { Spot(name: $0) }
    }

    /// Whether a row that was read has the number, the list's line or not.
    func isRow(in space: Int64, of chat: String, id: Int32) -> Bool {
        return self.numbers[space]?[chat]?.rows.values.contains(id) ?? false
    }

    /// The chat a number of `space` lies in, and what it is there.
    func spot(in space: Int64, id: Int32) -> (chat: String, spot: Spot)? {
        return self.taken[space]?[id].flatMap { found in Spot(name: found.spot).map { (found.chat, $0) } }
    }

    /// The number a message a search found has now, and the second it was
    /// written at or before, by a number it was given.
    func found(in space: Int64, chat: String, message: String) -> Int32? {
        return self.numbers[space]?[chat]?.found?[message]
    }

    static func second(of id: Int32) -> Int32 {
        return id + self.epoch
    }

    /// A chat begun on the phone has the computer's id for it from now on.
    func rename(in space: Int64, chat: String, to id: String) {
        guard self.numbers[space]?[chat] != nil else {
            return
        }
        self.change(.renamed(space, chat, to: id))
        for (number, found) in self.taken[space] ?? [:] where found.chat == chat {
            self.taken[space]?[number] = (id, found.spot)
        }
    }

    /// The chats that hold numbers in `space`, each with its numbers.
    func held(in space: Int64) -> [String: [Int32]] {
        var result: [String: [Int32]] = [:]
        for (id, found) in self.taken[space] ?? [:] {
            result[found.chat, default: []].append(id)
        }
        return result
    }

    /// The numbers a chat holds in `space`: what Telegram may have of it,
    /// from this run of the app or an earlier one.
    func held(in space: Int64, chat: String) -> [Int32] {
        guard let held = self.numbers[space]?[chat] else {
            return []
        }
        return [held.opening] + (held.line.map { [$0[1]] } ?? []) + held.rows.values + (held.found.map { Array($0.values) } ?? [])
    }

    /// A chat that is gone holds no numbers.
    func release(in space: Int64, chat: String) {
        guard self.numbers[space]?[chat] != nil else {
            return
        }
        self.change(.released(space, chat))
        for (number, found) in self.taken[space] ?? [:] where found.chat == chat {
            self.taken[space]?[number] = nil
        }
    }
}
