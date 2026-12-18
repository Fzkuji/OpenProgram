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
final class TelegramIdentity {
    /// What a number stands for in its chat: the message its topic opens
    /// with, the list's line of a chat not read yet, a row of a turn, or one
    /// more of the files a row carries (a message has one).
    enum Spot: Equatable {
        case opening
        case line
        case row(turn: Int, row: Int)
        case part(turn: Int, row: Int, part: Int)
        case wait(index: Int)

        fileprivate var name: String? {
            switch self {
            case .opening, .line:
                return nil
            case let .row(turn, row):
                return "\(turn).\(row)"
            case let .part(turn, row, part):
                return "\(turn).\(row).\(part)"
            case let .wait(index):
                return "w.\(index)"
            }
        }

        fileprivate init?(name: String) {
            if name.hasPrefix("w."), let index = Int(name.dropFirst(2)) {
                self = .wait(index: index)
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
    }

    private struct Stored: Codable {
        var counting: Int?
        var channels: [String: Int64] = [:]
        var users: [String: Int64] = [:]
        /// By where the messages are counted, then by chat.
        var numbers: [String: [String: Stamps]]?
    }

    static let selfId: Int64 = 100
    /// Where the messages of the chats with agents are counted; a forum's
    /// are counted under its channel id.
    static let account: Int64 = 0

    /// Seconds are counted from 2020, which leaves ids until 2088.
    private static let epoch: Int32 = 1_577_836_800
    /// The way of numbering the file is written in.
    private static let counting = 2

    private static var file: URL? {
        return FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first?.appendingPathComponent("telegram-identity.json")
    }

    private var stored = Stored(counting: TelegramIdentity.counting)
    /// The numbers given, and what each stands for.
    private var taken: [Int64: [Int32: (chat: String, spot: Spot)]] = [:]
    private var unwritten: Stored?
    private let url: URL?
    private let writing = DispatchQueue(label: "ai.openprogram.telegram.identity", qos: .utility)

    /// Telegram keeps what it read under the numbers it was given. Numbers
    /// of another way of counting stand for nothing now, so what Telegram
    /// kept under them goes with them, and it reads the computer again.
    static func renew(rootPath: String) {
        guard let url = self.file, let data = try? Data(contentsOf: url) else {
            return
        }
        if let stored = try? JSONDecoder().decode(Stored.self, from: data), stored.counting == self.counting {
            return
        }
        try? FileManager.default.removeItem(at: url)
        try? FileManager.default.removeItem(atPath: rootPath)
    }

    init(persistent: Bool = true) {
        self.url = persistent ? TelegramIdentity.file : nil
        if let folder = self.url?.deletingLastPathComponent() {
            try? FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        }
        if let url = self.url, let data = try? Data(contentsOf: url), let stored = try? JSONDecoder().decode(Stored.self, from: data), stored.counting == TelegramIdentity.counting {
            self.stored = stored
        }
        for (name, chats) in self.stored.numbers ?? [:] {
            guard let space = Int64(name) else {
                continue
            }
            var taken: [Int32: (chat: String, spot: Spot)] = [:]
            for (chat, held) in chats {
                taken[held.opening] = (chat, .opening)
                if let line = held.line, line.count == 2 {
                    taken[line[1]] = (chat, .line)
                }
                for (name, id) in held.rows {
                    if let spot = Spot(name: name) {
                        taken[id] = (chat, spot)
                    }
                }
            }
            self.taken[space] = taken
        }
    }

    /// The forum a project is, by the computer it is on.
    func channel(computer: String, project: String) -> Int64 {
        let key = computer + "/" + project
        if let id = self.stored.channels[key] {
            return id
        }
        let id = (self.stored.channels.values.max() ?? 1000) + 1
        self.stored.channels[key] = id
        self.save()
        return id
    }

    /// The user an agent is.
    func user(computer: String, agent: String) -> Int64 {
        let key = computer + "/" + agent
        if let id = self.stored.users[key] {
            return id
        }
        let id = (self.stored.users.values.max() ?? 1000) + 1
        self.stored.users[key] = id
        self.save()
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
        let name = String(space)
        if let held = self.stored.numbers?[name]?[chat] {
            return held.opening
        }
        let id = self.free(in: space, at: begun, after: 1)
        self.taken[space, default: [:]][id] = (chat, .opening)
        var numbers = self.stored.numbers ?? [:]
        numbers[name, default: [:]][chat] = Stamps(opening: id)
        self.stored.numbers = numbers
        self.save()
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
    func stamp(in space: Int64, of chat: String, _ spot: Spot, at second: Int32, after: Int32, last: Bool = false) -> Int32 {
        let name = String(space)
        guard var held = self.stored.numbers?[name]?[chat] else {
            return 0
        }
        let id: Int32
        switch spot {
        case .opening:
            return held.opening
        case .line:
            if let line = held.line, line.count == 2, line[0] == second {
                return line[1]
            }
            id = self.free(in: space, at: second, after: max(after, held.opening))
            held.line = [second, id]
            held.top = nil
        case .row, .part, .wait:
            guard let row = spot.name else {
                return 0
            }
            if let id = held.rows[row] {
                return id
            }
            if last, held.top == nil, let line = held.line, line.count == 2, line[1] > after {
                id = line[1]
                held.top = row
            } else {
                id = self.free(in: space, at: second, after: max(after, held.opening))
            }
            held.rows[row] = id
        }
        self.taken[space, default: [:]][id] = (chat, spot)
        self.stored.numbers?[name]?[chat] = held
        self.save()
        return id
    }

    /// The chat a number of `space` lies in, and what it is there.
    func spot(in space: Int64, id: Int32) -> (chat: String, spot: Spot)? {
        return self.taken[space]?[id]
    }

    /// A chat begun on the phone has the computer's id for it from now on.
    func rename(in space: Int64, chat: String, to id: String) {
        let name = String(space)
        guard let held = self.stored.numbers?[name]?.removeValue(forKey: chat) else {
            return
        }
        self.stored.numbers?[name]?[id] = held
        for (number, found) in self.taken[space] ?? [:] where found.chat == chat {
            self.taken[space]?[number] = (id, found.spot)
        }
        self.save()
    }

    /// The chats that hold numbers in `space`, each with its numbers.
    func held(in space: Int64) -> [String: [Int32]] {
        var result: [String: [Int32]] = [:]
        for (id, found) in self.taken[space] ?? [:] {
            result[found.chat, default: []].append(id)
        }
        return result
    }

    /// A chat that is gone holds no numbers.
    func release(in space: Int64, chat: String) {
        guard self.stored.numbers?[String(space)]?.removeValue(forKey: chat) != nil else {
            return
        }
        for (number, found) in self.taken[space] ?? [:] where found.chat == chat {
            self.taken[space]?[number] = nil
        }
        self.save()
    }

    /// Written a moment later, once for the numbers given meanwhile: a chat
    /// being read is given one for each of its messages.
    private func save() {
        guard let url = self.url else {
            return
        }
        let stored = self.stored
        self.writing.async {
            let waiting = self.unwritten != nil
            self.unwritten = stored
            if waiting {
                return
            }
            self.writing.asyncAfter(deadline: .now() + 0.3) {
                if let stored = self.unwritten, let data = try? JSONEncoder().encode(stored) {
                    try? data.write(to: url, options: .atomic)
                }
                self.unwritten = nil
            }
        }
    }
}
