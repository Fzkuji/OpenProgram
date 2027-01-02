import Combine
import Foundation
import TelegramApi

/// What Telegram is answered from: one state per computer (`TelegramWorld`),
/// put together. A project several computers have is one row, the chats of a
/// row are those of all its computers, and each chat belongs to one of them.
///
/// It holds what the computers share: the numbers Telegram knows everything
/// by, where its update sequences stand, and the files being uploaded. What
/// a computer sends goes to that computer's state alone.
///
/// Every computer of the phone is connected at once. One that is asleep keeps
/// its rows: only its own answer, a removal or a revoked pairing takes them.
final class TelegramCatalogue {
    /// A computer's project that a row stands for.
    struct Part {
        let world: TelegramWorld
        let project: TelegramWorld.Project
    }

    /// A row of the project list, in the order of the computers.
    struct Project {
        let channel: Int64
        var parts: [Part]
        /// As the lists show it: different projects with one name are told
        /// apart by their computers.
        var name = ""
    }

    let identity = TelegramIdentity()
    let uploads = TelegramUploads()
    /// Updates for Telegram, as the computers' frames make them.
    var changed: ((Api.Updates) -> Void)?
    /// A computer answers (true) or none can be reached (false).
    var reachable: ((Bool) -> Void)?
    private var isReachable = false
    /// A chat's messages may differ from what Telegram holds.
    var touched: ((TelegramWorld.Chat) -> Void)?
    /// The messages of a chat that wait at the computer are others.
    var waitingChanged: ((TelegramWorld.Chat) -> Void)?
    /// A chat is not shown any more: its computer is not, or it moved.
    var removed: ((TelegramWorld.Chat) -> Void)?
    /// A chat is gone from its computer.
    var gone: ((TelegramWorld.Chat) -> Void)?
    /// The files Telegram holds of a computer that was removed, by the names
    /// it keeps their bytes under.
    var forgotten: ((Set<String>) -> Void)?
    /// An agent is working in a chat (true) or has stopped.
    var working: ((TelegramWorld.Chat, Bool) -> Void)?
    /// A chat's title, or whether it is pinned, changed on the computer.
    var retitled: ((TelegramWorld.Chat) -> Void)?
    var repinned: ((TelegramWorld.Chat) -> Void)?
    /// A chat is on the screen, in the row it was opened from.
    var seen: ((TelegramWorld.Chat, Row) -> Void)?
    /// The rows whose unread chats are others now.
    var recounted: ((Set<Row>) -> Void)?
    /// A row is new or has another name (joined), or is gone (left).
    var joined: ((Project) -> Void)?
    var left: ((Project) -> Void)?
    /// More of the reply being streamed in a chat is here.
    var streamed: ((TelegramWorld.Chat, Int64) -> Void)?
    /// The streamed reply with this id is over.
    var streamEnded: ((TelegramWorld.Chat, Int64) -> Void)?
    /// A computer's own lists are here, for the first time in this run.
    var listed: (() -> Void)?
    /// A connected computer said who it is, or which computers are linked to it.
    var introduced: ((TelegramWorld, Wire.ServerIdentity) -> Void)?
    var linked: ((TelegramWorld, [ComputerList.Machine]) -> Void)?
    /// A computer answers at this address.
    var reached: ((TelegramWorld, String) -> Void)?
    /// A computer itself says that it does not accept the phone any more.
    var refused: ((TelegramWorld, String) -> Void)?
    /// The computer with this id proved that it gave the phone its credential.
    var proved: ((String) -> Void)?
    /// The computer proved its device key.
    var bound: ((String, String) -> Void)?
    /// The newest card of the computer with this key names these ways to it. It answers at the last one now.
    var moved: ((String, [String], String?) -> Void)?
    /// A computer of the person's list gave the phone a credential, at this address.
    var letIn: ((Computer, String, String) -> Void)?
    /// The person said whether a computer is one of their own (nil: it is to be asked), or removed the device with this key.
    var owned: ((String, Bool?) -> Void)?
    var dropped: ((String) -> Void)?
    /// The person is asked something about their devices.
    var asks: ((DeviceQuestion) -> Void)?
    /// What Telegram's screens say about the computers changed (`marks`).
    var remarked: (([Mark]) -> Void)?

    /// What is on top of the lists, and what is muted.
    var arrangement = TelegramArrangement.kept()

    private(set) var worlds: [TelegramWorld] = []
    private(set) var computerNames: [String: String] = [:]
    private(set) lazy var devices = MyDevices(catalogue: self)
    private(set) var projects: [Project] = []
    /// The tabs over the projects, as Telegram knows them.
    private var shownTabs: [Tab] = []
    private(set) var queue: DispatchQueue!
    private var observers = Set<AnyCancellable>()
    private var ready = false
    private var adding = false
    /// `remark` is to say what changed.
    var remarking = false
    var remarkedAt: TimeInterval = 0
    private var waiting: [() -> Void] = []
    private var formatterAsked = false

    /// The one computer whose settings are shown without asking which.
    var only: TelegramWorld? {
        return self.worlds.count == 1 ? self.worlds[0] : nil
    }

    init() {
        TelegramFiles.divide(among: self.identity.computers)
    }

    // MARK: Which computers

    /// Follows the phone's computers and the ways to them.
    func start(queue: DispatchQueue) {
        self.queue = queue
        self.introduced = { world, server in
            let id = world.computer.id
            DispatchQueue.main.async {
                ComputerStore.shared.learn(id, server)
            }
        }
        self.linked = { world, machines in
            let id = world.computer.id
            DispatchQueue.main.async {
                ComputerStore.shared.link(through: id, machines)
            }
        }
        self.reached = { world, address in
            let id = world.computer.id
            DispatchQueue.main.async {
                ComputerStore.shared.reached(id, at: address)
            }
        }
        self.proved = { id in
            DispatchQueue.main.async {
                ComputerStore.shared.proved(id)
            }
        }
        self.bound = { id, key in
            DispatchQueue.main.async {
                ComputerStore.shared.learn(id, key: key)
            }
        }
        self.moved = { key, ways, address in
            DispatchQueue.main.async {
                ComputerStore.shared.move(key, to: ways, answering: address)
            }
        }
        self.letIn = { computer, token, address in
            DispatchQueue.main.async {
                ComputerStore.shared.join(computer, token: token, at: address)
            }
        }
        self.owned = { id, mine in
            DispatchQueue.main.async {
                ComputerStore.shared.own(id, mine)
            }
        }
        self.dropped = { key in
            DispatchQueue.main.async {
                ComputerStore.shared.forget(key: key)
            }
        }
        self.refused = { [weak self] world, token in
            guard let self else {
                return
            }
            let (id, name) = (world.computer.id, self.name(of: world))
            DispatchQueue.main.async {
                // Pairing may already have replaced the credential.
                let store = ComputerStore.shared
                guard let computer = store.list.computers.first(where: { $0.id == id }),
                      !computer.isLinked, store.credential(for: id) == token else { return }
                let lost = store.list.gone(with: id, refused: true)
                let text: String
                if computer.passages.isEmpty {
                    text = (AppLanguage.isChinese ? "\(name) 不再接受这台手机，请重新配对。" : "\(name) no longer accepts this phone. Pair again.")
                        + Self.lost(with: [id], lost)
                } else if store.list.hasConflictingKeys(computer.host) {
                    text = (AppLanguage.isChinese ? "\(name) 已撤销直连配对。多台电脑的主机 ID 相同，已暂停中转。" : "\(name) ended the direct pairing. Access through another computer is paused because multiple computers share the same host ID.")
                        + Self.lost(with: [], lost)
                } else {
                    text = (AppLanguage.isChinese ? "\(name) 已撤销直连配对，仍可经其他电脑访问。" : "\(name) ended the direct pairing. It is still available through another computer.")
                        + Self.lost(with: [], lost)
                }
                let isSaid = store.refuse(id, saying: text)
                self.queue.async {
                    if !isSaid {
                        self.tell(text)
                    }
                }
            }
        }
        DispatchQueue.main.async {
            let store = ComputerStore.shared
            store.$list
                .sink { [weak self] list in
                    let shown = list.computers.map { Shown(computer: $0, routes: list.routes(of: $0, credential: { store.credential(for: $0) }), last: store.lastAddress(of: $0.id)) }
                    self?.queue.async {
                        self?.show(shown)
                    }
                }
                .store(in: &self.observers)
            store.woke
                .sink { [weak self] in
                    self?.queue.async {
                        self?.worlds.forEach { $0.connection.wake() }
                        self?.devices.wake()
                        // A time said in words may be another day's by now.
                        self?.remark()
                    }
                }
                .store(in: &self.observers)
        }
    }

    /// A computer of the phone, the ways to it, and where it answered last.
    struct Shown {
        let computer: Computer
        let routes: [ComputerRoute]
        let last: String?
    }

    /// Exactly these are the phone's computers from now on.
    func show(_ shown: [Shown]) {
        // Telegram is answered, and told of the tabs, once every computer's
        // part is here.
        self.adding = true
        self.computerNames = Self.displayNames(shown.map(\.computer))
        for world in self.worlds where !shown.contains(where: { $0.computer.id == world.computer.id }) {
            let removedId = world.computer.id
            let droppedDraftKeys = self.draftTurnChoices.filter { $0.value.computerId == removedId }.map(\.key)
            world.end()
            self.worlds.removeAll(where: { $0 === world })
            self.draftTurnChoices = self.draftTurnChoices.filter { $0.value.computerId != removedId }
            self.agentsChanged()
            self.projectsChanged()
            for key in droppedDraftKeys {
                if let openRow = self.openedRows[key] {
                    self.refreshDraftGlance(for: openRow)
                } else {
                    TelegramGlance.sayDraft(key, nil)
                }
            }
            for row in self.openedRows.values {
                self.refreshDraftGlance(for: row)
            }
        }
        TelegramKept.drop(except: Set(shown.map(\.computer.id)))
        for item in shown {
            let world = self.worlds.first(where: { $0.computer.id == item.computer.id }) ?? self.add(item.computer)
            if world.computer != item.computer {
                world.computer = item.computer
                // It may have another name now.
                self.projectsChanged()
                if self.worlds.count > 1 {
                    self.agentsChanged()
                }
            }
        }
        self.adding = false
        // One that has given no lists yet has its tab too.
        self.tabsChanged()
        self.connectionChanged()
        if shown.isEmpty || self.worlds.contains(where: \.built) {
            self.becomeReady()
        }
        for item in shown {
            if let world = self.worlds.first(where: { $0.computer.id == item.computer.id }), !world.isDemo {
                world.connection.follow(item.routes, last: item.last)
            }
        }
        self.devices.computersChanged()
    }

    /// The app is read in another language now. A connection names it when it
    /// is opened: each that was opened, or is being opened, is told.
    func languageChanged() {
        for world in self.worlds where !world.isDemo {
            world.connection.send(["action": "client_language", "language": AppLanguage.name])
        }
        self.remark()
    }

    /// A computer's state, with what the phone kept of it.
    @discardableResult
    func add(_ computer: Computer) -> TelegramWorld {
        let world = TelegramWorld(computer: computer, catalogue: self)
        self.worlds.append(world)
        if !self.adding {
            self.computerNames = Self.displayNames(self.worlds.map(\.computer))
        }
        world.start()
        return world
    }

    /// A computer opened its connection or lost it.
    func connectionChanged() {
        let isReachable = self.worlds.isEmpty || self.worlds.contains(where: { $0.isHere })
        if isReachable != self.isReachable {
            self.isReachable = isReachable
            self.reachable?(isReachable)
        }
        self.remark()
    }

    /// The app is not in front any more, and may be ended without another
    /// word: what the next run goes on from is written when this is over.
    /// Without its numbers a message Telegram has would get another one, and
    /// without its page a new reply could pass for the last one.
    func rest() {
        self.worlds.forEach { $0.rest() }
        self.identity.finish()
    }

    /// What waits until Telegram has read the chat list: before that it
    /// takes no updates. Nil from then on.
    private var untold: [String]? = []

    func chatListRead() {
        let untold = self.untold ?? []
        self.untold = nil
        untold.forEach(self.tell)
    }

    /// Says something once, as the alert a datacenter can have Telegram show.
    func tell(_ text: String) {
        guard self.untold == nil else {
            self.untold?.append(text)
            return
        }
        self.changed?(.updates(.init(updates: [.updateServiceNotification(.init(flags: 1, inboxDate: nil, type: "OPENPROGRAM_NOTICE", message: text, media: .messageMediaEmpty, entities: []))], users: [], chats: [], date: Int32(Date().timeIntervalSince1970), seq: 0)))
    }

    // MARK: The first answer

    /// Runs once there are lists to answer from, those kept or a
    /// computer's own; at once when no computer is paired.
    func whenReady(_ block: @escaping () -> Void) {
        if self.ready {
            block()
        } else {
            self.waiting.append(block)
        }
    }

    func becomeReady() {
        if self.adding {
            return
        }
        if !self.worlds.isEmpty && !self.formatterAsked {
            // The first answers wait for Telegram's Markdown converter, so a
            // reply is never sent once plain and once formatted.
            self.formatterAsked = true
            TelegramRich.whenAvailable(on: self.queue) { [weak self] in
                self?.becomeReady()
            }
            return
        }
        if !self.ready {
            self.ready = true
            self.shownTabs = self.tabs
        }
        let waiting = self.waiting
        self.waiting = []
        for block in waiting {
            block()
        }
    }

    // MARK: The rows

    /// What each computer lists, and the forum each of its projects is in.
    private var listings: [String: [(id: String, sameAs: String?)]] = [:]
    private var forums: [String: [String: Int64]] = [:]

    /// The forums of a computer's projects. Projects of different computers
    /// with the same `same_as` are one row; a name says nothing, and within
    /// one computer a second project with the same text stays by itself.
    ///
    /// The computers whose projects are now in another forum list theirs
    /// again; no other does.
    func forums(of world: TelegramWorld, _ listed: [(id: String, sameAs: String?)]) -> [String: Int64] {
        self.listings[world.computer.id] = listed
        var rows: [[(computer: String, project: String)]] = []
        var byText: [String: Int] = [:]
        for computer in self.worlds.map(\.computer.id) {
            for project in self.listings[computer] ?? [] {
                if let text = project.sameAs, !text.isEmpty {
                    if let row = byText[text], !rows[row].contains(where: { $0.computer == computer }) {
                        rows[row].append((computer, project.id))
                        continue
                    }
                    if byText[text] == nil {
                        byText[text] = rows.count
                    }
                }
                rows.append([(computer, project.id)])
            }
        }
        let channels = self.identity.channels(of: rows.map { $0.map { TelegramIdentity.name($0.computer, $0.project) } })
        var forums: [String: [String: Int64]] = [:]
        for (row, channel) in zip(rows, channels) {
            for part in row {
                forums[part.computer, default: [:]][part.project] = channel
            }
        }
        let before = self.forums
        self.forums = forums
        for other in self.worlds where other !== world && other.built && forums[other.computer.id] != before[other.computer.id] {
            self.queue.async { [weak other] in
                other?.rebuild()
            }
        }
        return forums[world.computer.id] ?? [:]
    }

    /// This phone's custom name changed: re-sign its device card and notify connected computers.
    func phoneRenamed() {
        self.devices.phoneNameChanged()
    }

    /// A computer's projects changed: the rows they are in follow.
    func projectsChanged() {
        var rows: [Project] = []
        for world in self.worlds {
            for project in world.projects {
                let part = Part(world: world, project: project)
                if let row = rows.firstIndex(where: { $0.channel == project.channel }) {
                    rows[row].parts.append(part)
                } else {
                    rows.append(Project(channel: project.channel, parts: [part]))
                }
            }
        }
        for (row, title) in zip(rows.indices, self.titles(of: rows)) {
            rows[row].name = title
        }
        let held = self.projects
        self.projects = rows
        self.remark()
        guard self.ready else {
            // Telegram is given them when it asks: none of it is news.
            return
        }
        for project in held where !rows.contains(where: { $0.channel == project.channel }) {
            self.left?(project)
        }
        for project in rows where held.first(where: { $0.channel == project.channel })?.name != project.name {
            self.joined?(project)
        }
        self.tabsChanged()
    }

    /// Telegram reads the tabs again where they are others than it has.
    func tabsChanged() {
        guard self.ready, !self.adding else {
            return
        }
        let held = self.shownTabs
        self.shownTabs = self.tabs
        if self.shownTabs != held {
            self.changed?(.updates(.init(updates: [.updateDialogFilters], users: [], chats: [], date: Int32(Date().timeIntervalSince1970), seq: 0)))
        }
    }

    /// The state of a computer is no longer one of them.
    func ended(_ world: TelegramWorld) {
        self.listings[world.computer.id] = nil
        self.forums[world.computer.id] = nil
    }

    func project(channel: Int64) -> Project? {
        return self.projects.first(where: { $0.channel == channel })
    }

    // MARK: The chats

    /// Newest first with the pinned ones on top, whichever computer they are on.
    static func ordered(_ chats: [TelegramWorld.Chat]) -> [TelegramWorld.Chat] {
        return chats.sorted(by: { a, b in
            if a.pinned != b.pinned {
                return a.pinned
            }
            if a.updated != b.updated {
                return a.updated > b.updated
            }
            return a.id < b.id
        })
    }

    /// The rows Telegram is to be told the unread chats of: once for all
    /// that changes together, as when many chats are read at a time.
    private var uncounted: Set<Row> = []

    func recount(_ rows: [Row]) {
        let isAsked = !self.uncounted.isEmpty
        self.uncounted.formUnion(rows)
        guard !isAsked, !self.uncounted.isEmpty else {
            return
        }
        self.queue.async { [weak self] in
            guard let self else {
                return
            }
            let rows = self.uncounted
            self.uncounted = []
            self.recounted?(rows)
            // The tabs count by computer.
            self.remark()
        }
    }

    func chats(of project: Project) -> [TelegramWorld.Chat] {
        return Self.ordered(self.worlds.flatMap { $0.chats.values.filter { $0.channel == project.channel } })
    }

    func chats(with agent: TelegramWorld.Agent) -> [TelegramWorld.Chat] {
        return Self.ordered(self.worlds.flatMap { world in
            world.chats.values.filter { $0.direct != 0 && world.agent($0.agent)?.user == agent.user }
        })
    }

    /// The second the oldest chat of each forum was begun, until chats come or go.
    private var oldest: [Int64: Int32]?
    /// How many chats each forum has, until chats come or go.
    private var counts: [Int64: Int32]?

    func chatsChanged() {
        self.oldest = nil
        self.counts = nil
    }

    func count(in channel: Int64) -> Int32 {
        let counts = self.counts ?? Dictionary(self.worlds.lazy.flatMap(\.chats.values).map { ($0.channel, 1) }, uniquingKeysWith: +)
        self.counts = counts
        return counts[channel] ?? 0
    }

    func begun(_ channel: Int64) -> Int32? {
        let oldest = self.oldest ?? Dictionary(self.worlds.lazy.flatMap(\.chats.values).map { ($0.channel, $0.created) }, uniquingKeysWith: min)
        self.oldest = oldest
        return oldest[channel]
    }

    /// The chat called `name` in the numbers.
    private func chat(named name: String) -> TelegramWorld.Chat? {
        for world in self.worlds where name.hasPrefix(world.computer.id + "/") {
            return world.chats[String(name.dropFirst(world.computer.id.count + 1))]
        }
        return nil
    }

    /// The chat a message of a forum lies in.
    func chat(channel: Int64, message id: Int32) -> TelegramWorld.Chat? {
        return self.identity.spot(in: channel, id: id).flatMap { self.chat(named: $0.chat) }.flatMap { $0.channel == channel ? $0 : nil }
    }

    func chat(channel: Int64, topic: Int32) -> TelegramWorld.Chat? {
        return self.chat(channel: channel, message: topic).flatMap { $0.topic == topic ? $0 : nil }
    }

    /// The chat a message of the chats with agents lies in.
    func chat(directMessage id: Int32) -> TelegramWorld.Chat? {
        return self.identity.spot(in: TelegramIdentity.account, id: id).flatMap { self.chat(named: $0.chat) }
    }

    func chat(direct topic: Int32) -> TelegramWorld.Chat? {
        return self.chat(directMessage: topic).flatMap { $0.direct == topic ? $0 : nil }
    }

    /// The second the newest message of any chat stands at.
    var newest: Int32 {
        return self.worlds.lazy.flatMap(\.chats.values).map(\.updated).max() ?? 0
    }

    /// The highest number Telegram has where a chat's messages are counted
    /// with those of others: a new message comes after it.
    func highest(beside chat: TelegramWorld.Chat, _ side: TelegramWorld.Side) -> Int32 {
        let agent = chat.world.agent(chat.agent)?.user
        var highest: Int32 = 0
        for world in self.worlds {
            for other in world.chats.values {
                guard side == .forum ? other.channel == chat.channel : other.direct != 0 && (agent == nil || world.agent(other.agent)?.user == agent) else {
                    continue
                }
                highest = max(highest, other[keyPath: side.told].keys.max() ?? (other.total != nil ? world.top(of: other, side) : 0))
            }
        }
        return highest
    }

    /// The messages of the chats that went while the app was closed, by
    /// where they are counted. Telegram still holds what it was given of
    /// these chats, and a forum's sequence did not move for them.
    func takeGone() -> [(space: Int64, ids: [Int32])] {
        return self.worlds.flatMap { $0.takeGone() }
    }

    // MARK: The agents

    /// One of each: the built-in agents are the same on every computer. Those
    /// people made have the computer's name where two have the same one.
    var agents: [TelegramWorld.Agent] {
        if self.worlds.count == 1 {
            return self.worlds[0].agents
        }
        var agents: [TelegramWorld.Agent] = []
        var computers: [String] = []
        for world in self.worlds {
            for agent in world.agents where !agents.contains(where: { $0.user == agent.user }) {
                agents.append(agent)
                computers.append(self.name(of: world))
            }
        }
        let times = Dictionary(agents.map { ($0.name.lowercased(), 1) }, uniquingKeysWith: +)
        for index in agents.indices where times[agents[index].name.lowercased()] ?? 0 > 1 {
            agents[index].name += " · " + computers[index]
        }
        return agents
    }

    /// The agents a project's chats can be with.
    func agents(in project: Project) -> [TelegramWorld.Agent] {
        return self.agents.filter { agent in project.parts.contains(where: { $0.world.agent(user: agent.user) != nil }) }
    }

    func agent(user: Int64) -> TelegramWorld.Agent? {
        return self.worlds.lazy.compactMap { $0.agent(user: user) }.first
    }

    func agentsChanged() {
        let all = self.agents
        TelegramAgentSnapshots.update(all)
        if self.ready && !all.isEmpty {
            let nowSec = Int32(Date().timeIntervalSince1970)
            let statusUpdates: [Api.Update] = all.map { agent in
                return .updateUserStatus(.init(userId: agent.user, status: .userStatusEmpty))
            }
            self.changed?(.updates(.init(updates: statusUpdates, users: self.users, chats: [], date: nowSec, seq: 0)))
        }
        self.remark()
    }

    /// The lists of a computer are here for the first time. A Telegram that
    /// has read its own before knows the agents by name alone: the row of
    /// each that has chats is told by its number.
    func agentsJoined(_ world: TelegramWorld) {
        if self.ready {
            self.recount(Set(world.chats.values.compactMap { world.place($0, .agent) == nil ? nil : world.agent($0.agent)?.user }).map { .agent($0) })
        }
    }

    // MARK: Where a new chat runs

    /// By the row it is begun in (a forum, or the chat with an agent): the
    /// computer the person wrote on last, or chose.
    private(set) var chosen: [String: String] = TelegramCatalogue.keptChoices()
    /// Pending turn choices made on a New Chat tab before the first message creates the chat.
    private var draftTurnChoices: [String: (computerId: String, choices: [TelegramChoice])] = [:]
    /// What a row the person has open goes by meanwhile. It does not change
    /// by itself, also not as computers fall asleep and wake up.
    private var opened: [String: String] = [:]
    private var openedRows: [String: Row] = [:]

    private static var choicesFile: URL? {
        return FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first?.appendingPathComponent("telegram-choices.json")
    }

    private static func keptChoices() -> [String: String] {
        return self.choicesFile.flatMap { try? Data(contentsOf: $0) }.flatMap { try? JSONDecoder().decode([String: String].self, from: $0) } ?? [:]
    }

    /// Where a chat begun with `named` can run.
    func homes(of named: Row) -> [Part] {
        switch named {
        case let .forum(channel):
            return self.project(channel: channel)?.parts ?? []
        case let .agent(user):
            return self.worlds.compactMap { world in
                world.agent(user: user) == nil ? nil : world.defaultProject.map { Part(world: world, project: $0) }
            }
        }
    }

    /// Where the next chat begun with `named` runs: the computer the person
    /// wrote on last there, otherwise the connected one with the newest chat.
    func home(of named: Row) -> Part? {
        let homes = self.homes(of: named)
        if homes.count < 2 {
            return homes.first
        }
        if let id = self.chosen[named.key] ?? self.opened[named.key], let home = homes.first(where: { $0.world.computer.id == id }) {
            return home
        }
        func newest(_ part: Part) -> Int32 {
            return part.world.chats.values.lazy.filter { chat in
                switch named {
                case let .forum(channel):
                    return chat.channel == channel
                case let .agent(user):
                    return chat.direct != 0 && part.world.agent(chat.agent)?.user == user
                }
            }.map(\.updated).max() ?? 0
        }
        let here = homes.filter(\.world.isHere)
        return (here.isEmpty ? homes : here).map { (part: $0, newest: newest($0)) }.max(by: { $0.newest < $1.newest })?.part
    }

    /// The person chose a computer for the next chat, or wrote in one of its chats.
    func choose(_ computer: String, for named: Row) {
        guard self.homes(of: named).count > 1, self.chosen[named.key] != computer else {
            return
        }
        self.chosen[named.key] = computer
        if self.draftTurnChoices[named.key]?.computerId != computer {
            self.draftTurnChoices.removeValue(forKey: named.key)
        }
        if let url = Self.choicesFile, let data = try? JSONEncoder().encode(self.chosen) {
            try? FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
            try? data.write(to: url, options: .atomic)
        }
        self.ensureDraftSettings(for: named)
        self.remark()
    }

    // MARK: New-chat draft turn choices

    func draftChoices(for row: Row) -> [TelegramChoice] {
        guard let home = self.home(of: row),
              let held = self.draftTurnChoices[row.key],
              held.computerId == home.world.computer.id else {
            return []
        }
        return held.choices
    }

    func draftState(for row: Row) -> (world: TelegramWorld, settings: TelegramWorld.Chat.ChatSettings, agentId: String)? {
        guard let home = self.home(of: row) else {
            return nil
        }
        var agent = ""
        if case let .agent(user) = row {
            agent = home.world.agent(user: user)?.id ?? ""
        }
        let choices = self.draftChoices(for: row)
        let effective = TelegramChoice.Settings.apply(choices, to: home.world.defaultSettings, agent: &agent)
        return (home.world, effective, agent)
    }

    func chooseDraft(_ choice: TelegramChoice, for row: Row) {
        guard let home = self.home(of: row) else {
            return
        }
        let computerId = home.world.computer.id
        var choices = self.draftChoices(for: row)
        choices.removeAll { $0.kind == choice.kind }
        choices.append(choice)
        self.draftTurnChoices[row.key] = (computerId: computerId, choices: choices)
        self.refreshDraftGlance(for: row)
    }

    func takeDraftChoices(for row: Row, on computerId: String) -> [TelegramChoice] {
        guard let held = self.draftTurnChoices.removeValue(forKey: row.key) else {
            return []
        }
        self.refreshDraftGlance(for: row)
        return held.computerId == computerId ? held.choices : []
    }

    func refreshDraftGlance(for row: Row) {
        if let state = self.draftState(for: row) {
            TelegramGlance.sayDraft(row.key, state.settings)
        } else {
            TelegramGlance.sayDraft(row.key, nil)
        }
    }

    func hasOpenDraft(for world: TelegramWorld) -> Bool {
        return self.openedRows.values.contains { self.home(of: $0)?.world === world }
    }

    func refreshDraftGlances(for world: TelegramWorld) {
        var rows = Set(self.openedRows.values)
        for project in self.projects {
            rows.insert(.forum(project.channel))
        }
        for agent in self.agents {
            rows.insert(.agent(agent.user))
        }
        for row in rows where self.home(of: row)?.world === world {
            self.refreshDraftGlance(for: row)
        }
    }

    func ensureDraftSettings(for row: Row) {
        self.refreshDraftGlance(for: row)
        guard let home = self.home(of: row) else {
            return
        }
        home.world.readDefaultSettings { [weak self] in
            self?.refreshDraftGlance(for: row)
        }
    }

    /// The person opened a row or a chat of it, or left it.
    func shown(_ named: Row, chat: TelegramWorld.Chat?, _ visible: Bool) {
        if let chat {
            chat.world.onScreen(chat, visible)
        }
        if chat != nil || !visible {
            // Those of a whole row are on the screen as long as it is.
            self.worlds.forEach { $0.leaveOthers() }
        }
        if visible {
            if let chat {
                self.seen?(chat, named)
                if !chat.local && chat.settings.model.isEmpty && chat.world.isHere {
                    chat.world.readSettings(of: chat, changed: {})
                }
            }
            chat?.world.connection.wanted()
            if chat == nil {
                self.openedRows[named.key] = named
                if self.opened[named.key] == nil, let home = self.home(of: named) {
                    self.opened[named.key] = home.world.computer.id
                    home.world.connection.wanted()
                }
                self.ensureDraftSettings(for: named)
            }
        } else {
            self.opened[named.key] = nil
            self.openedRows[named.key] = nil
            chat?.world.leftChat()
        }
    }

    // MARK: Update sequences

    /// Where an update sequence begins that nothing is kept of: past any
    /// earlier run's.
    private static let firstPts: Int32 = Int32(Date().timeIntervalSince1970 - 1_750_000_000)
    /// The account's goes on past where the last run left it, so Telegram
    /// reads the chat list again as the app opens.
    private let points = TelegramPoints(advancing: TelegramIdentity.account, from: TelegramCatalogue.firstPts)
    /// What was pushed in a sequence after the point `from`.
    private struct Log {
        var from: Int32
        var entries: [(pts: Int32, edited: Int32?, update: Api.Update)] = []
    }

    private var logs: [Int64: Log] = [:]
    private static let logLimit = 400

    /// The account's own update sequence: what changes in the chats with agents.
    /// It is kept as the forums' are, under no forum's number.
    var currentPts: Int32 {
        return self.pts(channel: TelegramIdentity.account)
    }

    /// Where a forum's update sequence stands.
    func pts(channel: Int64) -> Int32 {
        if let pts = self.points[channel] {
            return pts
        }
        self.points[channel] = Self.firstPts
        return Self.firstPts
    }

    /// The next point of a forum's update sequence.
    func nextPts(channel: Int64) -> Int32 {
        let next = self.pts(channel: channel) + 1
        self.points[channel] = next
        return next
    }

    /// Keeps an update a forum was sent, for a Telegram that asks what it
    /// missed. `edited` names the message it is in place of: of a reply that
    /// goes on only the last one stays, since each has all of it.
    func record(_ update: Api.Update, channel: Int64, pts: Int32, edited: Int32? = nil) {
        if let edited, let before = self.logs[channel]?.entries.lastIndex(where: { $0.edited == edited }) {
            self.logs[channel]?.entries.remove(at: before)
        }
        self.logs[channel, default: Log(from: pts - 1)].entries.append((pts, edited, update))
        if let first = self.logs[channel]?.entries.first, self.logs[channel]!.entries.count > Self.logLimit {
            self.logs[channel]?.entries.removeFirst()
            self.logs[channel]?.from = first.pts
        }
    }

    /// The phone is short of memory: what is not on the screen goes, and what
    /// can be made or read again.
    func free() {
        if self.opened.isEmpty {
            self.worlds.forEach { $0.leaveOthers() }
        }
        self.worlds.forEach { $0.free() }
        self.logs = [:]
        TelegramRich.free()
    }

    /// A forum's updates after `pts`; nil when they reach back before what is
    /// kept, or when Telegram stands further than the sequence, as when the
    /// kept points were lost: it goes on past Telegram's, which skips what
    /// comes at a point it has passed.
    func updates(channel: Int64, after pts: Int32) -> [Api.Update]? {
        if pts > self.pts(channel: channel) {
            self.points[channel] = pts + 1
            self.logs[channel] = nil
            return nil
        }
        if pts == self.pts(channel: channel) {
            return []
        }
        guard let log = self.logs[channel], log.from <= pts else {
            return nil
        }
        return log.entries.filter({ $0.pts > pts }).map(\.update)
    }
}

/// Where each update sequence stands. It is kept in a file, and a forum's goes
/// on from where the last run left it: Telegram, reading the chat list again,
/// keeps the topics of a forum that stands where it left it, and drops those
/// of one that moved without it.
///
/// A point is written before it is used: one Telegram has and the file has not
/// would be given a second time, and Telegram skips what comes at a point it
/// has passed. Each is a line at the end of a file, which is put together with
/// the file of all sequences now and then, and when the app starts.
final class TelegramPoints {
    private static var folder: URL? {
        return FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
    }

    private static let lineLimit = 4096

    private var held: [Int64: Int32] = [:]
    private var lines: FileHandle?
    private var written = 0

    /// `account` begins past where it stands, and not before `first`.
    init(advancing account: Int64, from first: Int32) {
        self.read()
        self.held[account] = max(first, (self.held[account] ?? 0) + 1)
        self.gather()
    }

    private func read() {
        guard let folder = Self.folder else {
            return
        }
        if let data = try? Data(contentsOf: folder.appendingPathComponent("telegram-points.json")), let kept = try? JSONDecoder().decode([String: Int32].self, from: data) {
            for (name, point) in kept {
                if let channel = Int64(name) {
                    self.held[channel] = point
                }
            }
        }
        if let data = try? Data(contentsOf: folder.appendingPathComponent("telegram-points.log")), let end = data.lastIndex(of: UInt8(ascii: "\n")) {
            // What stands behind the last line end was not used.
            for line in String(decoding: data[...end], as: UTF8.self).split(separator: "\n") {
                let parts = line.split(separator: " ")
                if parts.count == 2, let channel = Int64(parts[0]), let point = Int32(parts[1]) {
                    self.held[channel] = point
                }
            }
        }
    }

    subscript(channel: Int64) -> Int32? {
        get {
            return self.held[channel]
        }
        set {
            self.held[channel] = newValue
            guard let newValue else {
                return
            }
            if self.written >= Self.lineLimit {
                self.gather()
                return
            }
            try? self.lines?.write(contentsOf: Data("\(channel) \(newValue)\n".utf8))
            self.written += 1
        }
    }

    /// Writes all of them to one file and begins the lines anew.
    private func gather() {
        guard let folder = Self.folder else {
            return
        }
        try? FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        let lines = folder.appendingPathComponent("telegram-points.log")
        let kept = Dictionary(uniqueKeysWithValues: self.held.map { (String($0.key), $0.value) })
        do {
            try JSONEncoder().encode(kept).write(to: folder.appendingPathComponent("telegram-points.json"), options: .atomic)
            try Data().write(to: lines)
            self.written = 0
        } catch {
            // The lines still have what the file has not.
        }
        if !FileManager.default.fileExists(atPath: lines.path) {
            FileManager.default.createFile(atPath: lines.path, contents: nil)
        }
        try? self.lines?.close()
        self.lines = try? FileHandle(forWritingTo: lines)
        _ = try? self.lines?.seekToEnd()
    }
}

/// What the avatars of the agents are drawn from, for Telegram's screens:
/// they ask on their own threads, and before a computer has answered.
enum TelegramAgentSnapshots {
    struct Snapshot: Codable, Equatable {
        let id: String
        let about: String
        let alwaysOn: Bool
        let avatarKind: String?
        let avatarShape: String?
        /// Its peer colour (`TelegramWorld.Agent.color`).
        let avatarColor: String?
        let avatarFile: String?
    }

    private static let lock = NSLock()
    private static let key = "openprogram.agentSnapshots.v1"
    private static var held: [String: Snapshot]?

    static func snapshot(userId: Int64) -> Snapshot? {
        self.lock.lock()
        defer { self.lock.unlock() }
        if self.held == nil {
            self.held = UserDefaults.standard.data(forKey: self.key).flatMap { try? JSONDecoder().decode([String: Snapshot].self, from: $0) } ?? [:]
        }
        return self.held?[String(userId)]
    }

    static func update(_ agents: [TelegramWorld.Agent]) {
        var held: [String: Snapshot] = [:]
        for agent in agents {
            held[String(agent.user)] = Snapshot(id: agent.id, about: agent.about, alwaysOn: agent.alwaysOn, avatarKind: agent.avatarKind, avatarShape: agent.avatarShape, avatarColor: String(agent.color), avatarFile: agent.avatarFile)
        }
        self.lock.lock()
        self.held = held
        self.lock.unlock()
        if let data = try? JSONEncoder().encode(held) {
            UserDefaults.standard.set(data, forKey: self.key)
        }
    }
}
