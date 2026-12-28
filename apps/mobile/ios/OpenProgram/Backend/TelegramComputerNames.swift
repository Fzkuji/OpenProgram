import Foundation
import TelegramApi

/// The rule of every list: a conversation belongs to one computer, and with
/// several computers each conversation names its own. With one computer nothing
/// is named.
extension TelegramCatalogue {
    /// A row of the chat list: a project's forum or the chat with an agent.
    enum Row: Hashable {
        case forum(Int64)
        case agent(Int64)

        var key: String {
            switch self {
            case let .forum(channel):
                return "p\(channel)"
            case let .agent(user):
                return "a\(user)"
            }
        }
    }

    /// The panel above the input field: which computer runs a new chat.
    struct Line: Equatable {
        struct Choice: Equatable {
            let computer: String
            let name: String
            let detail: String
        }

        let title: String
        let text: String
        var choices: [Choice] = []
        var chosen: String?
    }

    /// What Telegram's screens say about the computers in one row.
    struct Mark: Equatable {
        let row: Row
        /// VoiceOver names all providers. A shared row has no single source for its preview.
        var computers: [String] = []
        var name: String? { computers.isEmpty ? nil : AppLanguage.list(computers) }
        var source: String? { computers.count == 1 ? computers.first : nil }
        /// By topic: the computer.
        var names: [Int32: String] = [:]
        /// By topic: the line under the title of the open chat; that its
        /// computer is not connected, while it is not.
        var subtitles: [Int32: String] = [:]
        var newLine: Line?
        /// The tabs of the computers (`Tab.id`) that have an unread chat of the row.
        var unread: Set<Int32> = []
    }

    static var zh: Bool {
        return AppLanguage.isChinese
    }

    /// A computer's name, with a number where two have the same one.
    func name(of world: TelegramWorld) -> String {
        return self.computerNames[world.computer.id] ?? world.computer.displayName
    }

    /// Reserve every chosen name before numbering duplicates. Use the computer
    /// ID to keep the same labels when devices reconnect in a different order.
    static func displayNames(_ computers: [Computer]) -> [String: String] {
        var names = Dictionary(computers.map { ($0.id, $0.displayName) }, uniquingKeysWith: { first, _ in first })
        var reserved = Set(names.values)
        guard reserved.count < names.count else { return names }
        var next: [String: Int] = [:]
        for id in names.keys.sorted() {
            guard let name = names[id] else { continue }
            var number = next[name] ?? 1
            if number > 1 {
                while !reserved.insert("\(name) (\(number))").inserted {
                    number += 1
                }
                names[id] = "\(name) (\(number))"
            }
            next[name] = number + 1
        }
        return names
    }

    /// The rows' titles: different projects with one name are told apart by
    /// their computers, as on the web (`projectTitles`).
    func titles(of rows: [Project]) -> [String] {
        let names = rows.map { $0.parts[0].project.name }
        guard self.worlds.count > 1 else {
            return names
        }
        let times = Dictionary(names.map { ($0.lowercased(), 1) }, uniquingKeysWith: +)
        return zip(rows, names).map { row, name in
            guard times[name.lowercased()] ?? 0 > 1 else {
                return name
            }
            return name + " · " + AppLanguage.list(row.parts.map { self.name(of: $0.world) })
        }
    }

    /// The computer in the panel above a new chat, after "Runs on": "Omen",
    /// or "Omen · not connected · last seen 11:05".
    private func home(_ world: TelegramWorld, seen: Bool) -> String {
        let name = self.name(of: world)
        if world.isHere {
            return name
        }
        if world.connection.isUnproven {
            return name + (Self.zh ? " · 不接受这台手机，请重新配对" : " · does not accept this phone, pair again")
        }
        return name + (Self.zh ? " · 未连接" : " · not connected") + (seen ? self.lastSeen(world) : "")
    }

    private func lastSeen(_ world: TelegramWorld) -> String {
        return world.lastSeen.map { (Self.zh ? " · 上次在线 " : " · last seen ") + Self.time($0) } ?? ""
    }

    /// "Omen is not connected · last seen 11:05"; nil while it is connected.
    func absence(of world: TelegramWorld, seen: Bool = true) -> String? {
        if world.isHere {
            return nil
        }
        if world.connection.isUnproven {
            return Self.zh ? "\(self.name(of: world)) 的地址不接受这台手机，请重新配对" : "The address of \(self.name(of: world)) does not accept this phone · pair again"
        }
        return (Self.zh ? "\(self.name(of: world)) 未连接" : "\(self.name(of: world)) is not connected") + (seen ? self.lastSeen(world) : "")
    }

    /// What leaves the phone with `ids`: the computers it reaches through
    /// them alone, and the messages that wait for any of them.
    static func lost(with ids: [String], _ linked: [String]) -> String {
        let computers = TelegramGlance.computers
        let names = AppLanguage.list(computers.filter { linked.contains($0.id) }.map(\.name))
        let waiting = computers.filter { ids.contains($0.id) || linked.contains($0.id) }.reduce(0) { $0 + $1.waiting }
        var text = ""
        if !names.isEmpty {
            text += self.zh ? "只能经由它连接的 \(names) 也会从手机上移除。" : " The phone also loses \(names), which it reaches only through it."
        }
        if waiting > 0 {
            text += self.zh ? "还有 \(waiting) 条消息在等待发送，将不会发送。" : waiting == 1 ? " 1 message still waits to be sent and will not be." : " \(waiting) messages still wait to be sent and will not be."
        }
        return text
    }

    /// The time today, the day within a week, and the date before that.
    static func time(_ second: Int32, now: Date = Date()) -> String {
        let date = Date(timeIntervalSince1970: Double(second))
        let formatter = DateFormatter()
        formatter.locale = AppLanguage.locale
        if Calendar.current.isDate(date, inSameDayAs: now) {
            formatter.setLocalizedDateFormatFromTemplate("jmm")
        } else if now.timeIntervalSince(date) < 6 * 86400 {
            formatter.setLocalizedDateFormatFromTemplate("EEEjmm")
        } else {
            formatter.setLocalizedDateFormatFromTemplate("MMMd")
        }
        return formatter.string(from: date)
    }

    /// Something the screens say about computers may have changed. Said once
    /// for what changes together, and while much does, a few times a second.
    func remark() {
        guard !self.remarking else {
            return
        }
        self.remarking = true
        let next = max(0, self.remarkedAt + 0.3 - ProcessInfo.processInfo.systemUptime)
        self.queue.asyncAfter(deadline: .now() + next) { [weak self] in
            guard let self else {
                return
            }
            self.remarking = false
            self.remarkedAt = ProcessInfo.processInfo.systemUptime
            TelegramGlance.say(self.worlds.map { TelegramGlance.Computer(id: $0.computer.id, name: self.name(of: $0), isDemo: $0.isDemo, waiting: $0.waitingMessages) }, self.homes(), self.devices.names)
            self.remarked?(self.marks())
        }
    }

    func marks() -> [Mark] {
        guard self.worlds.count > 1 else {
            return []
        }
        let names = Dictionary(uniqueKeysWithValues: self.worlds.map { ($0.computer.id, self.name(of: $0)) })
        let absent = Dictionary(uniqueKeysWithValues: self.worlds.compactMap { world in self.absence(of: world).map { (world.computer.id, $0) } })
        var marks: [Row: Mark] = [:]
        for project in self.projects {
            marks[.forum(project.channel)] = self.mark(.forum(project.channel), names, absent)
            marks[.forum(project.channel)]?.computers = project.parts.compactMap { names[$0.world.computer.id] }
        }
        for agent in self.agents {
            marks[.agent(agent.user)] = self.mark(.agent(agent.user), names, absent)
            marks[.agent(agent.user)]?.computers = self.worlds.compactMap { world in
                world.agent(user: agent.user) == nil ? nil : names[world.computer.id]
            }
        }
        let mixed = Set(self.projects.filter { $0.parts.count > 1 }.map(\.channel))
        let titles = Dictionary(self.projects.map { ($0.channel, $0.name) }, uniquingKeysWith: { first, _ in first })
        for world in self.worlds {
            guard let name = names[world.computer.id] else {
                continue
            }
            let absence = absent[world.computer.id]
            for chat in world.chats.values {
                let forum = Row.forum(chat.channel)
                if chat.unread {
                    marks[forum]?.unread.insert(Self.tab(of: world))
                }
                marks[forum]?.names[chat.topic] = name
                if mixed.contains(chat.channel) {
                    marks[forum]?.subtitles[chat.topic] = (titles[chat.channel] ?? "") + " · " + name
                }
                if let absence {
                    marks[forum]?.subtitles[chat.topic] = absence
                }
                guard chat.direct != 0, let user = world.agent(chat.agent)?.user else {
                    continue
                }
                marks[.agent(user)]?.names[chat.direct] = name
                if marks[.agent(user)]?.newLine?.choices.isEmpty == false {
                    marks[.agent(user)]?.subtitles[chat.direct] = (titles[chat.channel] ?? "") + " · " + name
                }
                if let absence {
                    marks[.agent(user)]?.subtitles[chat.direct] = absence
                }
            }
        }
        return marks.values.sorted(by: { $0.row.key < $1.row.key })
    }

    /// What a new chat of a row says.
    private func mark(_ row: Row, _ names: [String: String], _ absent: [String: String]) -> Mark {
        var mark = Mark(row: row)
        guard let home = self.home(of: row)?.world else {
            return mark
        }
        let homes = self.homes(of: row)
        let title = Self.zh ? "运行在" : "Runs on"
        guard homes.count > 1 else {
            mark.newLine = home.isHere ? nil : Line(title: title, text: self.home(home, seen: true))
            return mark
        }
        mark.newLine = Line(title: title, text: self.home(home, seen: false), choices: homes.map { part in
            let id = part.world.computer.id
            let detail = absent[id] == nil ? "" : (Self.zh ? "未连接" : "Not connected")
            return Line.Choice(computer: id, name: names[id] ?? "", detail: detail)
        }, chosen: home.computer.id)
        return mark
    }
}

/// The tabs over the list of projects, one for each computer. With one
/// computer there are none.
extension TelegramCatalogue {
    /// A chat folder of Telegram's that holds the projects a computer has. A
    /// project on two computers is in both.
    struct Tab: Equatable {
        let id: Int32
        let title: String
        let channels: [Int64]
        /// Those of them the person pinned, in their order: in every tab the same.
        let pinned: [Int64]

        /// Nothing but the projects themselves is in it. Bit 28: a title
        /// without animations.
        var folder: Api.DialogFilter {
            func peers(_ channels: [Int64]) -> [Api.InputPeer] {
                return channels.map { .inputPeerChannel(.init(channelId: $0, accessHash: 1)) }
            }
            return .dialogFilter(.init(flags: bits(28), id: self.id, title: .textWithEntities(.init(text: self.title, entities: [])), emoticon: nil, color: nil, pinnedPeers: peers(self.pinned), includePeers: peers(self.channels.filter { !self.pinned.contains($0) }), excludePeers: []))
        }
    }

    /// The number of a tab is its computer's, so the one a person has open
    /// stays as others come and go. 0 is Telegram's own tab of everything,
    /// and 1 is not used.
    private static func tab(of world: TelegramWorld) -> Int32 {
        return max(2, Int32(truncatingIfNeeded: TelegramServer.computerHash(world.computer.id) & 0x7fff_ffff))
    }

    /// In the order of the computers.
    var tabs: [Tab] {
        guard self.worlds.count > 1 else {
            return []
        }
        return self.worlds.map { world in
            let channels = self.projects.filter { $0.parts.contains(where: { $0.world === world }) }.map(\.channel)
            return Tab(id: Self.tab(of: world), title: self.name(of: world), channels: channels, pinned: self.arrangement.projects.filter(channels.contains))
        }
    }
}
