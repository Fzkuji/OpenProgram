import CryptoKit
import Foundation
import TelegramApi

/// What the paired computer holds, kept the way the server answers from it:
/// projects (Telegram's forums), their chats (topics), a chat's turns
/// (messages) and the agents (users). It reads the computer's lists when the
/// connection opens, a chat's turns when Telegram first asks for them, and
/// follows the frames the computer sends after.
final class TelegramWorld {
    struct Project {
        let id: String
        var name: String
        var channel: Int64
        var isDefault: Bool
        var sessions: Set<String>
    }

    struct Agent {
        let id: String
        var name: String
        var about: String
        var user: Int64
        var alwaysOn: Bool = false
        var avatarKind: String?
        var avatarShape: String?
        var avatarColor: String?
        var avatarFile: String?
    }

    struct AgentSnapshot: Codable, Equatable {
        let id: String
        let about: String
        let alwaysOn: Bool
        let avatarKind: String?
        let avatarShape: String?
        let avatarColor: String?
        let avatarFile: String?
    }

    private static let agentSnapshotLock = NSLock()
    private static let agentSnapshotsDefaultsKey = "openprogram.agentSnapshots.v1"
    private static var agentSnapshotsLoaded = false
    private static var cachedAgentSnapshots: [Int64: AgentSnapshot] = [:]

    private static func ensureAgentSnapshotsLoadedLocked() {
        guard !self.agentSnapshotsLoaded else {
            return
        }
        self.agentSnapshotsLoaded = true
        guard let data = UserDefaults.standard.data(forKey: self.agentSnapshotsDefaultsKey),
              let decoded = try? JSONDecoder().decode([String: AgentSnapshot].self, from: data) else {
            return
        }
        var map: [Int64: AgentSnapshot] = [:]
        for (key, value) in decoded {
            if let userId = Int64(key) {
                map[userId] = value
            }
        }
        self.cachedAgentSnapshots = map
    }

    static func agentSnapshot(userId: Int64) -> AgentSnapshot? {
        self.agentSnapshotLock.lock()
        defer { self.agentSnapshotLock.unlock() }
        self.ensureAgentSnapshotsLoadedLocked()
        return self.cachedAgentSnapshots[userId]
    }

    private static func updateAgentSnapshotCache(_ agents: [Agent]) {
        var map: [Int64: AgentSnapshot] = [:]
        var encodedMap: [String: AgentSnapshot] = [:]
        for agent in agents {
            let snapshot = AgentSnapshot(
                id: agent.id,
                about: agent.about,
                alwaysOn: agent.alwaysOn,
                avatarKind: agent.avatarKind,
                avatarShape: agent.avatarShape,
                avatarColor: agent.avatarColor,
                avatarFile: agent.avatarFile
            )
            map[agent.user] = snapshot
            encodedMap[String(agent.user)] = snapshot
        }
        self.agentSnapshotLock.lock()
        self.agentSnapshotsLoaded = true
        self.cachedAgentSnapshots = map
        self.agentSnapshotLock.unlock()
        if let data = try? JSONEncoder().encode(encodedMap) {
            UserDefaults.standard.set(data, forKey: self.agentSnapshotsDefaultsKey)
        }
    }

    struct Row {
        let id: String
        var role: String
        var kind: String
        var content: String
        var date: Int32
        var blocks: [[String: Any]]
        var running: Bool
        /// The files it carries; `content` is its words without them.
        var files: [TelegramFile] = []
    }

    final class Chat {
        var id: String
        var machineID: String?
        /// Begun on the phone and not sent to yet: the computer does not have it.
        var local = false
        /// Waiting for `set_session_project` + `projects_list` to confirm its project binding.
        var projectBindPending = false
        /// The computer took the chat after the list of chats held was read;
        /// this is the request of the first list that has to have it.
        var listing: String?
        var title: String
        var preview: String
        var updated: Int32
        var created: Int32
        var pinned: Bool
        var unread: Bool
        var agent: String
        var project: String
        var channel: Int64 = 0
        var topic: Int32 = 0
        /// Its topic in the chat with its agent; 0 when it has none.
        var direct: Int32 = 0
        /// Where the person last read it or wrote in it. A chat is shown in
        /// its project and with its agent, and a message new in it is told
        /// of once: here.
        var facing: Side = .forum
        /// Where Telegram has asked for its turns: elsewhere it is still the
        /// one line of a chat not read yet.
        var shown: Set<Side> = []
        /// The title is the first words of its first message, until the computer names it.
        var untitled = false
        /// Turns by their place in the chat, as far as they have been read.
        var transcriptRevision: UInt64 = 0
        var turns: [Int: [Row]] = [:] {
            didSet { transcriptRevision &+= 1 }
        }
        var turnIds: [Int: String] = [:]
        /// What was asked for of tool results, by `TelegramToolResult.key`:
        /// the turns read again keep it.
        var results: [String: TelegramToolResult] = [:]
        /// How many turns the chat has; nil until its newest turns are read.
        var total: Int?
        var reading: [(Bool) -> Void] = []
        /// What Telegram holds of this chat: each message's text by its id.
        var told: [Int32: String] = [:]
        /// The same of the chat with its agent, and the agent it is.
        var toldDirect: [Int32: String] = [:]
        var toldAgent: Int64 = 0
        /// The turn being answered now, as the computer streams it.
        var live: Int?
        /// Whether the computer currently holds an active run slot for this chat.
        var runActive = false
        /// Invalidates stale delayed `run_active` fallback timers when a new turn or settle happens.
        var runActiveFallbackGeneration: UInt64 = 0
        /// Outgoing sends waiting for the active turn (or disconnect) to clear.
        var queuedSends: [QueuedSend] = []
        /// Its queue waits to hear whether a restarted Worker goes on with
        /// the turn the restart interrupted, which a message would replace.
        /// The number tells this wait from those before it; nil: no wait.
        var restartHold: Int?
        /// The branch of the chat its turns were read on: a message is sent
        /// to that one, and the computer refuses it if another is selected.
        var branch: String?
        /// A title given on the phone and not yet the computer's: the list
        /// read meanwhile still has the one before it.
        var naming: String?
        var refreshing = false
        var refreshAgain = false
        /// The reply being streamed: Telegram's id for its draft, and its text so far.
        var draft: Int64?
        var draftText = ""
        var draftPending = false
        var liveBlocksPending = false
        /// The run answering in this chat, as the computer names it.
        var execution: (id: String, version: Int)?
        /// Open or recently resolved approvals and questions.
        var waits: [TelegramWaitItem] = []
        var waitOrder: [String: Int] = [:]
        /// Turn settings for this chat (`session_loaded` + live updates).
        var settings = ChatSettings()
        /// Visible fallback error shown when a turn fails after `chat_ack`
        /// and the server transcript didn't save an assistant error row.
        var lastError: (turn: Int, text: String, date: Int32)?

        struct ChatSettings {
            var provider: String = ""
            var model: String = ""
            var harness: String = ""
            var thinkingEffort: String = "default"
            var permissionMode: String = "bypass"
            var permissionVersion: Int = 0
            var webSearch: Bool = false
            var fastMode: Bool = false
            var sandboxEnabled: Bool = false
            var sandboxAvailable: Bool = true
            var unattended: Bool = false
        }

        init(id: String, title: String, preview: String, updated: Int32, created: Int32, pinned: Bool, unread: Bool, agent: String, project: String) {
            self.id = id
            self.title = title
            self.preview = preview
            self.updated = updated
            self.created = created
            self.pinned = pinned
            self.unread = unread
            self.agent = agent
            self.project = project
        }
    }

    let identity: TelegramIdentity

    init(persistentIdentity: Bool = true) {
        self.identity = TelegramIdentity(persistent: persistentIdentity)
    }

    /// The combined list lets go of a world it stops, and the end of the
    /// connection does not reach one that is gone.
    deinit {
        self.sends.values.forEach { $0.done(false) }
        self.chats.values.flatMap(\.queuedSends).forEach { $0.completion(nil) }
    }
    let files = TelegramFiles()
    let thinkingTranslations = TelegramThinkingTranslationStore()
    /// Updates for Telegram, as the computer's frames make them.
    var changed: ((Api.Updates) -> Void)?
    /// The computer answers (true) or cannot be reached (false).
    var reachable: ((Bool) -> Void)?
    /// A chat's messages may differ from what Telegram holds.
    var touched: ((Chat) -> Void)?
    /// A chat is gone from the computer.
    var removed: ((Chat) -> Void)?
    /// An agent is working in a chat (true) or has stopped.
    var working: ((Chat, Bool) -> Void)?
    /// A chat's title, or whether it is pinned, changed on the computer.
    var retitled: ((Chat) -> Void)?
    var repinned: ((Chat) -> Void)?
    /// A project is new on the computer or has another name (joined), or is
    /// gone from it (left).
    var joined: ((Project) -> Void)?
    var left: ((Project) -> Void)?
    /// More of the reply being streamed in a chat is here.
    var streamed: ((Chat, Int64) -> Void)?
    /// The streamed reply with this id is over.
    var streamEnded: ((Chat, Int64) -> Void)?

    private(set) var connection: ComputerConnection!
    var computer: Computer?
    var isConnected: Bool { connected }
    var catalogueChanged: (() -> Void)?
    var catalogueMachines: [String: (name: String, origins: Set<String>)] = [:]
    private var isCatalogue = false
    private var onlyLocalSessions = false
    var projects: [Project] = []
    var chats: [String: Chat] = [:]
    var agents: [Agent] = [] {
        didSet {
            if !self.isCatalogue { Self.updateAgentSnapshotCache(self.agents) }
        }
    }
    private var rawProjects: [[String: Any]]?
    private var rawSessions: [[String: Any]]?
    /// Whether the computer's agents are read: they author the messages and
    /// are the contacts, so nothing is answered before them.
    var agentsRead = false
    private var ready = false
    private var waiting: [() -> Void] = []
    private var pendingLoads: [String: String] = [:]
    private var pendingRequests: [String: (String, Any) -> Void] = [:]
    private var pendingTypeCallbacks: [String: [(Any?) -> Void]] = [:]
    /// When each read was asked for, for the server's log.
    private var asked: [String: Date] = [:]
    private var pages: [String: (Bool) -> Void] = [:]
    private var refreshes = Set<String>()
    struct QueuedSend {
        let side: Side
        let text: String
        let files: [TelegramUpload]
        let random: Int64
        let completion: ((ids: [Int32], date: Int32)?) -> Void
    }

    /// A message on its way to the computer: its chat, the turn it began
    /// and what its sender is told once the computer takes or refuses it.
    private struct Send {
        let chat: Chat
        let turn: Int
        let previousLive: Int?
        let hadTotal: Bool
        let side: Side
        let text: String
        let messages: [Int32]
        let files: [TelegramUpload]
        let random: Int64
        /// The chat frame, without the files' bytes: `transmit` adds them.
        let frame: Wire.ChatCommand
        let completion: ((ids: [Int32], date: Int32)?) -> Void
        /// An earlier time it went out may have been taken: refusing this one
        /// does not say that nothing runs.
        var repeated: Bool
        let done: (Bool) -> Void
        /// How often it went out without an answer that tells what became of it.
        var attempts = 0
        /// The `request_id` it went out with last, on this connection. Each time
        /// has one of its own, so an error of an earlier one is not taken for it.
        var transmission: String?
        /// A connection ended before the computer answered it.
        var interrupted = false
        /// What a command the computer carried out itself answered.
        var commandAnswer: String?
    }

    /// Which message an answer is about: the chat it went to and the
    /// `client_request_id` it keeps when it is sent again. Telegram numbers
    /// messages within a chat, so two chats may have the same.
    private struct SendID: Hashable {
        let chat: String
        let request: String
    }

    /// Until the computer answers.
    private var sends: [SendID: Send] = [:]
    /// How often one message goes out before it is marked as not sent. A file
    /// the connection never lasts for would otherwise be sent without end.
    private static let attemptLimit = 3
    /// When a decision about an interrupted turn is asked for, and when the
    /// queue goes on without one.
    static var restartHold = (ask: 15.0, limit: 60.0)
    private var restartHolds = 0

    /// What a message says, to know it when it is sent again.
    private struct SentContent: Hashable {
        let chat: String
        let text: String
        let files: [Data]
    }

    /// Request ids of the messages marked as not sent. The computer may have
    /// taken one all the same: under its id it does not run twice. On another
    /// branch the same words are another message.
    private var failedRequests: [SentContent: (request: String, branch: String?, mayRun: Bool)] = [:]
    /// The reasons that leave open whether the computer has the message.
    private static let openEnds: Set<String> = ["unconfirmed", "connection_lost", "computer_changed"]
    /// Those the computer has ended: a message sent again needs another.
    private var spentRequests = Set<SendID>()
    /// What the connected Worker can do; nil until it has said so. A message
    /// waits for it, because it decides which request id the message gets.
    private var capabilities: Set<String>?

    /// An answer or decline the computer has not reported a result for.
    private struct WaitCommand {
        let wait: TelegramWaitItem
        let chat: Chat
        let summary: String
        /// As sent: repeated after a reconnect.
        let frame: [String: Any]
    }

    /// By command id.
    private var waitCommands: [String: WaitCommand] = [:]
    private var connected = false
    var built = false
    /// The lists being read are another computer's: its projects are news.
    var arriving = false
    private var formatterAsked = false
    private var relisting = false
    var queue: DispatchQueue!
    /// Where an update sequence begins that nothing is kept of: past any
    /// earlier run's. The account's begins there on every run, so Telegram
    /// reads the chat list again as the app opens.
    let firstPts: Int32 = Int32(Date().timeIntervalSince1970 - 1_750_000_000)
    /// Where each sequence stands. A forum's is kept in a file and goes on
    /// from where the last run left it: Telegram, reading the chat list
    /// again, keeps the topics of a forum that stands where it left it, and
    /// drops those of one that moved without it.
    private var channelPts: [Int64: Int32] = TelegramWorld.keptPts()

    private static var ptsFile: URL? {
        return FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first?.appendingPathComponent("telegram-points.json")
    }

    private static func keptPts() -> [Int64: Int32] {
        guard let url = self.ptsFile, let data = try? Data(contentsOf: url), let kept = try? JSONDecoder().decode([String: Int32].self, from: data) else {
            return [:]
        }
        var result: [Int64: Int32] = [:]
        for (name, pts) in kept {
            if let channel = Int64(name), channel != TelegramWorld.account {
                result[channel] = pts
            }
        }
        return result
    }

    /// Written before the point is used: a point Telegram has and this file
    /// has not would be given a second time, and Telegram skips what comes
    /// at a point it has passed.
    private func keepPts() {
        guard !self.isCatalogue, let url = TelegramWorld.ptsFile else {
            return
        }
        var kept: [String: Int32] = [:]
        for (channel, pts) in self.channelPts where channel != TelegramWorld.account {
            kept[String(channel)] = pts
        }
        if let data = try? JSONEncoder().encode(kept) {
            try? FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
            try? data.write(to: url, options: .atomic)
        }
    }
    private var log: [Int64: [(pts: Int32, update: Api.Update)]] = [:]

    func start(queue: DispatchQueue, target: ComputerConnection.Target? = nil, localOnly: Bool = false) {
        self.isCatalogue = target != nil
        self.onlyLocalSessions = localOnly
        self.queue = queue
        let connection = ComputerConnection(queue: queue)
        self.connection = connection
        connection.connected = { [weak self] open in
            self?.connectionChanged(open)
        }
        connection.announced = { [weak self] capabilities in
            self?.capabilitiesRead(capabilities)
        }
        connection.received = { [weak self] type, data, envelope in
            self?.received(type, data, envelope: envelope)
        }
        if let target { connection.start(target: target) } else { connection.start() }
    }

    /// Runs once the computer's lists are here; at once when no computer is paired.
    func whenReady(_ block: @escaping () -> Void) {
        if self.ready {
            block()
        } else {
            self.waiting.append(block)
        }
    }

    /// The account's own update sequence: what changes in the chats with agents.
    /// It is kept as the forums' are, under no forum's number.
    static let account: Int64 = 0

    var currentPts: Int32 {
        return self.pts(channel: TelegramWorld.account)
    }

    /// Where a forum's update sequence stands.
    func pts(channel: Int64) -> Int32 {
        if let pts = self.channelPts[channel] {
            return pts
        }
        self.channelPts[channel] = self.firstPts
        if channel != TelegramWorld.account {
            self.keepPts()
        }
        return self.firstPts
    }

    /// The next point of a forum's update sequence.
    func nextPts(channel: Int64) -> Int32 {
        let next = self.pts(channel: channel) + 1
        self.channelPts[channel] = next
        if channel != TelegramWorld.account {
            self.keepPts()
        }
        return next
    }

    /// Keeps an update a forum was sent, for a Telegram that asks what it missed.
    func record(_ update: Api.Update, channel: Int64, pts: Int32) {
        var entries = self.log[channel] ?? []
        entries.append((pts, update))
        if entries.count > 400 {
            entries.removeFirst(entries.count - 400)
        }
        self.log[channel] = entries
    }

    /// A forum's updates after `pts`; nil when they reach back before what is kept.
    func updates(channel: Int64, after pts: Int32) -> [Api.Update]? {
        if pts >= self.pts(channel: channel) {
            return []
        }
        let entries = self.log[channel] ?? []
        guard let first = entries.first, first.pts <= pts + 1 else {
            return nil
        }
        return entries.filter({ $0.pts > pts }).map(\.update)
    }

    var isDemo: Bool {
        return self.computer?.id == Computer.demoID
    }

    func project(channel: Int64) -> Project? {
        return self.projects.first(where: { $0.channel == channel })
    }

    private var goneTaken = false

    /// The messages of the chats that went while the app was closed, by
    /// where they are counted; given once, when the computer's lists are
    /// read. Telegram still holds what it was given of these chats, and a
    /// forum's sequence did not move for them.
    func takeGone() -> [(space: Int64, ids: [Int32])] {
        guard self.built, !self.goneTaken, let computer = self.computer else {
            return []
        }
        self.goneTaken = true
        var result: [(space: Int64, ids: [Int32])] = []
        for project in self.projects {
            for (chat, ids) in self.identity.held(in: project.channel) where self.chats[chat]?.channel != project.channel {
                result.append((project.channel, ids.sorted()))
                self.identity.release(in: project.channel, chat: chat)
            }
        }
        let prefix = computer.id + "/"
        for (name, ids) in self.identity.held(in: TelegramIdentity.account) where name.hasPrefix(prefix) && self.chats[String(name.dropFirst(prefix.count))] == nil {
            result.append((TelegramIdentity.account, ids.sorted()))
            self.identity.release(in: TelegramIdentity.account, chat: name)
        }
        return result
    }

    func chat(channel: Int64, topic: Int32) -> Chat? {
        return self.chat(channel: channel, message: topic).flatMap { $0.topic == topic ? $0 : nil }
    }

    /// The chat a message of a forum lies in.
    func chat(channel: Int64, message id: Int32) -> Chat? {
        guard let found = self.identity.spot(in: channel, id: id) else {
            return nil
        }
        return self.chats[found.chat].flatMap { $0.channel == channel ? $0 : nil }
    }

    /// A project's chats, newest first with the pinned ones on top.
    func chats(of project: Project) -> [Chat] {
        return self.chats.values.filter({ $0.channel == project.channel }).sorted(by: { a, b in
            if a.pinned != b.pinned {
                return a.pinned
            }
            if a.updated != b.updated {
                return a.updated > b.updated
            }
            return a.id < b.id
        })
    }

    func agent(_ id: String) -> Agent? {
        return self.agents.first(where: { $0.id == id }) ?? self.agents.first
    }

    func agent(user: Int64) -> Agent? {
        return self.agents.first(where: { $0.user == user })
    }

    func chat(direct topic: Int32) -> Chat? {
        return self.chat(directMessage: topic).flatMap { $0.direct == topic ? $0 : nil }
    }

    /// The chat a message of the chats with agents lies in.
    func chat(directMessage id: Int32) -> Chat? {
        guard let computer = self.computer, let found = self.identity.spot(in: TelegramIdentity.account, id: id), found.chat.hasPrefix(computer.id + "/") else {
            return nil
        }
        return self.chats[String(found.chat.dropFirst(computer.id.count + 1))]
    }

    /// The chats with an agent, newest first with the pinned ones on top.
    func chats(with agent: Agent) -> [Chat] {
        return self.chats.values.filter({ $0.direct != 0 && self.agent($0.agent)?.user == agent.user }).sorted(by: { a, b in
            if a.pinned != b.pinned {
                return a.pinned
            }
            if a.updated != b.updated {
                return a.updated > b.updated
            }
            return a.id < b.id
        })
    }

    /// The project a chat begun with an agent alone is in.
    var defaultProject: Project? {
        return self.projects.first(where: \.isDefault) ?? self.projects.first
    }

    // MARK: The computer's frames

    private func connectionChanged(_ open: Bool) {
        self.connected = open
        self.capabilities = nil
        defer { self.catalogueChanged?() }
        // With no computer paired there is nothing to wait for.
        self.reachable?(open || self.connection.target == nil)
        if !open {
            // The computer may have taken what was on its way: it stays so
            // until the next connection (`capabilitiesRead`), unless that is
            // to another computer.
            let sameComputer = self.connection.target != nil && self.connection.target?.computer.id == self.computer?.id
            for request in Array(self.sends.keys) {
                self.sends[request]?.interrupted = true
                self.sends[request]?.transmission = nil
                if self.sends[request]?.commandAnswer != nil {
                    self.ranCommand(request)
                } else if !sameComputer {
                    self.refuse(request, code: "computer_changed")
                } else if let send = self.sends[request], send.attempts >= Self.attemptLimit {
                    self.refuse(request, code: "connection_lost")
                }
            }
            self.failAllLoads()
            for chat in self.chats.values {
                chat.execution = nil
                if self.hasInFlightSend(for: chat) {
                    continue
                }
                chat.runActive = false
                chat.runActiveFallbackGeneration &+= 1
                chat.live = nil
            }
        }
        if open {
            self.files.askAgain()
        }
        guard open, let target = self.connection.target else {
            if self.connection.target == nil {
                // No computer is paired: there is nothing to list.
                for chat in self.chats.values {
                    self.failQueuedSends(for: chat, code: "computer_changed")
                }
                self.computer = nil
                self.projects = []
                self.chats = [:]
                self.agents = []
                self.thinkingTranslations.resetModes()
                self.becomeReady()
            } else if self.connection.target?.computer.id == Computer.demoID {
                self.loadDemoData(for: self.connection.target!.computer)
            }
            return
        }
        if self.computer?.id != target.computer.id {
            // Another computer: none of the chats held are its chats.
            for chat in self.chats.values {
                self.failQueuedSends(for: chat, code: "computer_changed")
                self.removed?(chat)
            }
            for project in self.projects {
                self.left?(project)
            }
            self.arriving = self.built
            self.chats = [:]
            self.projects = []
            self.built = false
            self.failedRequests = [:]
            self.spentRequests = []
            self.thinkingTranslations.resetModes()
            self.computer = target.computer
            self.rawProjects = nil
            self.rawSessions = nil
            self.agentsRead = false
        }
        self.resendWaitCommands()
        self.connection.send(["action": "list_projects", "session_id": "", "local_only": self.onlyLocalSessions])
        self.listSessions(having: self.chats.values.filter { $0.listing != nil })
        if self.isCatalogue && !self.onlyLocalSessions {
            self.connection.send(["action": "list_machines"])
        }
        if self.isCatalogue {
            self.agentsRead = true
            self.rebuild()
            return
        }
        self.connection.http("/api/agents") { [weak self] value in
            guard let self, let computer = self.computer, computer.id == target.computer.id else {
                return
            }
            if let list = (value as? [String: Any])?["agents"] as? [[String: Any]] {
                self.agents = list.compactMap { item in
                    guard let id = item["id"] as? String else {
                        return nil
                    }
                    let alwaysOn = ((item["always_on"] as? [String: Any])?["enabled"] as? Bool)
                        ?? (item["always_on"] as? Bool)
                        ?? false
                    let avatar = item["avatar"] as? [String: Any]
                    return Agent(
                        id: id,
                        name: (item["name"] as? String) ?? id,
                        about: (item["description"] as? String) ?? "",
                        user: self.identity.user(computer: computer.id, agent: id),
                        alwaysOn: alwaysOn,
                        avatarKind: avatar?["kind"] as? String,
                        avatarShape: avatar?["shape"] as? String,
                        avatarColor: avatar?["color"] as? String,
                        avatarFile: avatar?["file"] as? String
                    )
                }
            }
            self.agentsRead = true
            self.rebuild()
            if !self.agents.isEmpty {
                let nowSec = Int32(Date().timeIntervalSince1970)
                let statusUpdates: [Api.Update] = self.agents.map { agent in
                    return .updateUserStatus(.init(userId: agent.user, status: .userStatusEmpty))
                }
                self.changed?(.updates(.init(updates: statusUpdates, users: self.users, chats: [], date: nowSec, seq: 0)))
            }
        }
    }

    /// The Worker of this connection has said what it can do. A message the
    /// last connection left unanswered is sent again under its id where that
    /// starts nothing twice; elsewhere it is not sent, for the person to decide.
    private func capabilitiesRead(_ capabilities: Set<String>) {
        self.capabilities = capabilities
        for (request, send) in self.sends {
            if self.repeatsSends(send.chat) {
                TelegramServerLog.write("send again \(send.chat.id) req \(request.request.prefix(8))")
                self.transmit(request)
            } else {
                self.refuse(request, code: "connection_lost")
            }
        }
        // The Worker may have restarted with a turn running in one of these.
        for chat in self.chats.values where !chat.queuedSends.isEmpty {
            if chat.local {
                // The computer does not have the chat yet: nothing to ask about.
                chat.restartHold = nil
                continue
            }
            self.holdForRestart(chat)
            self.askRunState(chat)
        }
        self.drainAllQueuedSends()
    }

    // MARK: The queue after a restart of the Worker

    private func askRunState(_ chat: Chat) {
        self.connection.send(["action": "get_run_state", "session_id": chat.id])
    }

    /// The Worker sends the run state again once it has decided. A lost one
    /// is asked for, and with no answer the queue goes on.
    private func holdForRestart(_ chat: Chat) {
        self.restartHolds += 1
        let hold = self.restartHolds
        chat.restartHold = hold
        self.queue.asyncAfter(deadline: .now() + Self.restartHold.ask) { [weak self, weak chat] in
            guard let self, let chat, chat.restartHold == hold, self.connected else {
                return
            }
            self.askRunState(chat)
        }
        self.queue.asyncAfter(deadline: .now() + Self.restartHold.limit) { [weak self, weak chat] in
            guard let self, let chat, chat.restartHold == hold else {
                return
            }
            chat.restartHold = nil
            self.drainQueuedSend(for: chat)
        }
    }

    private func runState(_ data: [String: Any]) {
        guard let session = data["session_id"] as? String, let chat = self.chats[session] else {
            return
        }
        if data["restart_undecided"] as? Bool == true {
            self.holdForRestart(chat)
            return
        }
        chat.restartHold = nil
        if data["run_active"] as? Bool == true {
            self.runs(chat, data["run_task"] as? [String: Any])
        } else if self.hasInFlightSend(for: chat) {
            return
        } else if chat.runActive || chat.live != nil {
            // Its end was missed, or a load named a turn the restart had ended.
            self.settle(chat, slotCleared: true)
        } else {
            self.drainQueuedSend(for: chat)
        }
    }

    private func runs(_ chat: Chat, _ task: [String: Any]?) {
        chat.runActive = true
        if let id = task?["execution_id"] as? String, let version = task?["status_version"] as? Int {
            chat.execution = (id, version)
        }
    }

    /// Whether a send repeated with its id is known not to start a second
    /// turn. The Worker speaks for its own chats, not for those it passes on
    /// to another machine, whose projects are named `@<machine>/<id>`.
    private func repeatsSends(_ chat: Chat) -> Bool {
        return self.capabilities?.contains("repeat_send") == true && chat.machineID == nil && !chat.project.hasPrefix("@")
    }

    private func received(_ type: String, _ data: Any, envelope: [String: Any]) {
        if let data = data as? [String: Any], type != "chat_response" || (data["type"] as? String) != "stream_event" {
            TelegramServerLog.write("got \(type) \((data["type"] as? String) ?? "") \((data["session_id"] as? String) ?? "")")
        }
        if let dict = data as? [String: Any], let requestId = dict["request_id"] as? String,
           let callback = self.pendingRequests.removeValue(forKey: requestId) {
            callback(type, data)
        }
        if let callbacks = self.pendingTypeCallbacks.removeValue(forKey: type) {
            for cb in callbacks {
                cb(data)
            }
        }
        switch type {
        case "machines":
            if self.isCatalogue, let items = (data as? [String: Any])?["items"] as? [[String: Any]] {
                var machines: [String: (name: String, origins: Set<String>)] = [:]
                for item in items {
                    guard let id = item["id"] as? String, let name = item["name"] as? String else { continue }
                    let connection = item["connection"] as? [String: Any]
                    var origins = Set(connection?["routes"] as? [String] ?? [])
                    if let url = connection?["url"] as? String { origins.insert(url) }
                    machines[id] = (name, origins)
                }
                self.catalogueMachines = machines
                self.catalogueChanged?()
            }
        case "projects_list":
            if let list = (data as? [String: Any])?["projects"] as? [[String: Any]] {
                self.rawProjects = list
                self.rebuild()
            }
        case "sessions_list":
            if let list = data as? [[String: Any]] {
                let rows = self.onlyLocalSessions ? list.filter { ($0["machine_id"] as? String)?.isEmpty != false } : list
                let partial = envelope["has_more"] as? Bool == true || envelope["append"] as? Bool == true
                if partial {
                    // Live page-one broadcasts only describe their own rows.
                    // Keep everything else from the last complete response.
                    self.mergeSessionRows(rows)
                    if envelope["broadcast"] as? Bool != true { self.relist() }
                } else if !self.onlyLocalSessions || envelope["local_only"] as? Bool == true {
                    self.rawSessions = rows
                } else {
                    // A federated broadcast can omit rows shadowed by a linked
                    // machine. It is not proof a local-only session disappeared.
                    self.mergeSessionRows(rows)
                }
                if let request = envelope["request_id"] as? String {
                    for chat in self.chats.values where chat.listing == request {
                        chat.listing = nil
                    }
                }
                self.rebuild()
            }
        case "projects_changed":
            self.connection.send(["action": "list_projects", "session_id": "", "local_only": self.onlyLocalSessions])
        case "external_transcript_changed":
            let notice = data as? [String: Any] ?? [:]
            var ids = Set(notice["session_ids"] as? [String] ?? [])
            if let id = notice["session_id"] as? String { ids.insert(id) }
            for id in ids {
                if let chat = self.chats[id] {
                    if chat.total != nil { self.refresh(chat) }
                    else if !chat.reading.isEmpty { chat.refreshAgain = true }
                }
            }
            // The matching session_updated frame inserts newly imported chats.
        case "session_updated":
            let row = data as? [String: Any] ?? [:]
            if !self.onlyLocalSessions || (row["machine_id"] as? String)?.isEmpty != false {
                self.patch(row)
            }
        case "session_deleted":
            self.relist()
        case "session_rename_result":
            if let session = (data as? [String: Any])?["session_id"] as? String, let chat = self.chats[session] {
                chat.naming = nil
                self.relist()
            }
        case "chat_response":
            if let data = data as? [String: Any] {
                self.response(data)
            }
        case "running_task", "chat_ack":
            if type == "chat_ack", let data = data as? [String: Any], let session = data["session_id"] as? String, let request = self.sendNamed(by: data) {
                TelegramServerLog.write("chat_ack \(session) req \(request.request.prefix(8))")
                self.take(request, session: session, stored: (data["text"] as? String) ?? "")
            }
            if let data = data as? [String: Any], let session = data["session_id"] as? String, let chat = self.chats[session] {
                chat.runActive = true
                chat.runActiveFallbackGeneration &+= 1
                if let id = data["execution_id"] as? String, let version = data["status_version"] as? Int {
                    chat.execution = (id, version)
                }
                if type == "running_task" {
                    self.working?(chat, true)
                }
            }
        case "running_task_clear":
            if let session = (data as? [String: Any])?["session_id"] as? String, let chat = self.chats[session] {
                self.working?(chat, false)
                self.settle(chat, slotCleared: true)
            }
        case "run_state":
            if let data = data as? [String: Any] {
                self.runState(data)
            }
        case "transcript_gap":
            if let sid = (data as? [String: Any])?["session_id"] as? String, let chat = self.chats[sid], chat.total != nil, chat.live == nil {
                self.refresh(chat)
            }
        case "session_loaded":
            if let data = data as? [String: Any] {
                self.loaded(data)
            }
        case "session_history_page":
            if let data = data as? [String: Any] {
                self.loaded(data)
            }
        case "error":
            self.notTaken(type, envelope)
            if envelope["data"] == nil, envelope["action"] as? String == "load_session", let request = envelope["request_id"] as? String {
                self.failLoad(request: request)
            }
        case "action_error":
            self.notTaken(type, envelope)
        case "operation_error":
            self.notTaken(type, envelope)
            if let data = data as? [String: Any] {
                let code = (data["code"] as? String) ?? ""
                let request = (data["request_id"] as? String) ?? ""
                TelegramServerLog.write("operation_error \(code) action=\((data["action"] as? String) ?? "") session=\((data["session_id"] as? String) ?? "") req=\(request)")
                if self.pendingLoads[request] != nil {
                    self.failLoad(request: request, permanent: code == "session_not_found")
                }
            }
        case "question.asked":
            if let dict = data as? [String: Any] {
                self.handleWaitAsked(dict)
            }
        case "question.replied":
            if let dict = data as? [String: Any], let waitId = dict["id"] as? String {
                let zh = Locale.preferredLanguages.first?.hasPrefix("zh") == true
                self.handleWaitEnded(id: waitId, summary: zh ? "已在电脑端处理" : "Answered on computer")
            }
        case "question.rejected":
            if let dict = data as? [String: Any], let waitId = dict["id"] as? String {
                let zh = Locale.preferredLanguages.first?.hasPrefix("zh") == true
                self.handleWaitEnded(id: waitId, summary: zh ? "已取消" : "Cancelled")
            }
        case "execution.command.updated":
            if let command = (data as? [String: Any])?["command"] as? [String: Any] {
                self.handleWaitCommandResult(Wire.CommandState(json: command))
            }
        case "permission_changed":
            if let dict = data as? [String: Any], dict["error"] == nil,
               let sid = dict["session_id"] as? String, let chat = self.chats[sid] {
                if let mode = dict["mode"] as? String { chat.settings.permissionMode = mode }
                if let ver = dict["version"] as? Int { chat.settings.permissionVersion = ver }
            }
        case "sandbox_changed":
            if let dict = data as? [String: Any], dict["error"] == nil,
               let sid = dict["session_id"] as? String, let chat = self.chats[sid] {
                if let enabled = (dict["sandbox"] as? Bool) ?? (dict["sandbox_enabled"] as? Bool) {
                    chat.settings.sandboxEnabled = enabled
                }
                if let available = dict["sandbox_available"] as? Bool {
                    chat.settings.sandboxAvailable = available
                }
            }
        case "attended_changed":
            if let dict = data as? [String: Any], let sid = dict["session_id"] as? String, let chat = self.chats[sid],
               let attended = dict["attended"] as? Bool {
                chat.settings.unattended = !attended
            }
        case "provider_changed", "model_switched":
            if let dict = data as? [String: Any], let sid = dict["session_id"] as? String, let chat = self.chats[sid] {
                self.applyProviderInfo(dict, to: chat)
            }
        default:
            break
        }
    }

    private func rebuild() {
        guard self.agentsRead, let computer = self.computer, let rawProjects = self.rawProjects, let rawSessions = self.rawSessions else {
            return
        }
        var projects: [Project] = []
        var owner: [String: String] = [:]
        var defaultProject: String?
        for item in rawProjects {
            guard let id = item["id"] as? String else {
                continue
            }
            let sessions = Set((item["session_ids"] as? [String]) ?? [])
            let isDefault = (item["is_default"] as? Bool) ?? false
            if isDefault {
                defaultProject = id
            }
            for session in sessions {
                owner[session] = id
            }
            if (item["hidden"] as? Bool) == true {
                continue
            }
            projects.append(Project(id: id, name: (item["name"] as? String) ?? "", channel: self.identity.channel(computer: computer.id, project: id), isDefault: isDefault, sessions: sessions))
        }
        let channels = Dictionary(uniqueKeysWithValues: projects.map { ($0.id, $0.channel) })
        let names = Dictionary(projects.map { ($0.id, $0.name) }, uniquingKeysWith: { first, _ in first })
        var chats: [String: Chat] = [:]
        var retitled: [Chat] = []
        var repinned: [Chat] = []
        var toRefresh: [Chat] = []
        for item in rawSessions {
            guard let id = item["id"] as? String, (item["archived"] as? Bool) != true else {
                continue
            }
            var named = owner[id]
            let heldChat = self.chats[id]
            if let heldChat {
                if let named, named == heldChat.project {
                    heldChat.projectBindPending = false
                } else if named == nil, channels[heldChat.project] != nil {
                    let itemProjName = item["project"] as? String
                    if heldChat.projectBindPending || heldChat.live != nil || self.hasInFlightSend(for: heldChat)
                        || itemProjName == nil || itemProjName!.isEmpty || names[heldChat.project] == itemProjName {
                        // The list of chats is ahead of the list of projects for a
                        // chat begun a moment ago: keep its held project.
                        named = heldChat.project
                    }
                }
            }
            guard let project = named ?? defaultProject, let channel = channels[project] else {
                continue
            }
            let preview = TelegramMarkers.line((item["preview"] as? String) ?? "")
            var title = (item["title"] as? String) ?? ""
            if title.isEmpty || title == "New conversation" || title == "Untitled" {
                title = preview.isEmpty ? "New conversation" : String(preview.prefix(60))
            }
            let created = Int32((item["created_at"] as? Double) ?? 0)
            let updated = Int32((item["updated_at"] as? Double) ?? Double(created))
            var chat = self.chats[id] ?? Chat(id: id, title: title, preview: preview, updated: updated, created: created, pinned: false, unread: false, agent: "", project: project)
            let owner = (item["machine_id"] as? String).flatMap { $0.isEmpty || $0 == "local" ? nil : $0 }
            if chat.channel != 0 && (chat.channel != channel || chat.machineID != owner) {
                // Moved to another project: there it is a chat Telegram has not seen.
                TelegramServerLog.write("moved \(id)")
                self.removed?(chat)
                chat = Chat(id: id, title: title, preview: preview, updated: updated, created: created, pinned: false, unread: false, agent: "", project: project)
            }
            let grew = chat.channel != 0 && (updated > chat.updated || (!preview.isEmpty && preview != chat.preview))
            let pinned = (item["pinned"] as? Bool) ?? false
            if let naming = chat.naming {
                title = naming
            }
            if chat.channel != 0 && chat.title != title {
                retitled.append(chat)
            }
            if chat.channel != 0 && chat.pinned != pinned {
                repinned.append(chat)
            }
            chat.title = title
            chat.preview = preview
            chat.updated = chat.live != nil ? max(chat.updated, updated) : updated
            chat.created = created
            chat.pinned = pinned
            chat.unread = (item["unread"] as? Bool) ?? false
            if chat.channel != 0 && chat.agent != ((item["agent_id"] as? String) ?? "") {
                TelegramServerLog.write("agent of \(id.suffix(6)): \(chat.agent) -> \((item["agent_id"] as? String) ?? "")")
            }
            chat.agent = (item["agent_id"] as? String) ?? ""
            if let harness = item["harness"] as? String {
                chat.settings.harness = harness
            }
            chat.project = project
            chat.machineID = owner
            chat.channel = channel
            if !self.isCatalogue {
                self.assignTopicIDs(chat)
            }
            if grew && chat.total != nil && chat.live == nil {
                toRefresh.append(chat)
            }
            chat.listing = nil
            chats[id] = chat
        }
        let before = self.chats
        for (id, chat) in before where (chat.local || chat.listing != nil) && chats[id] == nil {
            chats[id] = chat
        }
        let held = self.projects
        self.projects = projects
        self.chats = chats
        if self.built || self.arriving {
            self.arriving = false
            for project in held where !projects.contains(where: { $0.channel == project.channel }) {
                self.left?(project)
            }
            for project in projects where held.first(where: { $0.channel == project.channel })?.name != project.name {
                self.joined?(project)
            }
        }
        if self.built {
            for (id, chat) in before where chats[id] == nil {
                TelegramServerLog.write("gone \(id)")
                self.removed?(chat)
            }
            for chat in retitled {
                self.retitled?(chat)
            }
            for chat in repinned {
                self.repinned?(chat)
            }
            for chat in chats.values {
                self.touched?(chat)
            }
            for chat in toRefresh {
                self.refresh(chat)
            }
        } else {
            // What the lists say as the app opens is what Telegram is given
            // when it asks: none of it is news.
            self.built = true
            for chat in chats.values where !self.isCatalogue {
                _ = self.last(of: chat)
                if self.place(chat, .agent) != nil {
                    _ = self.last(of: chat, .agent)
                }
            }
        }
        self.catalogueChanged?()
        self.becomeReady()
        if self.connected {
            self.drainAllQueuedSends()
        }
    }

    func becomeReady() {
        if !self.isCatalogue && self.computer != nil && !self.formatterAsked {
            // The first answers wait for Telegram's Markdown converter, so a
            // reply is never sent once plain and once formatted.
            self.formatterAsked = true
            TelegramRich.whenAvailable(on: self.queue) { [weak self] in
                self?.becomeReady()
            }
            return
        }
        self.ready = true
        let waiting = self.waiting
        self.waiting = []
        for block in waiting {
            block()
        }
    }

    // MARK: A chat's turns

    private func scheduleLoadTimeout(_ request: String, session: String) {
        self.queue.asyncAfter(deadline: .now() + 20.0) { [weak self] in
            guard let self, self.pendingLoads[request] != nil else {
                return
            }
            TelegramServerLog.write("load timeout \(session) req \(request.prefix(8))")
            self.failLoad(request: request, permanent: false)
        }
    }

    private func failLoad(request: String, permanent: Bool = false) {
        let session = self.pendingLoads.removeValue(forKey: request)
        self.asked.removeValue(forKey: request)
        let wasRefresh = self.refreshes.remove(request) != nil
        let page = self.pages.removeValue(forKey: request)
        if wasRefresh {
            if let session, let chat = self.chats[session] {
                chat.refreshing = false
                chat.refreshAgain = false
                if chat.runActive && !chat.queuedSends.isEmpty {
                    self.scheduleRunActiveProbe(for: chat)
                } else {
                    self.drainQueuedSend(for: chat)
                }
            }
            return
        }
        if let page {
            page(false)
            return
        }
        if let session {
            self.finishReading(session, found: false, permanent: permanent)
        }
    }

    private func failAllLoads() {
        for request in Array(self.pendingLoads.keys) {
            self.failLoad(request: request, permanent: false)
        }
        for chat in self.chats.values {
            chat.refreshing = false
            chat.refreshAgain = false
            if !chat.reading.isEmpty {
                self.finishReading(chat.id, found: false, permanent: false)
            }
        }
        let leftoverPages = Array(self.pages.values)
        self.pages.removeAll()
        for page in leftoverPages {
            page(false)
        }
        self.refreshes.removeAll()
        self.asked.removeAll()
        self.pendingLoads.removeAll()
    }

    private func assignTopicIDs(_ chat: Chat) {
        guard let computer = self.computer else { return }
        let begun = chat.created != 0 ? chat.created : chat.updated
        chat.topic = self.identity.topic(in: chat.channel, of: chat.id, begun: begun)
        chat.direct = self.identity.topic(in: TelegramIdentity.account, of: computer.id + "/" + chat.id, begun: begun)
    }

    /// Reads a chat's newest turns from the computer, once. `side` is where
    /// Telegram asks for them.
    func read(_ chat: Chat, _ side: Side = .forum, completion: @escaping (Bool) -> Void) {
        if chat.topic == 0 { self.assignTopicIDs(chat) }
        let asked = chat.shown.insert(side).inserted
        if chat.total != nil {
            if asked {
                // Read for the other place already: here they are in the answer.
                _ = self.last(of: chat, side)
            }
            completion(true)
            return
        }
        chat.reading.append(completion)
        if chat.reading.count > 1 {
            return
        }
        let request = UUID().uuidString.lowercased()
        self.pendingLoads[request] = chat.id
        self.asked[request] = Date()
        self.scheduleLoadTimeout(request, session: chat.id)
        self.connection.send(["action": "load_session", "session_id": chat.id, "request_id": request, "history_version": 3])
    }

    /// Reads the turns before the oldest one held, down to `turn`.
    func read(_ chat: Chat, backTo turn: Int, completion: @escaping (Bool) -> Void) {
        guard let oldest = chat.turns.keys.min(), oldest > max(0, turn), let cursor = chat.turnIds[oldest] else {
            completion(true)
            return
        }
        let request = UUID().uuidString.lowercased()
        self.pendingLoads[request] = chat.id
        self.pages[request] = { [weak self, weak chat] found in
            guard let self, let chat, found, let now = chat.turns.keys.min(), now < oldest else {
                completion(found)
                return
            }
            self.read(chat, backTo: turn, completion: completion)
        }
        self.scheduleLoadTimeout(request, session: chat.id)
        self.connection.send(["action": "load_session", "session_id": chat.id, "request_id": request, "history_version": 3, "history_before": cursor])
    }

    private func loaded(_ data: [String: Any]) {
        let request = data["request_id"] as? String
        guard let id = data["id"] as? String, let chat = self.chats[id] else {
            if let request {
                self.failLoad(request: request, permanent: false)
            }
            return
        }
        if let request {
            // Late replies to a timed-out or superseded page cannot bind
            // to the new branch.
            guard self.pendingLoads.removeValue(forKey: request) == id else { return }
            if let asked = self.asked.removeValue(forKey: request) {
                TelegramServerLog.write("read \(id) in \(Int(Date().timeIntervalSince(asked) * 1000)) ms")
            }
        }
        let previousBranch = chat.branch
        if (data["action"] as? String) == "load_session" {
            chat.branch = data["active_branch_id"] as? String
            self.applySettings(data["settings"] as? [String: Any], to: chat)
            self.applyProviderInfo(data["provider_info"] as? [String: Any], to: chat)
            if let harness = data["harness"] as? String {
                chat.settings.harness = harness
            }
            if let attended = data["attended"] as? Bool {
                chat.settings.unattended = !attended
            }
            if data["restart_undecided"] as? Bool == true {
                self.holdForRestart(chat)
            } else {
                chat.restartHold = nil
            }
            if let runActive = data["run_active"] as? Bool {
                if runActive {
                    self.runs(chat, data["run_task"] as? [String: Any])
                } else if !self.hasInFlightSend(for: chat) {
                    chat.runActive = false
                    chat.runActiveFallbackGeneration &+= 1
                    chat.execution = nil
                }
            }
            if !self.isDemo && !self.isCatalogue {
                self.connection.http("/api/questions?session_id=\(chat.id)") { [weak self, weak chat] value in
                    guard let self, chat != nil, let list = (value as? [String: Any])?["questions"] as? [[String: Any]] else {
                        return
                    }
                    for item in list {
                        self.handleWaitAsked(item)
                    }
                }
            }
        }
        let window = data["window"] as? [String: Any]
        let turns = (data["turns"] as? [[String: Any]]) ?? []
        let refresh = request.map { self.refreshes.remove($0) != nil } ?? false
        let start = (window?["start"] as? Int) ?? 0
        if refresh && chat.live == nil {
            let replaced = turns.enumerated().contains { offset, turn in
                guard let previous = chat.turnIds[start + offset], let next = turn["id"] as? String else { return false }
                return previous != next
            }
            if replaced || previousBranch != chat.branch || start > (chat.total ?? 0) {
                chat.turns.removeAll()
                chat.turnIds.removeAll()
                let stale = self.pendingLoads.filter { $0.value == id && self.pages[$0.key] != nil }
                for key in stale.keys { self.failLoad(request: key) }
            }
        }
        if let total = window?["total"] as? Int {
            if refresh && chat.live == nil {
                // The computer's turns as they are now: a turn held past them was never kept.
                chat.total = total
                for index in chat.turns.keys where index >= total {
                    chat.turns[index] = nil
                    chat.turnIds[index] = nil
                }
            } else {
                chat.total = max(total, chat.total ?? 0)
            }
        } else if chat.total == nil {
            chat.total = turns.count
        }
        for (offset, turn) in turns.enumerated() {
            let index = start + offset
            if refresh, let live = chat.live, index >= live {
                // The turn being streamed is ahead of what the computer has saved of it.
                continue
            }
            chat.turnIds[index] = turn["id"] as? String
            let rows = self.withResults(((turn["rows"] as? [[String: Any]]) ?? []).compactMap(TelegramWorld.row), of: chat)
            chat.turns[index] = rows
            if let maxRowDate = rows.map(\.date).max(), maxRowDate > chat.updated {
                chat.updated = maxRowDate
            }
        }
        if let err = chat.lastError {
            let rows = chat.turns[err.turn] ?? []
            if rows.contains(where: { $0.role == "assistant" }) {
                chat.lastError = nil
            } else {
                var updatedRows = rows
                updatedRows.append(Row(id: "err_" + UUID().uuidString.lowercased(), role: "assistant", kind: "assistant", content: "⚠️ " + err.text, date: err.date, blocks: [], running: false))
                chat.turns[err.turn] = updatedRows
                chat.total = max(chat.total ?? 0, err.turn + 1)
            }
        }
        var completed = false
        let finishLoaded = { [weak self, weak chat] in
            guard let self, let chat, !completed else {
                return
            }
            completed = true
            if refresh {
                chat.refreshing = false
                self.touched?(chat)
                if chat.live == nil {
                    self.endDraft(chat)
                }
                if chat.refreshAgain {
                    chat.refreshAgain = false
                    self.refresh(chat)
                } else if chat.runActive && !chat.queuedSends.isEmpty {
                    self.scheduleRunActiveProbe(for: chat)
                } else {
                    self.drainQueuedSend(for: chat)
                }
                return
            }
            // Turns read because Telegram asked for them are given in the answer.
            for side in chat.shown where self.place(chat, side) != nil {
                _ = self.last(of: chat, side)
            }
            if let request, let page = self.pages.removeValue(forKey: request) {
                page(true)
            } else {
                self.finishReading(chat.id, found: true)
                if chat.refreshAgain {
                    chat.refreshAgain = false
                    self.refresh(chat)
                }
            }
        }
        // The combined list only renders text. It needs no attachment probes.
        if self.isCatalogue {
            finishLoaded()
            return
        }
        // A message is given with its files, so what Telegram is told of
        // them is learned before the turns are; bound the wait so slow
        // attachment probes never stall opening a topic.
        self.queue.asyncAfter(deadline: .now() + 1.5, execute: finishLoaded)
        self.learn(chat) { [weak self, weak chat] in
            if completed {
                if let chat {
                    self?.touched?(chat)
                }
                return
            }
            finishLoaded()
        }
    }

    /// Learns what Telegram is told of the files a chat's turns carry.
    private func learn(_ chat: Chat, completion: @escaping () -> Void) {
        var files: [TelegramFile] = []
        for rows in chat.turns.values {
            for row in rows where !row.files.isEmpty {
                files += row.files
            }
        }
        if files.isEmpty {
            completion()
        } else {
            self.files.learn(files, session: chat.id, connection: self.connection, completion: completion)
        }
    }

    private func finishReading(_ session: String, found: Bool, permanent: Bool = false) {
        guard let chat = self.chats[session] else {
            return
        }
        if !found && permanent && chat.total == nil {
            chat.total = 0
        }
        let reading = chat.reading
        chat.reading = []
        for completion in reading {
            completion(found)
        }
    }

    // MARK: Live

    private static var now: Int32 {
        return Int32(Date().timeIntervalSince1970)
    }

    /// Takes one chat's changed fields into the list held; a chat it does not know and the
    /// frame tells only in part is listed again.
    private func mergeSessionRows(_ rows: [[String: Any]]) {
        guard var list = self.rawSessions else { return }
        var indexByID: [String: Int] = [:]
        for (index, row) in list.enumerated() {
            if let id = row["id"] as? String { indexByID[id] = index }
        }
        for row in rows {
            guard let id = row["id"] as? String else { continue }
            if let index = indexByID[id] {
                list[index].merge(row) { _, next in next }
            } else {
                indexByID[id] = list.count
                list.append(row)
            }
        }
        self.rawSessions = list
    }

    private var rebuildScheduled = false

    private func patch(_ row: [String: Any]) {
        guard let id = row["id"] as? String, var list = self.rawSessions else {
            self.relist()
            return
        }
        if let index = list.firstIndex(where: { $0["id"] as? String == id }) {
            list[index].merge(row) { _, new in new }
        } else if row["updated_at"] is Double {
            list.append(row)
        } else {
            self.relist()
            return
        }
        self.rawSessions = list
        // A background import announces a batch one row at a time.
        // Group the catalogue rebuilds rather than sorting every list per row.
        guard self.isCatalogue else { self.rebuild(); return }
        guard !self.rebuildScheduled else { return }
        self.rebuildScheduled = true
        self.queue.asyncAfter(deadline: .now() + 0.1) { [weak self] in
            self?.rebuildScheduled = false
            self?.rebuild()
        }
    }

    /// Reads the lists again, a moment after the frame that says they changed.
    func relist() {
        if self.relisting {
            return
        }
        self.relisting = true
        self.queue.asyncAfter(deadline: .now() + 0.4) { [weak self] in
            guard let self else {
                return
            }
            self.relisting = false
            self.listSessions()
        }
    }

    /// Asks for the computer's chats. `taken` are chats it has by now, so an
    /// answer without one of them means that it is gone.
    private func listSessions(having taken: [Chat] = []) {
        let request = UUID().uuidString.lowercased()
        for chat in taken {
            chat.listing = request
        }
        self.connection.send(["action": "list_sessions", "history_version": 3, "local_only": self.onlyLocalSessions, "request_id": request])
    }

    /// Reads a chat's newest turns again and tells Telegram what changed.
    func refresh(_ chat: Chat, checkSource: Bool = false) {
        if self.isDemo {
            return
        }
        guard chat.total != nil else {
            return
        }
        if chat.refreshing {
            chat.refreshAgain = true
            return
        }
        chat.refreshing = true
        let request = UUID().uuidString.lowercased()
        self.pendingLoads[request] = chat.id
        self.refreshes.insert(request)
        self.scheduleLoadTimeout(request, session: chat.id)
        self.connection.send(["action": "load_session", "session_id": chat.id, "request_id": request, "history_version": 3, "external_refresh": !checkSource])
    }

    /// A turn begins with what the person wrote.
    func begin(_ chat: Chat, text: String, date: Int32) -> Int {
        let turn = chat.total ?? 0
        chat.lastError = nil
        let written = TelegramMarkers.split(text)
        chat.turns[turn] = [Row(id: "", role: "user", kind: "user", content: written.text, date: date, blocks: [], running: false, files: written.files)]
        chat.total = turn + 1
        chat.live = turn
        chat.updated = max(chat.updated, date)
        return turn
    }

    private func hasInFlightSend(for chat: Chat) -> Bool {
        return self.sends.values.contains(where: { $0.chat === chat })
    }

    private func isBusy(_ chat: Chat) -> Bool {
        return chat.runActive || chat.live != nil || chat.refreshing || self.hasInFlightSend(for: chat)
    }

    /// Sends a message of the person's to a chat whose turns are read. The
    /// ids given once the computer has taken it are the ones its row will
    /// have when the chat is read again, one for each file past the first;
    /// nil says the computer did not take it.
    ///
    /// A message with files is not one until the computer has kept them:
    /// where it keeps a file is what Telegram knows the file by.
    /// If another turn is already running or refreshing on this chat, the
    /// message is queued per chat and dispatched once the active run clears.
    /// `random` is Telegram's own number of the message, 0 for one without.
    func send(_ chat: Chat, _ side: Side = .forum, text: String, files: [TelegramUpload] = [], random: Int64 = 0, completion: @escaping ((ids: [Int32], date: Int32)?) -> Void) {
        if self.isBusy(chat) || !chat.queuedSends.isEmpty || (!self.isDemo && self.capabilities == nil) {
            chat.queuedSends.append(QueuedSend(side: side, text: text, files: files, random: random, completion: completion))
            TelegramServerLog.write("queued send \(chat.id.suffix(6)) queue=\(chat.queuedSends.count) busy=\(self.isBusy(chat)) connected=\(self.connected)")
            if self.isBusy(chat) && !chat.refreshing && !self.hasInFlightSend(for: chat) && (self.isDemo || self.connected) {
                self.scheduleRunActiveProbe(for: chat)
            }
            return
        }
        self.dispatchSend(chat, side, text: text, files: files, random: random, completion: completion)
    }

    private func dispatchSend(_ chat: Chat, _ side: Side, text: String, files: [TelegramUpload], random: Int64, completion: @escaping ((ids: [Int32], date: Int32)?) -> Void) {
        let now = TelegramWorld.now
        let maxKnown = self.chats.values.map(\.updated).max() ?? 0
        let date = (maxKnown > now && maxKnown <= now + 120) ? maxKnown + 1 : max(now, chat.updated)
        let before = self.top(of: chat, side)
        let channelHighest: Int32 = {
            switch side {
            case .forum:
                return self.chats.values
                    .filter { $0.channel == chat.channel }
                    .compactMap { $0.told.keys.max() ?? ($0.total != nil ? self.top(of: $0, .forum) : nil) }
                    .max() ?? 0
            case .agent:
                let agentUser = self.agent(chat.agent)?.user
                return self.chats.values
                    .filter { $0.direct != 0 && (agentUser == nil || self.agent($0.agent)?.user == agentUser) }
                    .compactMap { $0.toldDirect.keys.max() ?? ($0.total != nil ? self.top(of: $0, .agent) : nil) }
                    .max() ?? 0
            }
        }()
        let previousLive = chat.live
        let hadTotal = chat.total != nil
        let turn = self.begin(chat, text: files.isEmpty ? text : "", date: date)
        chat.runActive = true
        chat.runActiveFallbackGeneration &+= 1
        var ids = [self.number(chat, side, .row(turn: turn, row: 0), at: date, after: max(before, channelHighest))]
        for part in 1 ..< max(1, files.count) {
            ids.append(self.number(chat, side, .part(turn: turn, row: 0, part: part), at: date, after: ids[ids.count - 1]))
        }
        if files.isEmpty {
            chat[keyPath: side.told][ids[0]] = text
        }
        // The same message again after it was marked as not sent keeps its id,
        // and so does one Telegram sends again because the app was ended first.
        let failed = self.failedRequests.isEmpty ? nil : self.failedRequests.removeValue(forKey: Self.content(of: chat, text: text, files: files))
        var known = random == 0 ? nil : "ios-" + String(UInt64(bitPattern: random), radix: 16)
        if let given = known, self.spentRequests.contains(SendID(chat: chat.id, request: given)) {
            known = nil
        }
        if let failed, failed.branch == nil || chat.branch == nil || failed.branch == chat.branch {
            known = failed.request
        }
        let request = known.flatMap { self.repeatsSends(chat) ? $0 : nil } ?? UUID().uuidString.lowercased()
        // Omit expected_branch_id so mobile sends target the conversation's active branch without
        // spurious BranchConfigConflict rejections when chat.branch is nil or synced on desktop.
        var frame = Wire.ChatCommand(text: text, sessionId: chat.id, clientRequestId: request, permissionMode: "inherit")
        if chat.local {
            frame.projectId = chat.project
            if !chat.agent.isEmpty {
                frame.agentId = chat.agent
            }
        }
        for file in files {
            self.files.expect(file.facts, session: chat.id)
        }
        if self.isDemo {
            self.demoSend(chat, side, text: text, files: files, ids: ids, date: date, completion: completion)
            return
        }
        let id = SendID(chat: chat.id, request: request)
        self.sends[id] = Send(chat: chat, turn: turn, previousLive: previousLive, hadTotal: hadTotal, side: side, text: text, messages: ids, files: files, random: random, frame: frame, completion: completion, repeated: request == failed?.request && failed?.mayRun == true, done: { taken in
            completion(taken ? (ids, date) : nil)
        })
        // The computer answers a message it has with what it took or why
        // not, in its own time: a chat's first file is one it sets a folder
        // up for. Until then the message is on its way, as Telegram shows
        // it, whatever becomes of the connection (`capabilitiesRead`).
        self.transmit(id)
    }

    private func transmit(_ request: SendID) {
        guard let send = self.sends[request] else {
            return
        }
        let transmission = UUID().uuidString.lowercased()
        self.sends[request]?.attempts += 1
        self.sends[request]?.repeated = send.repeated || send.interrupted || send.transmission != nil
        self.sends[request]?.transmission = transmission
        var frame = send.frame
        frame.requestId = transmission
        if !send.files.isEmpty {
            // A picture a model reads is handed to it; any other file is kept for the agent's tools.
            frame.attachments = send.files.map { file in
                let shown = ["image/jpeg", "image/png", "image/webp", "image/gif"].contains(file.facts.type)
                return Wire.Attachment(data: file.data.base64EncodedString(), type: shown ? "image" : "document", mediaType: file.facts.type, filename: file.name)
            }
        }
        self.connection.send(frame.json)
    }

    /// Unless the computer answers it, or the connection ends, before then.
    private func transmitAgain(_ request: SendID, after seconds: Double) {
        guard let transmission = self.sends[request]?.transmission else {
            return
        }
        self.queue.asyncAfter(deadline: .now() + seconds) { [weak self] in
            guard let self, self.sends[request]?.transmission == transmission else {
                return
            }
            self.transmit(request)
        }
    }

    /// The message a receipt names, while it waits for one.
    private func sendNamed(by data: [String: Any]) -> SendID? {
        guard let request = data["client_request_id"] as? String, let session = data["session_id"] as? String else {
            return nil
        }
        let id = SendID(chat: session, request: request)
        if self.sends[id] != nil {
            return id
        }
        // A chat begun on the phone may get an id of the computer's.
        return self.chats[session] != nil ? nil : self.sends.first { $0.key.request == request && $0.value.chat.local }?.key
    }

    /// An error that says a message was not taken, or not what became of it.
    /// The rule of `openprogram/interfaces/send_refusal.py`: it counts for the
    /// one transmission it names by action, chat and `request_id`. An error
    /// that lacks or contradicts one of them ends no message.
    private func notTaken(_ type: String, _ envelope: [String: Any]) {
        let fields: [String: Any]
        let code: String
        if type == "error" {
            let refusal = Wire.AccessRefusal(json: envelope)
            guard envelope["data"] == nil, refusal.error == "forbidden" else {
                return
            }
            fields = envelope
            code = "forbidden"
        } else {
            fields = (envelope["data"] as? [String: Any]) ?? [:]
            code = (fields["code"] as? String) ?? ""
        }
        guard fields["action"] as? String == "chat", let session = fields["session_id"] as? String, let transmission = fields["request_id"] as? String,
              let request = self.sends.first(where: { $0.key.chat == session && $0.value.transmission == transmission })?.key,
              fields["client_request_id"] == nil || fields["client_request_id"] as? String == request.request else {
            return
        }
        if code == "worker_stopping", let chat = self.sends[request]?.chat, !chat.queuedSends.isEmpty {
            // Each message behind it would only be refused as well.
            self.holdForRestart(chat)
        }
        if Wire.sendRefusals[code] != nil, self.sends[request]?.repeated == false {
            // The computer's own words name rights and chats: they are not shown.
            self.refuse(request, code: code)
        } else if let send = self.sends[request], self.repeatsSends(send.chat), send.attempts < Self.attemptLimit {
            // Its turn may be running. Under its id it does not run twice, and
            // the answer to it tells.
            self.transmitAgain(request, after: 1)
        } else {
            self.refuse(request, code: "unconfirmed")
        }
    }

    /// Files by their bytes: Telegram may name the same file anew.
    private static func content(of chat: Chat, text: String, files: [TelegramUpload]) -> SentContent {
        return SentContent(chat: chat.id, text: text, files: files.map { Data(SHA256.hash(data: $0.data)) })
    }

    /// The computer has the message, in the chat it calls `session`. `stored`
    /// is its text as kept there; nil when the answer does not give it.
    private func take(_ request: SendID, session: String, stored: String?) {
        guard let send = self.sends.removeValue(forKey: request) else {
            return
        }
        let chat = send.chat
        // Turns not read yet, or missed while the connection was gone.
        let readAgain = (!send.hadTotal && !chat.local) || send.interrupted || stored == nil
        self.adopt(chat, as: session)
        let finish = { [weak self] in
            send.done(true)
            guard let self, readAgain else {
                return
            }
            // Clear `live` before refreshing so loaded() doesn't skip real turns
            // behind `index >= live`; a later turn's is not this message's.
            if chat.live == send.turn {
                chat.live = nil
            }
            self.refresh(chat)
        }
        if send.files.isEmpty {
            finish()
        } else if let stored {
            self.keep(send, written: TelegramMarkers.split(stored), completion: finish)
        } else {
            self.readStored(send, completion: finish)
        }
    }

    /// Reads where the computer keeps the files of a message it took earlier:
    /// the answer to a repeated send says only that it has it.
    private func readStored(_ send: Send, completion: @escaping () -> Void) {
        self.request(["action": "load_session", "session_id": send.chat.id, "history_version": 3]) { [weak self] _, data in
            let turns = (data["turns"] as? [[String: Any]]) ?? []
            let rows = turns.flatMap { ($0["rows"] as? [[String: Any]]) ?? [] }.compactMap(TelegramWorld.row)
            let words = send.text.trimmingCharacters(in: .whitespacesAndNewlines)
            let row = rows.last(where: { $0.role == "user" && $0.files.count == send.files.count && $0.content == words })
            // With no such row the files are given by name until the chat is read.
            self?.keep(send, written: (row?.content ?? send.text, row?.files ?? send.files.map { TelegramFile(name: $0.name, path: "") }), completion: completion)
        }
    }

    /// The computer answered that it will not start the message now.
    private func declined(_ request: SendID, code: String, detail: String, retryAfter: Double) {
        guard let send = self.sends[request] else {
            return
        }
        switch code {
        case "request_admitted":
            // It took the message on an earlier attempt.
            self.take(request, session: send.chat.id, stored: nil)
        case "request_pending":
            // It has the message and is still at it: asking again is no attempt.
            self.sends[request]?.attempts -= 1
            self.transmitAgain(request, after: retryAfter)
        case "run_active":
            self.requeueAfterRunActive(request)
        default:
            self.refuse(request, code: code, detail: detail)
        }
    }

    /// A command the computer carried out itself: no turn runs and none is
    /// kept, so its answer stands until the chat is read again.
    private func ranCommand(_ request: SendID) {
        guard let send = self.sends[request], let answer = send.commandAnswer else {
            return
        }
        self.sends[request] = nil
        let chat = send.chat
        send.done(true)
        chat.live = nil
        chat.runActive = false
        chat.runActiveFallbackGeneration &+= 1
        chat.turns[send.turn]?.append(Row(id: "command_" + request.request, role: "assistant", kind: "assistant", content: answer, date: TelegramWorld.now, blocks: [], running: false))
        self.touched?(chat)
        self.drainQueuedSend(for: chat)
    }

    /// The computer kept a message's files: its text as stored names where,
    /// in the order they were sent, so what the phone knows of each file is
    /// known of the computer's.
    private func keep(_ send: Send, written: (text: String, files: [TelegramFile]), completion: @escaping () -> Void) {
        let chat = send.chat
        if chat.turns[send.turn]?.isEmpty == false {
            chat.turns[send.turn]?[0].content = written.text
            chat.turns[send.turn]?[0].files = written.files
        }
        if written.files.count == send.files.count {
            for (file, sent) in zip(written.files, send.files) where !file.path.isEmpty {
                self.files.know(file.path, sent.facts)
            }
        }
        for sent in send.files {
            self.files.settle(sent.facts, session: chat.id)
        }
        self.files.learn(written.files.filter { !$0.path.isEmpty }, session: chat.id, connection: self.connection, completion: completion)
    }

    private func rollbackSend(_ send: Send) {
        let chat = send.chat
        if chat.live == send.turn {
            chat.live = send.previousLive
        }
        chat.turns[send.turn] = nil
        if !send.hadTotal {
            chat.total = nil
        } else if chat.total == send.turn + 1 {
            chat.total = send.turn
        }
        for id in send.messages {
            chat[keyPath: send.side.told][id] = nil
        }
        for sent in send.files {
            self.files.settle(sent.facts, session: chat.id)
        }
    }

    /// A message the computer did not take, or may not have: the turn it
    /// began is not one, and the person is told why. Not told with no `code`.
    private func refuse(_ request: SendID, code: String?, detail: String = "") {
        guard let send = self.sends.removeValue(forKey: request) else {
            return
        }
        TelegramServerLog.write("not sent \(send.chat.id) req \(request.request.prefix(8)) \(code ?? "")")
        let chat = send.chat
        if let code {
            if code == "send_not_saved" || code == "request_conflict" {
                // Nothing will ever run under this id.
                self.spentRequests.insert(request)
            } else {
                self.failedRequests[Self.content(of: chat, text: send.text, files: send.files)] = (request.request, chat.branch, send.repeated || Self.openEnds.contains(code))
            }
        }
        self.rollbackSend(send)
        if send.previousLive == nil && !self.hasInFlightSend(for: chat) {
            chat.runActive = false
            chat.runActiveFallbackGeneration &+= 1
        }
        send.done(false)
        if let code {
            self.tellNotSent(code: code, detail: detail)
        }
        if send.interrupted && self.connected && !chat.local {
            // Turns missed while the message held the chat, or the message itself.
            self.refresh(chat)
        }
        self.drainQueuedSend(for: chat)
    }

    /// Telegram marks a message as not sent without a reason: the reason is
    /// shown as the alert a datacenter can have it show.
    private func tellNotSent(code: String, detail: String) {
        let text = Self.reasonNotSent(code: code, detail: detail)
        self.changed?(.updates(.init(updates: [.updateServiceNotification(.init(flags: bits(0), inboxDate: nil, type: "MESSAGE_NOT_SENT", message: text, media: .messageMediaEmpty, entities: []))], users: [], chats: [], date: TelegramWorld.now, seq: 0)))
    }

    /// `Wire.sendRefusals`, which is English.
    private static let sendRefusalsInChinese = [
        "forbidden": "消息未发送：这台手机没有在这个对话中发送消息的权限。",
        "invalid_request": "消息未发送：电脑无法读取这条请求。",
        "machine_unreachable": "消息未发送：保存这个对话的电脑没有连接。",
        "ui_verification_active": "消息未发送：OpenProgram 正在检查更新，检查结束后请重新发送。",
        "unknown_action": "消息未发送：电脑上的 OpenProgram 不接收消息。",
        "worker_stopping": "消息未发送：OpenProgram 正在重启，重新连接后请再次发送。",
    ]

    static func reasonNotSent(code: String, detail: String) -> String {
        let zh = Locale.preferredLanguages.first?.hasPrefix("zh") == true
        if let refusal = Wire.sendRefusals[code] {
            return (zh ? Self.sendRefusalsInChinese[code] : nil) ?? refusal.message
        }
        let reason: String
        switch code {
        case "unconfirmed":
            reason = zh ? "电脑没有确认收到，但可能已经收到这条消息。" : "The computer did not confirm it. It may have received it."
        case "connection_lost":
            reason = zh ? "电脑确认收到之前连接断开了，电脑可能已经收到这条消息。" : "The connection was lost before the computer confirmed it. The computer may have received it."
        case "computer_changed":
            reason = zh ? "电脑确认收到之前，手机已不再连接这台电脑。" : "The phone stopped using that computer before it confirmed the message."
        case "send_not_saved":
            reason = zh ? "电脑没有保存它，请重新发送。" : "The computer did not save it. Send it again."
        case "session_deleted":
            reason = zh ? "这个对话已被删除。" : "The conversation was deleted."
        case "disk_full":
            reason = zh ? "电脑的磁盘已满。请先在电脑上释放空间，然后重新发送。" : "The disk of the computer is full. Free some space on it, then send it again."
        default:
            reason = !detail.isEmpty ? detail : (zh ? "电脑拒绝了这条消息（\(code)）。" : "The computer refused it (\(code)).")
        }
        return (zh ? "消息未发送：" : "Message not sent. ") + reason
    }

    /// Re-queues an unaccepted send after `run_active` without failing it back to Telegram.
    private func requeueAfterRunActive(_ request: SendID) {
        guard let send = self.sends.removeValue(forKey: request) else {
            return
        }
        let chat = send.chat
        self.rollbackSend(send)
        chat.runActive = true
        chat.queuedSends.insert(QueuedSend(side: send.side, text: send.text, files: send.files, random: send.random, completion: send.completion), at: 0)
        TelegramServerLog.write("requeue run_active \(chat.id.suffix(6)) queue=\(chat.queuedSends.count)")
        self.scheduleRunActiveProbe(for: chat)
    }

    private func scheduleRunActiveProbe(for chat: Chat) {
        chat.runActiveFallbackGeneration &+= 1
        let gen = chat.runActiveFallbackGeneration
        self.queue.asyncAfter(deadline: .now() + 2.0) { [weak self, weak chat] in
            guard let self, let chat,
                  self.connected,
                  chat.runActiveFallbackGeneration == gen,
                  chat.runActive,
                  !chat.queuedSends.isEmpty,
                  !self.hasInFlightSend(for: chat),
                  !chat.refreshing else {
                return
            }
            if chat.total != nil {
                self.refresh(chat)
            } else {
                chat.runActive = false
                self.drainQueuedSend(for: chat)
            }
        }
    }

    func drainQueuedSend(for chat: Chat) {
        guard (self.isDemo || self.capabilities != nil),
              self.chats[chat.id] === chat,
              !chat.queuedSends.isEmpty,
              chat.restartHold == nil,
              !self.isBusy(chat) else {
            return
        }
        let next = chat.queuedSends.removeFirst()
        self.dispatchSend(chat, next.side, text: next.text, files: next.files, random: next.random, completion: next.completion)
    }

    private func drainAllQueuedSends() {
        for chat in Array(self.chats.values) {
            self.drainQueuedSend(for: chat)
        }
    }

    private func failQueuedSends(for chat: Chat, code: String? = nil) {
        guard !chat.queuedSends.isEmpty else {
            return
        }
        let pending = chat.queuedSends
        chat.queuedSends = []
        for item in pending {
            item.completion(nil)
        }
        if let code {
            self.tellNotSent(code: code, detail: "")
        }
    }

    /// A chat begun on the phone: the computer has it once its first message is sent.
    func create(in project: Project, title: String, agent: Agent? = nil, untitled: Bool = false) -> Chat {
        let now = TelegramWorld.now
        let chat = Chat(id: "local_" + UUID().uuidString.lowercased(), title: title, preview: "", updated: now, created: now, pinned: false, unread: false, agent: agent?.id ?? "", project: project.id)
        chat.channel = project.channel
        chat.topic = self.identity.topic(in: project.channel, of: chat.id, begun: now)
        if let computer = self.computer {
            chat.direct = self.identity.topic(in: TelegramIdentity.account, of: computer.id + "/" + chat.id, begun: now)
        }
        chat.shown = [.forum, .agent]
        chat.untitled = untitled
        chat.total = 0
        chat.local = true
        self.chats[chat.id] = chat
        return chat
    }

    /// The computer took a chat begun on the phone: it goes by the computer's
    /// id, in the project and under the title it was begun with.
    private func adopt(_ chat: Chat, as session: String) {
        guard chat.local else {
            return
        }
        chat.local = false
        chat.projectBindPending = true
        if session != chat.id {
            self.chats[chat.id] = nil
            self.identity.rename(in: chat.channel, chat: chat.id, to: session)
            if let computer = self.computer {
                self.identity.rename(in: TelegramIdentity.account, chat: computer.id + "/" + chat.id, to: computer.id + "/" + session)
            }
            chat.id = session
            self.chats[session] = chat
        }
        self.connection.send(["action": "set_session_project", "session_id": session, "project_id": chat.project])
        self.connection.send(["action": "list_projects", "session_id": "", "local_only": self.onlyLocalSessions])
        // The projects may be here before a list of chats that has this one.
        self.listSessions(having: [chat])
        if !chat.title.isEmpty && !chat.untitled {
            chat.naming = chat.title
            self.connection.send(["action": "rename_session", "session_id": session, "title": chat.title])
        }
        // The branch the computer made for the chat, for the next message.
        self.refresh(chat)
    }

    func rename(_ chat: Chat, title: String) {
        chat.title = title
        if !chat.local {
            chat.naming = title
            self.connection.send(["action": "rename_session", "session_id": chat.id, "title": title])
        }
    }

    func pin(_ chat: Chat, _ pinned: Bool) {
        chat.pinned = pinned
        if !chat.local {
            self.connection.send(["action": "update_session_flags", "session_id": chat.id, "pinned": pinned])
        }
    }

    func delete(_ chat: Chat) {
        self.failQueuedSends(for: chat)
        chat.runActive = false
        chat.runActiveFallbackGeneration &+= 1
        // Sent again on the next connection, it would begin the chat anew.
        for request in self.sends.filter({ $0.value.chat === chat }).keys {
            self.refuse(request, code: nil)
        }
        self.chats[chat.id] = nil
        self.removed?(chat)
        if !chat.local {
            self.connection.send(["action": "delete_session", "session_id": chat.id])
        }
    }

    /// A turn is over: what the computer saved of it is the chat.
    private func settle(_ chat: Chat, slotCleared: Bool = false) {
        // A message not answered yet is not the turn that is over.
        chat.live = self.sends.values.first(where: { $0.chat === chat })?.turn
        chat.liveBlocksPending = false
        chat.execution = nil
        if slotCleared {
            chat.runActive = false
            chat.runActiveFallbackGeneration &+= 1
        } else if chat.runActive {
            // `result` / `error` arrives slightly before `running_task_clear`.
            // Keep `runActive` until `running_task_clear` lands (or fallback fires).
            chat.runActiveFallbackGeneration &+= 1
            let gen = chat.runActiveFallbackGeneration
            self.queue.asyncAfter(deadline: .now() + 1.0) { [weak self, weak chat] in
                guard let self, let chat, chat.runActiveFallbackGeneration == gen, chat.runActive else {
                    return
                }
                chat.runActive = false
                self.drainQueuedSend(for: chat)
            }
        }
        if chat.total != nil {
            // The reply's message takes the draft's place; the draft ends after it.
            self.refresh(chat)
        } else {
            self.endDraft(chat)
            if slotCleared {
                self.drainQueuedSend(for: chat)
            }
        }
        self.relist()
    }

    func endDraft(_ chat: Chat) {
        guard let id = chat.draft else {
            return
        }
        chat.draft = nil
        chat.draftText = ""
        self.streamEnded?(chat, id)
    }

    /// Stops the run answering in a chat.
    func stop(_ chat: Chat) {
        if self.isDemo {
            self.demoStop(chat)
            return
        }
        guard let execution = chat.execution else {
            return
        }
        self.connection.send(Wire.CancelCommand(commandId: UUID().uuidString.lowercased(), executionId: execution.id, expectedVersion: execution.version, payload: Wire.NoPayload()).json)
    }

    // MARK: Request / Response & Waits

    /// Sends a WS frame carrying a `request_id` and invokes `completion` when
    /// a matching frame arrives (or with `"timeout"` after `wait` seconds).
    func request(_ frame: [String: Any], wait: Double = 15.0, completion: @escaping (String, [String: Any]) -> Void) {
        let requestId = ((frame["request_id"] as? String) ?? UUID().uuidString).lowercased()
        var payload = frame
        payload["request_id"] = requestId
        var done = false
        self.pendingRequests[requestId] = { type, data in
            guard !done else { return }
            done = true
            completion(type, (data as? [String: Any]) ?? [:])
        }
        self.queue.asyncAfter(deadline: .now() + wait) { [weak self] in
            guard !done else { return }
            done = true
            self?.pendingRequests.removeValue(forKey: requestId)
            completion("timeout", [:])
        }
        self.connection.send(payload)
    }

    /// Sends a WS frame and invokes `completion` on the next frame of `type`
    /// (for actions whose response frame does not echo `request_id`).
    func requestByType(_ frame: [String: Any], expecting type: String, completion: @escaping (Any?) -> Void) {
        var done = false
        self.pendingTypeCallbacks[type, default: []].append { data in
            guard !done else { return }
            done = true
            completion(data)
        }
        self.queue.asyncAfter(deadline: .now() + 15.0) { [weak self] in
            guard !done else { return }
            done = true
            if var list = self?.pendingTypeCallbacks[type], !list.isEmpty {
                list.removeFirst()
                self?.pendingTypeCallbacks[type] = list.isEmpty ? nil : list
            }
            completion(nil)
        }
        self.connection.send(frame)
    }

    static func harnessFromProvider(_ provider: String) -> String {
        switch provider {
        case "antigravity-harness": return "antigravity"
        case "claude-code-harness": return "claude-code"
        case "codex-harness": return "codex"
        case "gemini-cli-harness": return "gemini-cli"
        case "deepseek-harness": return "deepseek-harness"
        case "hermes-harness": return "hermes"
        case "cursor-harness": return "cursor"
        case "grok-harness", "opencode-harness", "pi-harness", "goose-harness", "copilot-harness":
            return String(provider.dropLast("-harness".count))
        default:
            // An ACP agent the person added: provider "acp-<id>-harness", harness "acp-<id>".
            return provider.hasPrefix("acp-") && provider.hasSuffix("-harness")
                ? String(provider.dropLast("-harness".count)) : ""
        }
    }

    func applySettings(_ dict: [String: Any]?, to chat: Chat) {
        guard let dict else { return }
        let resolved = ((dict["resolved"] as? [String: Any])?["values"] as? [String: Any]) ?? [:]
        if let effort = (dict["thinking_effort"] as? String) ?? (resolved["thinking_effort"] as? String) {
            chat.settings.thinkingEffort = effort.isEmpty ? "default" : effort
        } else if dict["thinking_effort"] is NSNull {
            chat.settings.thinkingEffort = "default"
        }
        if let perm = (dict["permission_mode"] as? String) ?? (resolved["permission_mode"] as? String) {
            chat.settings.permissionMode = perm
        }
        if let ver = dict["permission_version"] as? Int {
            chat.settings.permissionVersion = ver
        }
        if let web = (dict["web_search"] as? Bool) ?? (resolved["web_search"] as? Bool) {
            chat.settings.webSearch = web
        }
        if let tier = (dict["service_tier"] as? String) ?? (resolved["service_tier"] as? String) {
            chat.settings.fastMode = (tier == "priority" || tier == "fast")
        } else if dict["service_tier"] is NSNull {
            chat.settings.fastMode = false
        }
        if let sandbox = (dict["sandbox"] as? Bool) ?? (dict["sandbox_enabled"] as? Bool) ?? (resolved["sandbox_enabled"] as? Bool) {
            chat.settings.sandboxEnabled = sandbox
        }
        if let avail = dict["sandbox_available"] as? Bool {
            chat.settings.sandboxAvailable = avail
        }
        if let prov = resolved["provider_override"] as? String, !prov.isEmpty, chat.settings.provider.isEmpty {
            chat.settings.provider = prov
            if chat.settings.harness.isEmpty {
                chat.settings.harness = Self.harnessFromProvider(prov)
            }
        }
        if let mod = resolved["model_override"] as? String, !mod.isEmpty, chat.settings.model.isEmpty {
            chat.settings.model = mod
        }
    }

    func applyProviderInfo(_ dict: [String: Any]?, to chat: Chat) {
        guard let dict else { return }
        if let provider = dict["provider"] as? String {
            chat.settings.provider = provider
            if (dict["harness"] as? String) == nil {
                chat.settings.harness = Self.harnessFromProvider(provider)
            }
        }
        if let model = dict["model"] as? String {
            chat.settings.model = model
        }
        if let harness = dict["harness"] as? String {
            chat.settings.harness = harness
        }
    }

    func wait(id: String) -> (Chat, TelegramWaitItem)? {
        for chat in self.chats.values {
            if let item = chat.waits.first(where: { $0.id == id }) {
                return (chat, item)
            }
        }
        return nil
    }

    func openCustomQuestion(in chat: Chat) -> TelegramWaitItem? {
        let open = chat.waits.filter { $0.acceptsAnswer && $0.kind != "approval" && $0.allowCustom }
        return open.count == 1 ? open.first : nil
    }

    func handleWaitAsked(_ dict: [String: Any]) {
        guard let sid = dict["session_id"] as? String, let chat = self.chats[sid],
              let id = dict["id"] as? String, !id.isEmpty else {
            return
        }
        if let held = chat.waits.first(where: { $0.id == id }) {
            held.refresh(from: dict)
            return
        }
        let orderIndex = chat.waitOrder[id] ?? {
            let next = chat.waitOrder.count
            chat.waitOrder[id] = next
            return next
        }()
        guard let item = TelegramWaitItem(from: dict, orderIndex: orderIndex) else {
            return
        }
        chat.waits.append(item)
        chat.updated = max(chat.updated, item.createdAt)
        self.touched?(chat)
    }

    func handleWaitEnded(id: String, summary: String) {
        for chat in self.chats.values {
            if let item = chat.waits.first(where: { $0.id == id }), item.isOpen {
                item.resolvedSummary = summary
                self.touched?(chat)
                return
            }
        }
    }

    func answerWait(_ wait: TelegramWaitItem, in chat: Chat, answer: Any, summary: String) {
        self.submitWait(wait, in: chat, summary: summary) { commandId in
            Wire.WaitAnswerCommand(commandId: commandId, executionId: wait.executionId, expectedVersion: wait.expectedVersion, payload: Wire.WaitAnswerPayload(waitId: wait.id, generation: wait.waitGeneration, answer: answer)).json
        }
    }

    func declineWait(_ wait: TelegramWaitItem, in chat: Chat, summary: String) {
        self.submitWait(wait, in: chat, summary: summary) { commandId in
            Wire.WaitDeclineCommand(commandId: commandId, executionId: wait.executionId, expectedVersion: wait.expectedVersion, payload: Wire.WaitDeclinePayload(waitId: wait.id, generation: wait.waitGeneration, reason: "declined")).json
        }
    }

    /// Fills in a protected form. The values are in this one request and in
    /// nothing that is sent again after a reconnect.
    func fillWait(_ wait: TelegramWaitItem, in chat: Chat, values: [String: String], summary: String) {
        guard wait.acceptsAnswer else {
            return
        }
        let commandId = UUID().uuidString.lowercased()
        wait.sendingCommand = commandId
        wait.refusal = nil
        self.touched?(chat)
        let body: [String: Any] = [
            "type": "execution.command", "action": "execution.wait.answer", "command_id": commandId,
            "execution_id": wait.executionId, "expected_version": wait.expectedVersion,
            "payload": ["wait_id": wait.id, "generation": wait.waitGeneration], "values": values,
        ]
        let sent = WaitCommand(wait: wait, chat: chat, summary: summary, frame: [:])
        self.connection.http("/api/execution/wait/secure-input", body: body, timeout: 60) { [weak self] value in
            guard let self else {
                return
            }
            let answer = value as? [String: Any]
            let command = (answer?["command"] as? [String: Any]).map { Wire.CommandState(json: $0) }
            if command?.status == "applied" {
                wait.sendingCommand = nil
                wait.resolvedSummary = summary
                self.touched?(chat)
                return
            }
            if let version = command?.latestSnapshot?["status_version"] as? Int {
                wait.refresh(from: ["expected_version": version])
            }
            self.reopenWait(sent, commandId: commandId, code: command?.rejectionCode ?? (answer?["error"] as? String))
        }
    }

    /// Sends the command that `frame` makes for a new command id.
    private func submitWait(_ wait: TelegramWaitItem, in chat: Chat, summary: String, frame command: (String) -> [String: Any]) {
        guard wait.acceptsAnswer else {
            return
        }
        if self.isDemo {
            wait.resolvedSummary = summary
            self.demoAnswerWait(wait, in: chat, summary: summary)
            return
        }
        let commandId = UUID().uuidString.lowercased()
        let frame = command(commandId)
        self.waitCommands[commandId] = WaitCommand(wait: wait, chat: chat, summary: summary, frame: frame)
        wait.sendingCommand = commandId
        wait.refusal = nil
        // While the computer cannot be reached, resendWaitCommands sends it.
        if self.connected {
            self.connection.send(frame)
        }
        self.queue.asyncAfter(deadline: .now() + 30.0) { [weak self] in
            // The command stays known: a result that comes after this still counts.
            guard let self, let sent = self.waitCommands[commandId] else {
                return
            }
            self.reopenWait(sent, commandId: commandId, code: nil)
        }
    }

    /// The computer reports a command only on the connection it came on. After
    /// a reconnect the same command, with its id, is answered with the result
    /// it already has, or carried out if it never arrived.
    private func resendWaitCommands() {
        // Not a command whose buttons are back, nor one of another computer's chat.
        self.waitCommands = self.waitCommands.filter { commandId, sent in
            sent.wait.sendingCommand == commandId && sent.wait.isOpen && self.chats[sent.chat.id] === sent.chat
        }
        for sent in self.waitCommands.values {
            self.connection.send(sent.frame)
        }
    }

    private func handleWaitCommandResult(_ command: Wire.CommandState) {
        guard let commandId = command.commandId, let sent = self.waitCommands.removeValue(forKey: commandId) else {
            return
        }
        switch command.status {
        case "accepted", "applying", "applied":
            // Looked up again: the chat may have been deleted or moved since,
            // and drawing one that is gone would hand Telegram its messages anew.
            if let (chat, wait) = self.wait(id: sent.wait.id) {
                wait.resolvedSummary = sent.summary
                self.touched?(chat)
            }
        default:
            if let version = command.latestSnapshot?["status_version"] as? Int {
                sent.wait.refresh(from: ["expected_version": version])
            }
            self.reopenWait(sent, commandId: commandId, code: command.rejectionCode ?? "rejected")
        }
    }

    /// Brings the buttons back with the reason, unless the wait has ended or
    /// another command is on its way, then reads whether the computer still
    /// holds the wait open.
    private func reopenWait(_ sent: WaitCommand, commandId: String, code: String?) {
        let wait = sent.wait
        let chat = sent.chat
        guard wait.sendingCommand == commandId, wait.isOpen, self.chats[chat.id] === chat else {
            return
        }
        wait.sendingCommand = nil
        wait.refusal = TelegramWaitItem.refusal(of: sent.summary, code: code)
        self.touched?(chat)
        self.connection.http("/api/questions?session_id=\(chat.id)") { [weak self] value in
            guard let self, let list = (value as? [String: Any])?["questions"] as? [[String: Any]],
                  wait.acceptsAnswer, self.chats[chat.id] === chat else {
                return
            }
            if let current = list.first(where: { ($0["id"] as? String) == wait.id }) {
                wait.refresh(from: current)
            } else {
                wait.closed = true
                self.touched?(chat)
            }
        }
    }

    private func response(_ data: [String: Any]) {
        guard let kind = data["type"] as? String else {
            return
        }
        let session = (data["session_id"] as? String) ?? ""
        if kind == "error" {
            let code = (data["code"] as? String) ?? ""
            let detail = String(describing: data["content"] ?? data["error"] ?? data["message"] ?? "")
            TelegramServerLog.write("error in \(session) [\(code)]: \(detail)")
            if let request = self.sendNamed(by: data) {
                self.declined(request, code: code, detail: detail, retryAfter: ((data["retry_after_ms"] as? Double) ?? 1000) / 1000)
                return
            }
            if data["client_request_id"] is String {
                // The refusal of a message that no longer waits. A turn that
                // failed is named by its own ids.
                return
            }
        }
        if kind == "local_command", let req = self.sendNamed(by: data) {
            let answer = (data["content"] as? String) ?? ""
            if data["error"] as? Bool == true {
                self.refuse(req, code: (data["code"] as? String) ?? "", detail: answer)
            } else {
                // A command such as `/goal resume` answers and then starts a
                // turn, whose own answer follows under the same id.
                self.sends[req]?.commandAnswer = answer
                self.queue.asyncAfter(deadline: .now() + 2.0) { [weak self] in
                    self?.ranCommand(req)
                }
            }
            return
        }
        guard !session.isEmpty else {
            return
        }
        guard let chat = self.chats[session] else {
            if kind == "user_message" {
                self.relist()
            }
            return
        }
        switch kind {
        case "user_message":
            // Written on the computer, or on another phone.
            guard chat.total != nil, chat.live == nil, let text = data["content"] as? String else {
                return
            }
            chat.runActive = true
            chat.runActiveFallbackGeneration &+= 1
            _ = self.begin(chat, text: text, date: Int32((data["timestamp"] as? Double) ?? Double(TelegramWorld.now)))
            self.learn(chat) { [weak self] in
                self?.touched?(chat)
            }
        case "stream_event":
            guard let event = data["event"] as? [String: Any], let eventType = event["type"] as? String else {
                return
            }
            if ["thinking", "tool_use", "tool_result"].contains(eventType) {
                self.appendLiveStreamEvent(event, to: chat)
                return
            }
            guard eventType == "text", let delta = event["text"] as? String, !delta.isEmpty else {
                return
            }
            if chat.draft == nil {
                chat.draft = Int64.random(in: 1 ... Int64.max)
                chat.draftText = ""
            }
            chat.draftText += delta
            // As often as an eye follows: not once a token.
            if !chat.draftPending {
                chat.draftPending = true
                self.queue.asyncAfter(deadline: .now() + 0.1) { [weak self, weak chat] in
                    guard let self, let chat else {
                        return
                    }
                    chat.draftPending = false
                    if let id = chat.draft {
                        self.streamed?(chat, id)
                    }
                }
            }
        case "result", "error", "cancelled":
            if kind == "error" {
                if self.hasInFlightSend(for: chat) {
                    // The computer names the message it refuses: another turn failed.
                    self.settle(chat)
                    return
                }
                if data["code"] as? String == "run_active" {
                    return
                }
                let detail = ((data["content"] as? String) ?? (data["error"] as? String) ?? (data["message"] as? String) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                if !detail.isEmpty {
                    let turn = chat.live ?? max(0, (chat.total ?? 1) - 1)
                    let now = TelegramWorld.now
                    chat.lastError = (turn: turn, text: detail, date: now)
                    var rows = chat.turns[turn] ?? []
                    if !rows.contains(where: { $0.role == "assistant" && $0.content.contains(detail) }) {
                        rows.append(Row(id: "err_" + UUID().uuidString.lowercased(), role: "assistant", kind: "assistant", content: "⚠️ " + detail, date: now, blocks: [], running: false))
                        chat.turns[turn] = rows
                        chat.total = max(chat.total ?? 0, turn + 1)
                    }
                    self.touched?(chat)
                }
                self.endDraft(chat)
                self.working?(chat, false)
            }
            self.settle(chat, slotCleared: false)
        default:
            break
        }
    }

    private func appendLiveStreamEvent(_ event: [String: Any], to chat: Chat) {
        guard chat.total != nil, let live = chat.live, let eventType = event["type"] as? String else {
            return
        }
        let now = TelegramWorld.now
        var rows = chat.turns[live] ?? []
        var row: Row
        var replaceLast = false
        if let last = rows.last, last.role == "assistant" {
            row = last
            row.running = true
            replaceLast = true
        } else {
            row = Row(id: "live_\(live)", role: "assistant", kind: "assistant", content: "", date: now, blocks: [], running: true)
        }

        switch eventType {
        case "thinking":
            guard let delta = event["text"] as? String, !delta.isEmpty else {
                return
            }
            if var lastBlock = row.blocks.last, (lastBlock["type"] as? String) == "thinking" {
                let existing = (lastBlock["text"] as? String) ?? ""
                if existing.count < 4000 {
                    lastBlock["text"] = existing + delta
                    row.blocks[row.blocks.count - 1] = lastBlock
                }
            } else {
                row.blocks.append(["type": "thinking", "text": delta])
            }
        case "tool_use":
            let name = (event["tool"] as? String) ?? "tool"
            let callId = (event["tool_call_id"] as? String) ?? ""
            if !callId.isEmpty,
               let idx = row.blocks.lastIndex(where: { ($0["type"] as? String) == "tool" && ($0["tool_call_id"] as? String) == callId }) {
                var existing = row.blocks[idx]
                existing["tool"] = name
                existing["input"] = event["input"] ?? existing["input"] ?? ""
                existing["running"] = true
                row.blocks[idx] = existing
            } else {
                row.blocks.append([
                    "type": "tool",
                    "tool": name,
                    "input": event["input"] ?? "",
                    "tool_call_id": callId,
                    "running": true,
                ])
            }
        case "tool_result":
            let name = (event["tool"] as? String) ?? "tool"
            let callId = (event["tool_call_id"] as? String) ?? ""
            let isError = (event["is_error"] as? Bool) ?? false
            let matchIndex: Int?
            if !callId.isEmpty {
                matchIndex = row.blocks.lastIndex(where: { ($0["type"] as? String) == "tool" && ($0["tool_call_id"] as? String) == callId })
            } else {
                matchIndex = row.blocks.lastIndex(where: { ($0["type"] as? String) == "tool" && ($0["tool"] as? String) == name && ($0["running"] as? Bool) == true })
                    ?? row.blocks.lastIndex(where: { ($0["type"] as? String) == "tool" && ($0["tool"] as? String) == name })
            }
            if let idx = matchIndex {
                var existing = row.blocks[idx]
                existing["result"] = event["result"] ?? ""
                existing["is_error"] = isError
                existing["running"] = false
                row.blocks[idx] = existing
            }
        default:
            return
        }

        if replaceLast {
            rows[rows.count - 1] = row
        } else {
            rows.append(row)
        }
        chat.turns[live] = rows
        chat.updated = max(chat.updated, now)

        if !chat.liveBlocksPending {
            chat.liveBlocksPending = true
            self.queue.asyncAfter(deadline: .now() + 0.35) { [weak self, weak chat] in
                guard let self, let chat else {
                    return
                }
                chat.liveBlocksPending = false
                if chat.live == live {
                    self.touched?(chat)
                }
            }
        }
    }

    private static func row(_ item: [String: Any]) -> Row? {
        guard let id = item["id"] as? String, let role = item["role"] as? String, role == "user" || role == "assistant" else {
            return nil
        }
        let kind = (item["rowKind"] as? String) ?? role
        guard kind == "user" || kind == "assistant" else {
            return nil
        }
        let written = TelegramMarkers.split((item["content"] as? String) ?? "")
        var blocks = (item["blocks"] as? [[String: Any]]) ?? []
        if !written.files.isEmpty {
            // A reply's words are in its blocks as well.
            blocks = blocks.map { block in
                guard (block["type"] as? String) == "text", let text = block["text"] as? String else {
                    return block
                }
                var block = block
                block["text"] = TelegramMarkers.split(text).text
                return block
            }
        }
        return Row(id: id, role: role, kind: kind, content: written.text, date: Int32((item["timestamp"] as? Double) ?? 0), blocks: blocks, running: (item["status"] as? String) == "running", files: written.files)
    }
}
