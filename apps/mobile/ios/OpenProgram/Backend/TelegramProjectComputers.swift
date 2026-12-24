import Foundation

/// The computers a project is on, for its info: where its folder is on each
/// (`TelegramGlance.Home`), and which projects the person says are the same. The answer is kept with
/// the project on its computer, so that other phones and the web follow it.
extension TelegramCatalogue {
    struct Home {
        let computer: String
        let name: String
        /// It can be shown apart from the project's other computers.
        let canSeparate: Bool
        /// The projects of other computers it can be the same as.
        let others: [(channel: Int64, name: String)]
    }

    /// Empty as long as the phone has one computer.
    func computers(of channel: Int64) -> [Home] {
        guard self.worlds.count > 1, let row = self.project(channel: channel) else {
            return []
        }
        return row.parts.map { part in
            let decides = part.project.sameAs != nil
            let others = !decides ? [] : self.projects.filter { self.canJoin(part, of: row, $0) }
            return Home(computer: part.world.computer.id, name: self.name(of: part.world), canSeparate: decides && row.parts.count > 1, others: others.map { ($0.channel, $0.name) })
        }
    }

    /// The computers of every project, without which other projects each can be the same as.
    func homes() -> [Int64: [TelegramGlance.Home]] {
        let isSeveral = self.worlds.count > 1
        return Dictionary(self.projects.map { row in
            (row.channel, !isSeveral ? [] : row.parts.map { part in
                TelegramGlance.Home(computer: part.world.computer.id, name: self.name(of: part.world), state: self.state(of: part.world), folder: part.project.path,
                                    hasChoice: part.project.sameAs != nil && (row.parts.count > 1 || self.projects.contains(where: { self.canJoin(part, of: row, $0) })))
            })
        }, uniquingKeysWith: { first, _ in first })
    }

    /// Within one computer two projects are never one, and a Worker that says
    /// nothing about it cannot keep an answer either.
    private func canJoin(_ part: Part, of row: Project, _ other: Project) -> Bool {
        return other.channel != row.channel && !other.parts.contains(where: { $0.world === part.world || $0.project.sameAs == nil })
    }

    /// Whether a computer is connected, and since when it is not.
    func state(of world: TelegramWorld) -> String {
        if world.isHere {
            return Self.zh ? "已连接" : "Connected"
        }
        if world.connection.isUnproven {
            return Self.zh ? "它的地址不接受这台手机，请重新配对" : "Its address does not accept this phone · pair again"
        }
        let text = Self.zh ? "未连接" : "Not connected"
        guard let second = world.lastSeen else {
            return text
        }
        return text + (Self.zh ? " · 上次在线 " : " · last seen ") + Self.time(second)
    }

    /// Its project on this computer is a row of its own from now on.
    func separate(_ channel: Int64, on computer: String) {
        guard let part = self.project(channel: channel)?.parts.first(where: { $0.world.computer.id == computer }) else {
            return
        }
        self.keep([part], choice: "separate")
    }

    /// Its project on this computer is the same as another row's.
    func join(_ channel: Int64, on computer: String, with other: Int64) {
        guard let part = self.project(channel: channel)?.parts.first(where: { $0.world.computer.id == computer }), let row = self.project(channel: other) else {
            return
        }
        if let text = row.parts.lazy.compactMap(\.project.sameAs).first(where: { !$0.isEmpty }) {
            self.keep([part], choice: text)
        } else {
            // Nothing says what the other one is: both get one new text.
            self.keep([part] + row.parts, choice: "chosen:" + UUID().uuidString.lowercased())
        }
    }

    private func keep(_ parts: [Part], choice: String) {
        if let absent = parts.first(where: { !$0.world.isHere }) {
            self.tell(self.absence(of: absent.world, seen: false) ?? "")
            return
        }
        for part in parts {
            part.world.decide(part.project.id, sameAs: choice) { [weak self] error in
                if let self, let error {
                    self.tell(error.isEmpty ? (Self.zh ? "\(self.name(of: part.world)) 没有回答。" : "\(self.name(of: part.world)) did not answer.") : error)
                }
            }
        }
    }
}
