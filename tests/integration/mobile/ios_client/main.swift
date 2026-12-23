import Foundation
import TelegramApi

// Runs the app's TelegramWorld and ComputerConnection against the server named
// on the command line, or with `--offline` against no server: then a frame of
// the computer is a command as well, and nothing happens between two commands.
// Reads one JSON command a line, writes one JSON event a line.

let queue = DispatchQueue(label: "ios-client")
var world: TelegramWorld! = TelegramWorld(persistentIdentity: false)

func say(_ event: [String: Any]) {
    let data = try! JSONSerialization.data(withJSONObject: event, options: .sortedKeys)
    FileHandle.standardOutput.write(data + Data("\n".utf8))
}

func target(_ origin: String, _ computer: String) -> ComputerConnection.Target {
    return ComputerConnection.Target(computer: Computer(id: computer, name: computer, addresses: [origin]), origin: origin, token: "test")
}

func files(_ command: [String: Any]) -> [TelegramUpload] {
    return ((command["files"] as? [[String: Any]]) ?? []).map { file in
        let data = (file["bytes"] as? Int).map { Data(count: $0) } ?? Data((file["content"] as! String).utf8)
        return TelegramUpload(name: file["name"] as! String, data: data, facts: TelegramFileFacts(size: Int64(data.count), type: "text/plain"))
    }
}

func run(_ command: [String: Any]) {
    let chat = (command["chat"] as? String).flatMap { world.chats[$0] }
    switch command["do"] as! String {
    case "frame":
        world.connection.inject(command["frame"] as! [String: Any])
    case "outgoing":
        say(["event": "outgoing", "chats": world.connection.outgoingChats])
    case "read":
        world.read(chat!) { say(["event": "read", "found": $0]) }
    case "create":
        say(["event": "created", "chat": world.create(in: world.projects[0], title: "New", untitled: true).id])
    case "send":
        let name = command["as"] as! String
        world.send(chat!, text: command["text"] as! String, files: files(command), random: (command["random"] as? NSNumber)?.int64Value ?? 0) { sent in
            say(["event": "sent", "as": name, "taken": sent != nil])
        }
    case "show more":
        world.showMore(chat!, turn: 0, row: 0, block: 0) { say(["event": "more", "refusal": $0 ?? ""]) }
    case "result":
        let block = chat!.turns[0]![0].blocks[0]
        say(["event": "result", "length": (block["result"] as! String).count, "shown": TelegramToolResult.shown(block), "partial": TelegramToolResult.isPartial(block)])
    case "stop":
        world.stop(chat!)
    case "answer":
        world.answerWait(chat!.waits.first { $0.id == command["wait"] as? String }!, in: chat!, answer: command["answer"]!, summary: "Approved")
    case "decline":
        world.declineWait(chat!.waits.first { $0.id == command["wait"] as? String }!, in: chat!, summary: "Declined")
    case "waits":
        say(["event": "waits", "waits": chat!.waits.map { ["id": $0.id, "summary": $0.resolvedSummary ?? "", "refusal": $0.refusal ?? ""] }])
    case "delete":
        world.delete(chat!)
    case "computer":
        world.connection.start(target: target(command["origin"] as! String, command["id"] as! String))
    case "let go":
        world = nil
    case "show":
        guard let chat else {
            say(["event": "chat", "gone": true])
            return
        }
        let turns = chat.turns.sorted { $0.key < $1.key }.map { turn in
            turn.value.map { ["role": $0.role, "text": $0.content, "files": $0.files.map(\.path)] as [String: Any] }
        }
        say(["event": "chat", "turns": turns, "waiting": chat.queuedSends.count, "draft": chat.draftText, "local": chat.local, "known": world.files.known.keys.sorted()])
    default:
        fatalError("unknown command")
    }
}

// A test does not wait for the app's own 15 and 10 seconds.
if let given = ProcessInfo.processInfo.environment["HEARTBEAT_SECONDS"].flatMap(Double.init) {
    ComputerConnection.heartbeat.interval = given
    ComputerConnection.heartbeat.limit = given
    ComputerConnection.heartbeat.addressChangeLimit = given
}
ComputerConnection.heartbeat.interval /= clockSpeed
ComputerConnection.heartbeat.limit /= clockSpeed
ComputerConnection.heartbeat.addressChangeLimit /= clockSpeed
ComputerConnection.heartbeat.slowestUpload *= clockSpeed
ComputerConnection.heartbeat.slowestLocalUpload *= clockSpeed
if let given = ProcessInfo.processInfo.environment["RESTART_HOLD_SECONDS"] {
    let seconds = given.split(separator: ",").map { Double($0)! }
    TelegramWorld.restartHold = (ask: seconds[0], limit: seconds[1])
}
world.changed = { updates in
    guard case let .updates(batch) = updates else { return }
    for update in batch.updates {
        if case let .updateServiceNotification(notice) = update {
            say(["event": "alert", "popup": notice.flags & 1 != 0, "text": notice.message])
        }
    }
}
world.reachable = { say(["event": "reachable", "open": $0]) }
if CommandLine.arguments[1] == "--offline" {
    // The commands run on this thread, which is never free for a timer.
    world.start(queue: .main)
    world.connection.announced?(Set(CommandLine.arguments.dropFirst(2)))
    for id in ["c", "d"] {
        let chat = TelegramWorld.Chat(id: id, title: id, preview: "", updated: 0, created: 0, pinned: false, unread: false, agent: "", project: "p")
        chat.total = 0
        world.chats[id] = chat
    }
    while let line = readLine() {
        run(try! JSONSerialization.jsonObject(with: Data(line.utf8)) as! [String: Any])
    }
    exit(0)
}
queue.async {
    world.start(queue: queue, target: target(CommandLine.arguments[1], "one"))
    world.whenReady { say(["event": "ready"]) }
}
DispatchQueue.global().async {
    while let line = readLine() {
        let command = try! JSONSerialization.jsonObject(with: Data(line.utf8)) as! [String: Any]
        queue.async { run(command) }
    }
    // The test is over, however it ended.
    exit(0)
}
dispatchMain()
