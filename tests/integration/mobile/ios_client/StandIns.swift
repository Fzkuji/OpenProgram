import Combine
import Foundation
import TelegramApi

/// How many seconds pass for the app in one second (CLOCK_SPEED): a test of a wait of
/// half a minute takes a tenth of it. The app's own files call the two below, which
/// Swift prefers to those of the system because they take exactly what is given.
let clockSpeed = ProcessInfo.processInfo.environment["CLOCK_SPEED"].flatMap(Double.init) ?? 1

extension DispatchQueue {
    func asyncAfter(deadline: DispatchTime, execute work: @escaping () -> Void) {
        let now = DispatchTime.now()
        let left = deadline > now ? Double(deadline.uptimeNanoseconds - now.uptimeNanoseconds) / 1e9 : 0
        self.asyncAfter(deadline: now + left / clockSpeed, qos: .unspecified, flags: [], execute: work)
    }
}

extension URLRequest {
    init(url: URL, timeoutInterval: TimeInterval) {
        self.init(url: url, cachePolicy: .useProtocolCachePolicy, timeoutInterval: timeoutInterval / clockSpeed)
    }
}

/// What was read as JSON so far: which type, of how many bytes, and whether on the main thread.
/// The app's own files use this one, as they do the two above.
final class JSONDecoder: Foundation.JSONDecoder {
    private static let lock = NSLock()
    private static var decoded: [[String: Any]] = []

    static var all: [[String: Any]] {
        return self.lock.withLock { self.decoded }
    }

    override func decode<T: Decodable>(_ type: T.Type, from data: Data) throws -> T {
        JSONDecoder.lock.withLock {
            JSONDecoder.decoded.append(["type": String(reflecting: type), "bytes": data.count, "main": Thread.isMainThread])
        }
        return try super.decode(type, from: data)
    }
}

// What the files under test use of the app's other files, kept to what a send
// needs. What a file is and what is known of it are the app's own.

/// The phone's computers without the Keychain: a credential is CREDENTIAL_ with the computer's id, CREDENTIAL, or "test".
final class ComputerStore: ObservableObject {
    static let shared = ComputerStore()
    @Published private(set) var list = ComputerList() {
        didSet {
            try? JSONEncoder().encode(self.list.computers.filter { $0.key != nil }).write(to: ComputerStore.file, options: .atomic)
        }
    }
    /// The computers with a device key, as a next run finds them.
    private static let file = URL(fileURLWithPath: NSHomeDirectory() + "/computers-with-key.json")
    let woke = PassthroughSubject<Void, Never>()
    private var addresses: [String: String] = [:]
    /// Of the computers that let the phone in by themselves.
    private var tokens: [String: String] = [:]

    /// The computer answers at its address from now on, and the network changed.
    func use(_ computer: Computer) {
        var next = self.list
        if let at = next.computers.firstIndex(where: { $0.id == computer.id }) {
            next.computers[at].addresses = computer.addresses
        } else {
            next.computers.append(computer)
        }
        self.list = next
        self.woke.send()
    }

    /// Exactly these at once, as a list kept by an earlier run.
    func use(all computers: [Computer]) {
        let kept = (try? Data(contentsOf: ComputerStore.file)).flatMap { try? JSONDecoder().decode([Computer].self, from: $0) } ?? []
        self.list = ComputerList(computers: computers.map { computer in
            guard var known = kept.first(where: { $0.id == computer.id }) else {
                return computer
            }
            known.addresses = computer.addresses
            return known
        })
    }

    func forget(_ id: String, isTold: Bool = false) {
        _ = self.list.remove(id)
    }

    func forget(key: String) {
        if let id = self.list.computers.first(where: { $0.key == key })?.id {
            self.forget(id, isTold: true)
        }
    }

    func learn(_ id: String, key: String) {
        _ = self.list.learn(id, key: key)
    }

    func join(_ computer: Computer, token: String, at origin: String) {
        let id = self.list.pair(computer)
        self.tokens[id] = token
        self.addresses[id] = origin
    }

    func own(_ id: String, _ mine: Bool?) {
        self.list.own(id, mine)
    }

    func move(_ key: String, to ways: [String], answering: String?) {
        self.list.move(key, to: ways, answering: answering)
    }

    func learn(_ id: String, _ server: Wire.ServerIdentity) {
        let host = server.host
        _ = self.list.learn(id, host: host?.id, name: host?.name, system: host?.system, version: server.version)
    }

    func link(through id: String, _ machines: [ComputerList.Machine]) {
        _ = self.list.link(through: id, machines)
    }

    func proved(_ id: String) {
        self.list.prove(id)
    }

    func refuse(_ id: String, saying reason: String) -> Bool {
        _ = self.list.refuse(id)
        return false
    }

    @discardableResult
    func rename(_ id: String, to name: String?) -> String? {
        var next = self.list
        _ = next.rename(id, to: name)
        self.list = next
        return self.list.computers.first(where: { $0.id == id })?.displayName
    }

    func credential(for id: String) -> String? {
        let given = ProcessInfo.processInfo.environment
        return self.tokens[id] ?? given["CREDENTIAL_" + id] ?? given["CREDENTIAL"] ?? "test"
    }
    func lastAddress(of id: String) -> String? { return self.addresses[id] }
    func reached(_ id: String, at address: String) { self.addresses[id] = address }
}

/// The Keychain as files of the phone's home, never the Mac's own. With a file `locked` it cannot be read or
/// written, as before the first unlock; with `full` it takes nothing.
enum Keychain {
    private static let home = URL(fileURLWithPath: NSHomeDirectory() + "/keychain")

    private static func has(_ name: String) -> Bool {
        return FileManager.default.fileExists(atPath: self.home.appendingPathComponent(name).path)
    }

    @discardableResult
    static func set(_ value: String, for account: String) -> Bool {
        guard !self.has("locked"), !self.has("full") else { return false }
        try! FileManager.default.createDirectory(at: self.home, withIntermediateDirectories: true)
        try! Data(value.utf8).write(to: self.home.appendingPathComponent(account))
        return true
    }

    static func get(for account: String) -> String? {
        return self.has("locked") ? nil : try? String(contentsOf: self.home.appendingPathComponent(account), encoding: .utf8)
    }

    static func isMissing(for account: String) -> Bool {
        return !self.has("locked") && !self.has(account)
    }
}

/// Telegram's name for the phone's model.
struct MTApiEnvironment {
    let deviceModel: String? = "iPhone 15"

    init(deviceModelName: String?) {}
}

enum TelegramServerLog {
    static func write(_ line: String) {
        FileHandle.standardError.write(Data((line + "\n").utf8))
    }
}

/// Telegram's formatting, counted: what the app asks for is what the main cost of a message is.
enum TelegramRich {
    struct Formatted {
        let text: String
        let entities: [Api.MessageEntity]
        let rich: Api.RichMessage?
    }

    static var formats = 0
    static let isAvailable = true

    static func whenAvailable(on queue: DispatchQueue, _ block: @escaping () -> Void) { block() }

    static func format(_ markdown: String, blocks: [[String: Any]] = [], running: Bool = false, thinkingContext: ThinkingContext? = nil) -> Formatted {
        self.formats += 1
        return Formatted(text: markdown, entities: [], rich: nil)
    }

    static func format(_ parts: [TelegramWaitItem.Content.Part]) -> Formatted {
        return Formatted(text: parts.map(\.words).joined(separator: "\n"), entities: [], rich: nil)
    }

    static func written(_ markdown: String) -> Formatted {
        let (text, quotes) = TelegramQuotes.read(markdown)
        return Formatted(text: text, entities: quotes.map { .messageEntityBlockquote(.init(flags: 0, offset: Int32($0.location), length: Int32($0.length))) }, rich: nil)
    }

    final class Draft {
        func format(_ markdown: String) -> Formatted { return TelegramRich.format(markdown) }
    }

    static func free() {}

    static func thinkingSourcesByGroup(in blocks: [[String: Any]]) -> [Int: String] { return [:] }
}

enum OpenProgramHooksSetup {
    static func opening(_ command: String, of chat: TelegramWorld.Chat) -> () -> Void {
        let (id, title) = (chat.id, chat.title)
        return { say(["event": "opened", "screen": command, "chat": id, "title": title]) }
    }
}

/// The system's alert for a protected form, which is UIKit's: noted, and never filled in.
enum SecureFormAlert {
    static func show(_ form: Wire.SecureForm, isPlainConnection: Bool, fill: @escaping ([String: String]) -> Void) {
        say(["event": "form", "plain": isPlainConnection, "fields": (form.fields ?? []).map { $0.name ?? "" }])
    }
}

/// Telegram's alert for what is said with a refusal: answered by the command "note".
enum DeclineNoteAlert {
    static var decline: ((String) -> Void)?

    static func show(_ decline: @escaping (String) -> Void) {
        self.decline = decline
        say(["event": "asks for a note"])
    }
}

/// The system's alert for the files a folder brings: noted, and answered with `decide`.
enum FolderTrustAlert {
    static var answer: (([String: Any], @escaping ([String: Any]?) -> Void) -> Void)?

    static func show(_ review: [String: Any], decide: @escaping ([String: Any], @escaping ([String: Any]?) -> Void) -> Void) {
        self.answer = decide
        say(["event": "folder files", "state": review["state"] ?? "", "files": (review["pending"] as? [[String: Any]] ?? []).map { [$0["path"] ?? "", $0["sha256"] ?? ""] }])
    }
}

enum TelegramAnswer {
    case value(Any)
    case error(Int32, String)
}

enum TelegramResponse {
    static func data(_ object: TLObjectBacked) -> Any { return object }
}

/// What TelegramServer.swift is to the files under test, without the calls and the sessions
/// Telegram's network code has of its own: what it pushes is noted.
final class TelegramServer {
    typealias Reply = (TelegramAnswer) -> Void
    typealias Handler = (TelegramRequest, @escaping Reply) -> Void

    let queue: DispatchQueue
    let catalogue = TelegramCatalogue()
    var chatListRead = true
    var readRows: [TelegramCatalogue.Row: Int32] = [:]
    private(set) var pushed: [Api.Update] = []

    init(queue: DispatchQueue) {
        self.queue = queue
    }

    private var handlers: [String: Handler] = [:]

    func on(_ name: String, _ handler: @escaping Handler) { self.handlers[name] = handler }
    func on(_ name: String, _ value: @escaping (TelegramRequest) -> TelegramAnswer) {
        self.on(name) { request, reply in reply(value(request)) }
    }

    /// Makes a call as Telegram does.
    func call(_ name: String, _ arguments: [String: Any], _ reply: @escaping Reply) {
        let named = Dictionary(uniqueKeysWithValues: arguments.map { (TelegramRequest.key($0.key), $0.value) })
        self.handlers[name]!(TelegramRequest(name: name, arguments: named), reply)
    }

    func handleThinkingTranslationCallback(request: TelegramRequest, payload: String, reply: @escaping Reply) {}

    func push(channel: Int64, edited: Int32? = nil, users: [Api.User] = [], chats: [Api.Chat] = [], _ make: (Int32) -> Api.Update) {
        let pts = self.catalogue.nextPts(channel: channel)
        let update = make(pts)
        self.catalogue.record(update, channel: channel, pts: pts, edited: edited)
        self.push(.updates(.init(updates: [update], users: users, chats: chats, date: 0, seq: 0)))
    }

    func push(_ updates: Api.Updates) {
        switch updates {
        case let .updates(batch):
            self.pushed += batch.updates
        case let .updateShort(short):
            self.pushed.append(short.update)
        }
    }

    /// What was pushed since this was asked last: the messages, new or in place of another, and the parts of a
    /// reply being written; how far chats and rows are read; and what is pinned.
    func taken() -> (messages: [[String: Any]], read: [[String: Any]], pinned: [[String: Any]]) {
        defer { self.pushed = [] }
        return (self.messages(), self.pushed.compactMap(self.read), self.pushed.compactMap { update in
            guard case let .updatePinnedForumTopic(pin) = update else {
                return nil
            }
            return ["topic": pin.topicId, "pinned": pin.flags & bits(0) != 0]
        })
    }

    /// Up to where what the person wrote is read, by topic: asked before `taken`.
    func ticks() -> [[String: Any]] {
        return self.pushed.compactMap { update in
            guard case let .updateReadChannelDiscussionOutbox(read) = update else {
                return nil
            }
            return ["topic": read.topMsgId, "upTo": read.readMaxId]
        }
    }

    /// `topic` 0: the row of the list, with the number on it.
    private func read(_ update: Api.Update) -> [String: Any]? {
        switch update {
        case let .updateReadChannelInbox(row):
            return ["side": "forum", "topic": 0, "unread": row.stillUnreadCount, "upTo": row.maxId]
        case let .updateReadChannelDiscussionInbox(chat):
            return ["side": "forum", "topic": chat.topMsgId, "unread": 0, "upTo": chat.readMaxId]
        case let .updateReadHistoryInbox(read):
            return ["side": "agent", "topic": read.topMsgId ?? 0, "unread": read.stillUnreadCount, "upTo": read.maxId]
        default:
            return nil
        }
    }

    private func messages() -> [[String: Any]] {
        return self.pushed.compactMap { update in
            switch update {
            case let .updateNewChannelMessage(new):
                return self.told(new.message, "new")
            case let .updateEditChannelMessage(new):
                return self.told(new.message, "edit")
            case let .updateChannelUserTyping(typing):
                if case let .sendMessageTextDraftAction(draft) = typing.action, case let .textWithEntities(text) = draft.text {
                    return ["kind": "draft", "text": text.text, "stays": draft.flags & bits(1) != 0]
                }
                return nil
            default:
                return nil
            }
        }
    }

    /// The messages of forums that were deleted since this was asked last. It is asked before `taken`.
    func gone() -> [Int32] {
        return self.pushed.flatMap { update -> [Int32] in
            guard case let .updateDeleteChannelMessages(deleted) = update else {
                return []
            }
            return deleted.messages
        }
    }

    /// Which came first: the edits and the deletions in forums since this was asked last. It is asked before `taken`.
    func order() -> [String] {
        return self.pushed.compactMap { update in
            switch update {
            case .updateEditChannelMessage:
                return "edit"
            case .updateDeleteChannelMessages:
                return "gone"
            default:
                return nil
            }
        }
    }

    /// The app's is in TelegramComputers.swift, with Telegram's list of sessions.
    static func computerHash(_ id: String) -> Int64 {
        return id.utf8.reduce(7) { $0 &* 31 &+ Int64($1) }
    }

    private func told(_ message: Api.Message, _ kind: String) -> [String: Any]? {
        guard case let .message(data) = message else {
            return nil
        }
        return ["kind": kind, "id": data.id, "text": data.message, "out": data.flags & bits(1) != 0]
    }
}
