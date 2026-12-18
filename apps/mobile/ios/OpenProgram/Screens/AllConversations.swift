import AsyncDisplayKit
import Display
import SwiftUI
import UIKit

/// One list across direct pairings and the selected Worker's authorized remote connections.
final class AllConversations: ObservableObject {
    struct Key: Hashable {
        let computer: String
        let machine: String?
        let session: String
    }

    struct Conversation: Identifiable {
        let id: Key
        let title: String
        let device: String
        let harness: String
        let preview: String
        let updated: Int32
        let online: Bool
    }

    struct Message: Identifiable {
        let id: String
        let role: String
        let content: String
    }

    struct Transcript {
        let messages: [Message]
        let hasOlder: Bool
        let running: Bool
    }

    @Published private(set) var conversations: [Conversation] = []
    @Published private(set) var offline: [String] = []
    @Published private(set) var loading = false

    private let queue = TelegramServer.shared.queue
    private var cachedTranscript: (key: Key, chat: ObjectIdentifier, revision: UInt64, value: Transcript)?
    private var worlds: [String: TelegramWorld] = [:]  // accessed on queue
    private var targets: [String: ComputerConnection.Target] = [:]  // accessed on queue
    private var unreachable = Set<String>()  // accessed on queue
    private var federationOwner: String?  // accessed on queue
    private var generation = 0

    @MainActor
    func reload(refreshLists: Bool = true) async {
        generation += 1
        let started = generation
        loading = conversations.isEmpty
        let store = ComputerStore.shared
        let selected = store.currentID
        let paired = store.computers.filter { $0.id != Computer.demoID }
        let active = Set(paired.map(\.id))
        let stream = store.conversationTargets()
        queue.async { [weak self] in
            guard let self else { return }
            let previousOwner = self.federationOwner
            self.federationOwner = selected
            for id in Array(self.worlds.keys)
            where !active.contains(id) || (id == selected) != (id == previousOwner) {
                self.worlds.removeValue(forKey: id)?.connection.stop()
                self.targets.removeValue(forKey: id)
            }
            for world in self.worlds.values {
                world.catalogueChanged = { [weak self] in
                    self?.publish(paired: paired, selected: selected, generation: started)
                }
            }
        }
        var reached = Set<String>()
        for await target in stream {
            guard started == generation, !Task.isCancelled else { return }
            let id = target.computer.id
            reached.insert(id)
            queue.async { [weak self] in
                guard let self else { return }
                self.unreachable.remove(id)
                if self.targets[id] == target {
                    if refreshLists { self.worlds[id]?.relist() }
                    return
                }
                self.worlds.removeValue(forKey: id)?.connection.stop()
                let world = TelegramWorld(persistentIdentity: false)
                world.catalogueChanged = { [weak self] in
                    self?.publish(paired: paired, selected: selected, generation: started)
                }
                self.worlds[id] = world
                self.targets[id] = target
                // Other direct connections supply only their local rows.
                // Follow unpaired devices through the selected Worker's catalogue.
                world.start(queue: self.queue, target: target, localOnly: id != selected)
            }
        }
        guard started == generation, !Task.isCancelled else { return }
        let missing = active.subtracting(reached)
        queue.async { [weak self] in
            guard let self else { return }
            self.unreachable = missing
            self.publish(paired: paired, selected: selected, generation: started, endLoading: true)
        }
    }

    private func publish(paired: [Computer], selected: String?, generation: Int, endLoading: Bool = false) {
        var rows: [Key: Conversation] = [:]
        var unavailable: [String] = []
        for computer in paired {
            guard let world = worlds[computer.id] else {
                unavailable.append(computer.displayName)
                continue
            }
            guard world.built || !world.isConnected else { continue }
            let online = world.isConnected && !unreachable.contains(computer.id)
            if !online { unavailable.append(computer.displayName) }
            for chat in world.chats.values where !chat.local {
                // Project machines describe command execution, not conversation ownership.
                let machine = chat.machineID
                if machine != nil && computer.id != selected { continue }
                let key = Key(computer: computer.id, machine: machine, session: chat.id)
                let source = machine.flatMap { world.catalogueMachines[$0] }
                if let source, paired.contains(where: { direct in
                    direct.id != computer.id && !source.origins.isDisjoint(with: direct.addresses)
                        && !unreachable.contains(direct.id) && worlds[direct.id]?.isConnected == true
                        && worlds[direct.id]?.chats[chat.id] != nil
                }) { continue }
                let device = source?.name ?? machine ?? computer.displayName
                rows[key] = Conversation(id: key, title: chat.title, device: device, harness: chat.settings.harness,
                                         preview: chat.preview, updated: chat.updated, online: online)
            }
        }
        let snapshots = rows.values.sorted {
            if $0.updated != $1.updated { return $0.updated > $1.updated }
            if $0.id.computer != $1.id.computer { return $0.id.computer < $1.id.computer }
            if $0.id.machine != $1.id.machine { return ($0.id.machine ?? "") < ($1.id.machine ?? "") }
            return $0.id.session < $1.id.session
        }
        let offline = unavailable
        DispatchQueue.main.async { [weak self] in
            guard let self, self.generation == generation else { return }
            self.conversations = snapshots
            self.offline = offline
            if endLoading { self.loading = false }
        }
    }

    @MainActor
    func stop() {
        generation += 1
        queue.async { [self] in
            for world in worlds.values { world.connection.stop() }
            cachedTranscript = nil
            worlds.removeAll()
            targets.removeAll()
        }
    }

    func transcript(_ key: Key, older: Bool = false, refresh: Bool = false) async -> Transcript? {
        await withCheckedContinuation { continuation in
            queue.async { [self] in
                guard !unreachable.contains(key.computer), let world = worlds[key.computer], world.isConnected,
                      let chat = world.chats[key.session],
                      chat.machineID == key.machine else {
                    continuation.resume(returning: nil)
                    return
                }
                let snapshot: (Bool) -> Void = { loaded in
                    guard loaded else { continuation.resume(returning: nil); return }
                    if let cached = self.cachedTranscript, cached.key == key, cached.chat == ObjectIdentifier(chat),
                       cached.revision == chat.transcriptRevision, cached.value.running == (chat.execution != nil) {
                        continuation.resume(returning: cached.value)
                        return
                    }
                    let messages = chat.turns.keys.sorted().flatMap { turn in
                        (chat.turns[turn] ?? []).enumerated().compactMap { index, row -> Message? in
                            guard !row.content.isEmpty else { return nil }
                            return Message(id: "\(turn):\(index):\(row.id)", role: row.role, content: row.content)
                        }
                    }
                    let value = Transcript(messages: messages, hasOlder: (chat.turns.keys.min() ?? 0) > 0,
                                           running: chat.execution != nil)
                    self.cachedTranscript = (key, ObjectIdentifier(chat), chat.transcriptRevision, value)
                    continuation.resume(returning: value)
                }
                if older, let first = chat.turns.keys.min(), first > 0 {
                    world.read(chat, backTo: first - 1, completion: snapshot)
                } else {
                    if refresh && chat.total != nil { world.refresh(chat, checkSource: true) }
                    world.read(chat, completion: snapshot)
                }
            }
        }
    }

    func stopReply(in key: Key) {
        queue.async { [self] in
            guard !unreachable.contains(key.computer), let world = worlds[key.computer], world.isConnected,
                  let chat = world.chats[key.session],
                  chat.machineID == key.machine else { return }
            world.stop(chat)
        }
    }

    func send(_ text: String, to key: Key) async -> Bool {
        await withCheckedContinuation { continuation in
            queue.async { [self] in
                guard !unreachable.contains(key.computer), let world = worlds[key.computer], world.isConnected,
                      let chat = world.chats[key.session],
                      chat.machineID == key.machine else {
                    continuation.resume(returning: false)
                    return
                }
                world.send(chat, text: text) { continuation.resume(returning: $0 != nil) }
            }
        }
    }
}

@MainActor
struct AllConversationsView: View {
    private struct Pairings: Equatable {
        let current: String?
        let computers: [Computer]
    }

    @StateObject private var feed = AllConversations()
    @ObservedObject private var computers = ComputerStore.shared

    var body: some View {
        NavigationStack {
            List {
                ForEach(feed.conversations) { row in
                    NavigationLink {
                        AllConversationDetail(row: row, feed: feed)
                    } label: {
                        VStack(alignment: .leading, spacing: 4) {
                            Text(row.title)
                            Text(row.device + (row.harness.isEmpty ? "" : " · " + row.harness))
                                .font(.caption)
                                .foregroundStyle(.secondary)
                            if !row.preview.isEmpty {
                                Text(row.preview).font(.footnote).foregroundStyle(.secondary).lineLimit(1)
                            }
                        }
                    }
                    .disabled(!row.online)
                }
                if !feed.offline.isEmpty {
                    Section("Offline computers") { Text(feed.offline.joined(separator: ", ")) }
                }
            }
            .overlay {
                if feed.conversations.isEmpty && feed.loading { ProgressView() }
            }
            .navigationTitle("All conversations")
            .refreshable { await feed.reload() }
            .task(id: Pairings(current: computers.currentID, computers: computers.computers)) {
                await feed.reload()
                while !Task.isCancelled {
                    try? await Task.sleep(for: .seconds(20))
                    guard !Task.isCancelled else { return }
                    await feed.reload(refreshLists: false)
                }
            }
        }
        .onDisappear { feed.stop() }
    }
}

@MainActor
private struct AllConversationDetail: View {
    let row: AllConversations.Conversation
    let feed: AllConversations
    @State private var messages: [AllConversations.Message] = []
    @State private var hasOlder = false
    @State private var draft = ""
    @State private var sending = false
    @State private var unavailable = false
    @State private var running = false

    var body: some View {
        List {
            if hasOlder { Button("Load earlier messages") { Task { await load(older: true) } } }
            if unavailable { Text("Conversation unavailable").foregroundStyle(.secondary) }
            ForEach(messages) { message in
                VStack(alignment: .leading, spacing: 4) {
                    Text(message.role == "user" ? String(localized: "You") : row.harness.isEmpty ? row.device : row.harness)
                        .font(.caption).foregroundStyle(.secondary)
                    Text(message.content).textSelection(.enabled)
                }
            }
        }
        .defaultScrollAnchor(.bottom)
        .navigationTitle(row.title)
        .refreshable { await load(refresh: true) }
        .safeAreaInset(edge: .bottom) {
            HStack {
                TextField("Message", text: $draft, axis: .vertical).lineLimit(1...4)
                if running {
                    Button("Stop") { feed.stopReply(in: row.id) }
                }
                Button("Send") {
                    let text = draft
                    sending = true
                    Task {
                        let accepted = await feed.send(text, to: row.id)
                        if accepted && draft == text { draft = "" }
                        unavailable = !accepted
                        sending = false
                        if accepted { await load() }
                    }
                }
                .disabled(sending || unavailable || draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            }
            .padding()
            .background(.regularMaterial)
        }
        .task {
            await load(refresh: true)
            while !Task.isCancelled {
                await load()
                try? await Task.sleep(for: .seconds(1))
            }
        }
    }

    private func load(older: Bool = false, refresh: Bool = false) async {
        if let snapshot = await feed.transcript(row.id, older: older, refresh: refresh) {
            messages = snapshot.messages
            hasOlder = snapshot.hasOlder
            running = snapshot.running
            unavailable = false
        } else {
            unavailable = true
        }
    }
}

/// Hosts the combined feed in the app's main tab bar. The existing Chats
/// and Agents tabs still provide the full Telegram-backed conversation UI.
final class AllConversationsController: ViewController {
    private let hosted = UIHostingController(rootView: AllConversationsView())

    init() {
        super.init(navigationBarPresentationData: nil)
        let zh = Locale.preferredLanguages.first?.hasPrefix("zh") == true
        self.tabBarItem.title = zh ? "全部会话" : "All conversations"
        self.tabBarItem.image = UIImage(systemName: "rectangle.stack")
        self.tabBarItem.selectedImage = UIImage(systemName: "rectangle.stack.fill")
    }

    required init(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    override func loadDisplayNode() {
        let node = ASDisplayNode()
        self.displayNode = node
        self.addChild(self.hosted)
        node.view.addSubview(self.hosted.view)
        self.hosted.didMove(toParent: self)
        self.displayNodeDidLoad()
    }

    override func containerLayoutUpdated(_ layout: ContainerViewLayout, transition: ContainedViewLayoutTransition) {
        super.containerLayoutUpdated(layout, transition: transition)
        let frame = CGRect(
            origin: CGPoint(x: 0, y: layout.statusBarHeight ?? 0),
            size: CGSize(width: layout.size.width,
                         height: max(0, layout.size.height - (layout.statusBarHeight ?? 0) - layout.intrinsicInsets.bottom))
        )
        transition.updateFrame(view: self.hosted.view, frame: frame)
    }
}
