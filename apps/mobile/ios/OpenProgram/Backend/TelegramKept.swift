import Foundation

/// What the phone keeps of one computer between two runs of the app: its last
/// lists, the last page of the chats opened recently, what was read while it
/// could not be told, the changes it has not confirmed, and the chats begun
/// here that it does not have yet.
///
/// Telegram's own database does not serve for this. At every start it marks
/// each history as having a gap and drops the rows missing from the first
/// answer, so the first answer has to have everything (`ResetState.swift`).
///
/// It lies in a folder of the computer's own, which goes with the computer.
final class TelegramKept {
    /// The three lists as the computer gave them.
    struct Lists {
        var projects: [[String: Any]]
        var sessions: [[String: Any]]
        var agents: [[String: Any]]
        /// What the computer knows these projects and this list of chats by.
        var digest: String?
        var stamp: String?
    }

    /// A chat begun on the phone and not yet the computer's.
    struct Begun: Codable, Equatable {
        let id: String
        var title: String
        let project: String
        let agent: String
        let created: Int32
        let untitled: Bool
        /// Telegram's number of the message it was begun by; 0: by hand.
        let message: Int64
        /// How its turns are to run; nil from an app before it was kept.
        var choices: [TelegramChoice]?
    }

    /// What the person changed of a chat and the computer has not confirmed.
    struct Change: Codable, Equatable {
        enum Kind: String, Codable, CaseIterable {
            case title, pinned, deleted, archived
        }

        /// The `request_id` it is sent under, however often: the computer
        /// makes a change it has made once not again.
        let id: String
        let chat: String
        let kind: Kind
        var title: String?
        var pinned: Bool?
    }

    /// Telegram replays an unanswered message after relaunch. Its number
    /// belongs to one chat. A nil branch means the first frame omitted it.
    struct SendTarget: Codable, Equatable {
        let branch: String?
        let request: String?  // Nil until it goes out.
        var opening: Opening?
        /// The computer has it on its list of waiting messages: how long it was
        /// away since does not matter to the message.
        var isKept: Bool?
        /// The command an earlier version of the app sent it with, into the turn that ran.
        var steer: String?

        /// The first frame of a new chat precedes its listing by the Worker.
        struct Opening: Codable, Equatable {
            let project: String
            let agent: String
            let choices: [TelegramChoice]
        }
    }

    private struct Own: Codable, Equatable {
        var sendTargets: [String: [String: SendTarget]]?
        /// By chat and kind: one that is changed again is only sent as it is last.
        var changes: [String: [String: Change]]?
        /// By chat: the second of the last thing the person has seen in it.
        var reads: [String: Int32] = [:]
        /// By chat: the computer's own time of it (`unread_at`), where it gave one.
        var seen: [String: Double]?
        var begun: [String: Begun] = [:]
        /// By Telegram's number of a message: when it began to wait.
        var waiting: [String: Int32]?
        /// When the computer was connected last.
        var connected: Int32?
    }

    /// How many chats keep their last page, and the largest page kept.
    static let pages = 30
    static let pageLimit = 4 << 20
    /// The lists are written this long after they changed, once for what
    /// changed meanwhile. The next run reads them from the computer again.
    static var delay = 3.0

    private static var root: URL? {
        return FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first?.appendingPathComponent("computers", isDirectory: true)
    }

    private static func fileName(_ id: String) -> String {
        return id.addingPercentEncoding(withAllowedCharacters: CharacterSet(charactersIn: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_")) ?? "_"
    }

    /// A computer's folder; made when something is written there.
    static func folder(of computer: String) -> URL? {
        return self.root?.appendingPathComponent(self.fileName(computer), isDirectory: true)
    }

    static func write(_ data: Data, to url: URL) {
        guard let root = self.root else {
            return
        }
        if !FileManager.default.fileExists(atPath: root.path) {
            var folder = root
            try? FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
            // The computer has all of it, and a backup does not have the pairing.
            var values = URLResourceValues()
            values.isExcludedFromBackup = true
            try? folder.setResourceValues(values)
        }
        try? FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        try? data.write(to: url, options: .atomic)
    }

    /// Nothing stays of a computer the phone is no longer paired with.
    static func drop(except computers: Set<String>) {
        guard let root = self.root, let folders = try? FileManager.default.contentsOfDirectory(at: root, includingPropertiesForKeys: nil) else {
            return
        }
        let held = Set(computers.map(self.fileName))
        for folder in folders where !held.contains(folder.lastPathComponent) {
            try? FileManager.default.removeItem(at: folder)
        }
    }

    private let folder: URL?
    private var own = Own()
    private var unwritten: Lists?
    private let writing = DispatchQueue(label: "ai.openprogram.telegram.kept", qos: .utility)

    /// Nil keeps nothing: the demo.
    init(computer: String?) {
        self.folder = computer.flatMap(TelegramKept.folder)
        if let data = self.data("own.json"), let own = try? JSONDecoder().decode(Own.self, from: data) {
            self.own = own
        }
    }

    private func data(_ name: String) -> Data? {
        return self.folder.flatMap { try? Data(contentsOf: $0.appendingPathComponent(name)) }
    }

    /// Waits until everything given is written.
    func finish() {
        self.writing.sync {
            self.writeLists()
        }
    }

    // MARK: Lists

    func lists() -> Lists? {
        guard let data = self.data("lists.json"), let kept = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
              let projects = kept["projects"] as? [[String: Any]], let sessions = kept["sessions"] as? [[String: Any]], let agents = kept["agents"] as? [[String: Any]] else {
            return nil
        }
        return Lists(projects: projects, sessions: sessions, agents: agents, digest: kept["digest"] as? String, stamp: kept["stamp"] as? String)
    }

    func keep(_ lists: Lists) {
        guard self.folder != nil else {
            return
        }
        self.writing.async {
            let waiting = self.unwritten != nil
            self.unwritten = lists
            if !waiting {
                self.writing.asyncAfter(deadline: .now() + TelegramKept.delay) {
                    self.writeLists()
                }
            }
        }
    }

    private func writeLists() {
        guard let lists = self.unwritten, let folder = self.folder else {
            return
        }
        self.unwritten = nil
        var kept: [String: Any] = ["projects": lists.projects, "sessions": lists.sessions, "agents": lists.agents]
        kept["digest"] = lists.digest
        kept["stamp"] = lists.stamp
        if let data = try? JSONSerialization.data(withJSONObject: kept) {
            TelegramKept.write(data, to: folder.appendingPathComponent("lists.json"))
        }
    }

    // MARK: Pages

    private var pagesFolder: URL? {
        return self.folder?.appendingPathComponent("pages", isDirectory: true)
    }

    /// A chat's newest turns, as the computer gave them last.
    func page(of chat: String) -> [String: Any]? {
        guard let url = self.pagesFolder?.appendingPathComponent(TelegramKept.fileName(chat)), let data = try? Data(contentsOf: url) else {
            return nil
        }
        return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
    }

    func keep(page: [String: Any], of chat: String) {
        guard let folder = self.pagesFolder else {
            return
        }
        self.writing.async {
            let url = folder.appendingPathComponent(TelegramKept.fileName(chat))
            guard let data = try? JSONSerialization.data(withJSONObject: page), data.count <= TelegramKept.pageLimit else {
                // The one before it would show the chat as it is no longer.
                try? FileManager.default.removeItem(at: url)
                return
            }
            TelegramKept.write(data, to: url)
            let held = (try? FileManager.default.contentsOfDirectory(at: folder, includingPropertiesForKeys: [.contentModificationDateKey])) ?? []
            guard held.count > TelegramKept.pages else {
                return
            }
            let dated = held.map { (url: $0, date: (try? $0.resourceValues(forKeys: [.contentModificationDateKey]))?.contentModificationDate ?? .distantPast) }
            for old in dated.sorted(by: { $0.date > $1.date }).dropFirst(TelegramKept.pages) {
                try? FileManager.default.removeItem(at: old.url)
            }
        }
    }

    // MARK: What the computer does not have yet

    /// Written at once: the computer cannot give it again.
    private func change(_ change: (inout Own) -> Void) {
        let before = self.own
        change(&self.own)
        guard self.own != before, let folder = self.folder, let data = try? JSONEncoder().encode(self.own) else {
            return
        }
        TelegramKept.write(data, to: folder.appendingPathComponent("own.json"))
    }

    var reads: [String: Int32] {
        return self.own.reads
    }

    /// The computer's own time of what was read in a chat; nil when it gave none.
    func seen(_ chat: String) -> Double? {
        return self.own.seen?[chat]
    }

    /// Nil: the computer knows by now.
    func read(_ chat: String, upTo second: Int32?, seen time: Double? = nil) {
        self.change {
            $0.reads[chat] = second
            if time != nil || $0.seen != nil {
                $0.seen = ($0.seen ?? [:]).merging([chat: time ?? 0], uniquingKeysWith: { $1 }).filter { $0.value > 0 }
            }
        }
    }

    /// When the message Telegram knows by this number began to wait for the
    /// computer: now, or in an earlier run of the app.
    func waits(_ message: Int64, since now: Int32) -> Int32 {
        if let since = self.own.waiting?[String(message)] {
            return since
        }
        self.change { $0.waiting = ($0.waiting ?? [:]).merging([String(message): now], uniquingKeysWith: { $1 }) }
        return now
    }

    func waited(_ message: Int64) {
        if self.own.waiting?[String(message)] != nil {
            self.change { $0.waiting?[String(message)] = nil }
        }
    }

    func sendTarget(_ message: Int64, in chat: String) -> SendTarget? {
        return message == 0 ? nil : self.own.sendTargets?[chat]?[String(message)]
    }

    func opening(in chat: String, for message: Int64) -> SendTarget.Opening? {
        guard let begun = self.own.begun[chat], message != 0, begun.message == message else { return nil }
        return .init(project: begun.project, agent: begun.agent, choices: begun.choices ?? [])
    }

    func remember(_ target: SendTarget?, for message: Int64, in chat: String) {
        guard message != 0, self.sendTarget(message, in: chat) != target else { return }
        self.change {
            if $0.sendTargets == nil { $0.sendTargets = [:] }
            $0.sendTargets?[chat, default: [:]][String(message)] = target
            if $0.sendTargets?[chat]?.isEmpty == true { $0.sendTargets?[chat] = nil }
        }
    }

    /// A manual retry may have given the same request a second Telegram number.
    func answered(_ request: String, in chat: String) {
        guard let targets = self.own.sendTargets?[chat] else { return }
        let pending = targets.filter { $0.value.request != request }
        self.change { $0.sendTargets?[chat] = pending.isEmpty ? nil : pending }
    }

    var connected: Int32? {
        return self.own.connected
    }

    func connected(at second: Int32) {
        self.change { $0.connected = second }
    }

    var begun: [Begun] {
        return self.own.begun.values.sorted(by: { ($0.created, $0.id) < ($1.created, $1.id) })
    }

    func begin(_ chat: Begun) {
        self.change { $0.begun[chat.id] = chat }
    }

    /// In one order, whenever they are sent.
    var changes: [Change] {
        return (self.own.changes ?? [:]).values.flatMap(\.values).sorted(by: { ($0.chat, $0.kind.rawValue) < ($1.chat, $1.kind.rawValue) })
    }

    func change(_ kind: Change.Kind, of chat: String) -> Change? {
        return self.own.changes?[chat]?[kind.rawValue]
    }

    func keep(_ change: Change) {
        self.change { own in
            // Of a chat that is deleted nothing else has to be changed.
            let others = change.kind == .deleted ? [:] : own.changes?[change.chat] ?? [:]
            own.changes = (own.changes ?? [:]).merging([change.chat: others.merging([change.kind.rawValue: change]) { $1 }]) { $1 }
        }
    }

    /// The computer has made it, or will not.
    func settled(_ change: Change) {
        guard self.change(change.kind, of: change.chat)?.id == change.id else {
            return
        }
        self.change {
            $0.changes?[change.chat]?[change.kind.rawValue] = nil
            if $0.changes?[change.chat]?.isEmpty == true {
                $0.changes?[change.chat] = nil
            }
        }
    }

    /// The chat is gone, or begun and now the computer's under another id.
    func forget(_ chat: String) {
        self.change {
            $0.changes?[chat] = nil
            $0.sendTargets?[chat] = nil
            $0.begun[chat] = nil
            $0.reads[chat] = nil
            $0.seen?[chat] = nil
        }
        if let url = self.pagesFolder?.appendingPathComponent(TelegramKept.fileName(chat)) {
            self.writing.async {
                try? FileManager.default.removeItem(at: url)
            }
        }
    }

    /// The computer has the chat.
    func took(_ chat: String) {
        self.change { $0.begun[chat] = nil }
    }
}
