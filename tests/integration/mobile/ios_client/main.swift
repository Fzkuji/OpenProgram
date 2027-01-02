import Foundation
import TelegramApi

// Runs the app's TelegramCatalogue, with the states of the computers in it,
// against the server named on the command line, or with `--offline` against no
// server: then a frame of a computer is a command as well, and nothing happens
// between two commands.
// Reads one JSON command a line, writes one JSON event a line.

let queue = DispatchQueue(label: "ios-client")
// As the app does before anything else: it drops Telegram's database when the
// numbers in it stand for nothing any more.
TelegramIdentity.renew(rootPath: NSHomeDirectory() + "/telegram-data")
let server = TelegramServer(queue: CommandLine.arguments[1] == "--offline" ? .main : queue)
let catalogue = server.catalogue
/// How often the server was told that a chat may differ, by computer.
var told: [String: Int] = [:]
/// The chats that were looked at since "pushed" was asked last.
var touched: Set<String> = []

/// How often Telegram was told to read the tabs over the projects again.
var tabsAgain = 0

/// What the person is asked about their devices.
var question: DeviceQuestion?

func say(_ event: [String: Any]) {
    let data = try! JSONSerialization.data(withJSONObject: event, options: .sortedKeys)
    FileHandle.standardOutput.write(data + Data("\n".utf8))
}

func computer(_ id: String, at origin: String) -> Computer {
    return Computer(id: id, name: id, addresses: [origin])
}

func files(_ command: [String: Any]) -> [TelegramUpload] {
    return ((command["files"] as? [[String: Any]]) ?? []).map { file in
        let data = (file["bytes"] as? Int).map { Data(count: $0) } ?? (file["base64"] as? String).flatMap { Data(base64Encoded: $0) } ?? Data((file["content"] as! String).utf8)
        let mime = (file["media_type"] as? String) ?? "text/plain"
        var facts = TelegramFileFacts(size: Int64(data.count), type: mime)
        if let seconds = file["seconds"] as? Int {
            facts.seconds = Int32(seconds)
        }
        if file["voice"] as? Bool == true {
            facts.waveform = Data([1, 2, 3])
        }
        return TelegramUpload(name: file["name"] as! String, data: data, facts: facts)
    }
}

/// The formats a message box gives beside its text: [kind, offset, length, value].
func entities(_ command: [String: Any]) -> [Api.MessageEntity] {
    return ((command["entities"] as? [[Any]]) ?? []).map { given in
        let (offset, length) = (Int32(given[1] as! Int), Int32(given[2] as! Int))
        let value = given.count > 3 ? given[3] as! String : ""
        switch given[0] as! String {
        case "bold": return .messageEntityBold(.init(offset: offset, length: length))
        case "italic": return .messageEntityItalic(.init(offset: offset, length: length))
        case "strike": return .messageEntityStrike(.init(offset: offset, length: length))
        case "code": return .messageEntityCode(.init(offset: offset, length: length))
        case "pre": return .messageEntityPre(.init(offset: offset, length: length, language: value))
        case "link": return .messageEntityTextUrl(.init(offset: offset, length: length, url: value))
        case "quote": return .messageEntityBlockquote(.init(flags: 0, offset: offset, length: length))
        case "url": return .messageEntityUrl(.init(offset: offset, length: length))
        default: return .messageEntityBotCommand(.init(offset: offset, length: length))
        }
    }
}

/// A message as Telegram's screens send it: into the topic of `chat`, or beside every topic.
func write(_ command: [String: Any], in world: TelegramWorld, _ chat: TelegramWorld.Chat?) {
    let channel = chat?.channel ?? world.projects[0].channel
    var arguments: [String: Any] = [
        "peer": Api.InputPeer.inputPeerChannel(.init(channelId: channel)), "message": command["text"] as! String,
        "random_id": (command["random"] as? NSNumber)?.int64Value ?? Int64.random(in: 1 ... Int64.max), "entities": entities(command),
    ]
    if let chat {
        // The message answered, by its number or by its words. `from`: the project's channel, when it is answered in another chat.
        let answered = (command["answers"] as? Int).map { Int32($0) } ?? (command["to"] as? String).map { said($0, in: chat) }
        let from = (command["from"] as? Int).map { Api.InputPeer.inputPeerChannel(.init(channelId: Int64($0))) }
        arguments["reply_to"] = Api.InputReplyTo.inputReplyToMessage(.init(
            replyToMsgId: answered ?? chat.topic, topMsgId: answered == nil ? nil : chat.topic, replyToPeerId: from, quoteText: command["quote"] as? String))
    }
    arguments["schedule_date"] = (command["at"] as? Int).map { Int32($0) }
    arguments["rich_message"] = command["rich"]
    let name = command["as"] as? String ?? ""
    let reply: TelegramServer.Reply = { say(["event": "written", "as": name, "error": refusal($0)]) }
    if command["files"] == nil {
        return server.call("messages.sendMessage", arguments, reply)
    }
    // As `registerMedia` does once it has the files.
    let request = TelegramRequest(name: "messages.sendMedia", arguments: Dictionary(uniqueKeysWithValues: arguments.map { (TelegramRequest.key($0.key), $0.value) }))
    server.deliver(request, text: request.written, files: files(command), randoms: [request.int64("random_id")], reply: reply)
}

func turnChoice(_ kind: String, _ value: Any) -> TelegramChoice {
    let parts = value as? [String] ?? []
    switch kind {
    case "model": return .model(provider: parts[0], id: parts[1], efforts: Array(parts.dropFirst(2)))
    case "harness":
        if let arr = value as? [String], !arr.isEmpty {
            return .harness(id: arr[0], provider: arr.count > 1 ? arr[1] : "", model: arr.count > 2 ? arr[2] : "", efforts: Array(arr.dropFirst(3)))
        }
        return .harness(id: value as! String, provider: "", model: "", efforts: [])
    case "agent": return .agent(value as! String)
    case "effort": return .effort(value as! String)
    case "permission": return .permission(value as! String)
    case "web": return .webSearch(value as! Bool)
    case "fast": return .fast(value as! Bool)
    case "sandbox": return .sandbox(value as! Bool)
    default: return .unattended(value as! Bool)
    }
}

/// What the screen of a chat's settings shows. `after`: what was done.
func saySettings(_ chat: TelegramWorld.Chat, after: String) {
    let settings = chat.settings
    say(["event": "settings", "after": after, "pending": !chat.choosing.isEmpty, "model": [settings.provider, settings.model], "harness": settings.harness, "agent": chat.agent,
         "effort": settings.thinkingEffort, "permission": settings.permissionMode, "web": settings.webSearch, "fast": settings.fastMode,
         "sandbox": settings.sandboxEnabled, "unattended": settings.unattended])
}

/// The list of computers alone, as the pairing answers and the computers change it.
var list = ComputerList()

func change(_ command: [String: Any]) {
    let id = command["id"] as! String
    let host = command["host"] as? String
    var changed = ComputerList.Change()
    switch command["change"] as! String {
    case "pair":
        _ = list.pair(Computer(id: id, name: command["name"] as? String ?? id, addresses: command["addresses"] as! [String], host: host))
    case "learn":
        changed = list.learn(id, host: host, name: nil, system: nil, version: "1", key: command["key"] as? String)
    case "link":
        changed = list.link(through: id, (command["machines"] as! [[String: String]]).map {
            ComputerList.Machine(id: $0["id"]!, name: $0["name"]!, host: $0["host"], system: nil)
        })
    case "remove":
        changed = list.remove(id)
    default:
        changed = list.refuse(id)
    }
    // As kept and read again by the next run.
    let kept = try! JSONDecoder().decode([Computer].self, from: JSONEncoder().encode(list.computers))
    say(["event": "list", "gone": changed.gone, "moved": changed.moved.map { [$0.from, $0.to] } ?? [], "computers": kept.map { computer in
        ["id": computer.id, "name": computer.name, "routes": list.routes(of: computer, credential: { $0 }).map { [$0.base, $0.token] }] as [String: Any]
    }])
}

func call(_ command: [String: Any], _ chat: TelegramWorld.Chat?) {
    let name = command["name"] as! String
    func peer(_ key: String) -> Api.InputPeer {
        let id = Int64(key.dropFirst())!
        return key.hasPrefix("p") ? .inputPeerChannel(.init(channelId: id)) : .inputPeerUser(.init(userId: id))
    }
    // The row the chat is opened from: its project's, or its agent's.
    let isDirect = command["side"] as? String == "agent"
    var arguments = (command["with"] as? [String: Any]) ?? [:]
    for (key, number) in arguments {
        if let number = number as? NSNumber {
            arguments[key] = number.int32Value
        }
    }
    if let chat {
        arguments["peer"] = isDirect ? Api.InputPeer.inputPeerUser(.init(userId: chat.world.agent(chat.agent)!.user)) : .inputPeerChannel(.init(channelId: chat.channel))
        arguments["channel"] = arguments["peer"]
        arguments[command["topic"] as? String ?? "msg_id"] = isDirect ? chat.direct : chat.topic
    } else if let row = command["row"] as? String {
        arguments["peer"] = peer(row)
    }
    if name == "messages.markDialogUnread" {
        arguments["peer"] = Api.InputDialogPeer.inputDialogPeer(.init(peer: arguments["peer"] as! Api.InputPeer))
    }
    if let rows = command["rows"] as? [String] {
        arguments["order"] = rows.map { Api.InputDialogPeer.inputDialogPeer(.init(peer: peer($0))) }
    }
    if let topics = command["topics"] as? [NSNumber] {
        arguments["order"] = topics.map(\.int32Value)
    }
    if let until = command["mute until"] as? NSNumber {
        let peer = arguments["peer"] as! Api.InputPeer
        arguments["peer"] = chat.map { Api.InputNotifyPeer.inputNotifyForumTopic(.init(peer: peer, topMsgId: isDirect ? $0.direct : $0.topic)) } ?? .inputNotifyPeer(.init(peer: peer))
        arguments["settings"] = Api.InputPeerNotifySettings.inputPeerNotifySettings(.init(flags: bits(2), showPreviews: nil, muteUntil: until.int32Value, sound: command["silent"] == nil ? nil : .notificationSoundNone))
    }
    server.call(name, arguments) { answer in
        var event: [String: Any] = ["event": "answer", "to": name]
        switch answer {
        case let .error(_, text):
            event["error"] = text
        case let .value(found):
            if case let .messages(all) = found as? Api.messages.Messages {
                event["found"] = all.messages.compactMap { message -> [String: Any]? in
                    switch message {
                    case let .message(data):
                        return ["id": data.id, "text": data.message, "out": data.flags & bits(1) != 0]
                    case let .messageService(data):
                        return ["id": data.id, "text": "", "out": false]
                    }
                }
            }
        }
        say(event)
    }
}

/// The lists as Telegram is given them: what is on top, unread and muted.
func lists() -> [String: Any] {
    func row(_ dialog: Api.Dialog, _ name: String, _ top: Api.Message?) -> [String: Any] {
        guard case let .dialog(data) = dialog, case let .peerNotifySettings(sound) = data.notifySettings else {
            fatalError("no row")
        }
        var line: [String: Any] = ["name": name, "unread": data.unreadCount, "pinned": data.flags & bits(2) != 0, "muted": sound.muteUntil ?? 0]
        if case .notificationSoundNone = sound.iosSound {
            line["silent"] = true
        }
        if case let .message(message) = top {
            line["text"] = message.message
            line["out"] = message.flags & bits(1) != 0
        }
        return line
    }
    func projects(_ all: [TelegramCatalogue.Project]) -> [[String: Any]] {
        return all.map { row(catalogue.dialog($0).dialog, $0.name, catalogue.dialog($0).top) }
    }
    func agents(_ all: [TelegramWorld.Agent]) -> [[String: Any]] {
        return all.map { row(catalogue.dialog($0).dialog, "a\($0.user)", catalogue.dialog($0).top) }
    }
    return ["event": "lists", "projects": projects(catalogue.projects), "agents": agents(catalogue.agents),
            "pinned projects": catalogue.pinnedProjects.map(\.name), "pinned agents": catalogue.pinnedAgents.map { "a\($0.user)" }]
}

func peer(_ chat: TelegramWorld.Chat) -> Api.InputPeer {
    return .inputPeerChannel(.init(channelId: chat.channel))
}

/// The number of the message of the chat that says this.
func said(_ text: String, in chat: TelegramWorld.Chat) -> Int32 {
    return chat.world.messages(of: chat, .forum).first { entry in
        guard case let .message(data) = entry.message else { return false }
        return data.message == text
    }!.id
}

func refusal(_ answer: TelegramAnswer) -> String {
    guard case let .error(_, text) = answer else { return "" }
    return text
}

func buttons(_ message: Api.Message.Data) -> [(title: String, payload: Data)] {
    guard case let .replyInlineMarkup(markup) = message.replyMarkup else { return [] }
    return markup.rows.flatMap { row -> [(title: String, payload: Data)] in
        guard case let .keyboardInlineButtonRow(row) = row else { return [] }
        return row.buttons.compactMap { button in
            guard case let .keyboardInlineButton(data) = button, case let .inlineButtonTypeCallback(callback) = data.type else { return nil }
            return (data.text, callback.data.data)
        }
    }
}

private var savedButton: [String: Any] = [:]

func run(_ command: [String: Any]) {
    switch command["do"] as! String {
    case "list":
        return change(command)
    case "list rename":
        let id = command["id"] as! String
        let changed = list.rename(id, to: command["name"] as? String)
        let kept = try! JSONDecoder().decode([Computer].self, from: JSONEncoder().encode(list.computers))
        let updated = kept.first(where: { $0.id == id })?.displayName ?? ""
        return say(["event": "list rename", "changed": changed, "updated": updated, "computers": kept.map {
            ["id": $0.id, "name": $0.name, "displayName": $0.displayName, "customName": $0.customName ?? ""] as [String: Any]
        }])
    case "rename phone":
        let name = command["name"] as! String
        _ = ThisPhone.setName(name)
        catalogue.phoneRenamed()
        return say(["event": "renamed phone", "name": ThisPhone.name, "default": ThisPhone.defaultName, "custom": ThisPhone.customName ?? ""])
    case "rename computer":
        let id = command["id"] as! String
        let name = command["name"] as! String
        DispatchQueue.main.async {
            let updated = ComputerStore.shared.rename(id, to: name) ?? ""
            queue.async {
                say(["event": "renamed computer", "id": id, "name": updated])
            }
        }
        return
    case "gone with":
        return say(["event": "gone with", "ids": list.gone(with: command["id"] as! String, refused: command["refused"] as? Bool == true)])
    case "pairing link":
        do {
            let link = try PairingLink(command["text"] as! String)
            say(["event": "pairing link", "addresses": link.addresses, "code": link.code, "question": link.question(list.computers),
                 "unreachable": PairingError.unreachable(link.addresses).localizedDescription])
        } catch {
            say(["event": "pairing link", "refusal": error.localizedDescription])
        }
        return
    case "revoke":
        let route = ComputerRoute(base: command["at"] as! String, token: ProcessInfo.processInfo.environment["CREDENTIAL"]!, through: nil)
        let devices = command["devices"] as! [String]
        Task { say(["event": "revoked", "done": await ComputerReach.revoke(devices, at: [route])]) }
        return
    case "sequence":
        // The account's: taken forward by so many points, then asked for what came after one.
        for _ in 0 ..< (command["steps"] as? Int ?? 0) {
            _ = catalogue.nextPts(channel: TelegramIdentity.account)
        }
        let missed = (command["after"] as? Int).map { catalogue.updates(channel: TelegramIdentity.account, after: Int32($0))?.count ?? -1 }
        return say(["event": "sequence", "at": catalogue.currentPts, "missed": missed ?? 0])
    case "decoded":
        return say(["event": "decoded", "all": JSONDecoder.all])
    case "finished":
        let text = command["text"] as! String
        return say(["event": "finished", "text": String(decoding: text.utf8.prefix(TelegramPassage.finished(text)), as: UTF8.self)])
    case "quotes":
        let read = TelegramQuotes.read(command["text"] as! String)
        return say(["event": "quotes", "text": read.text, "quotes": read.quotes.map { (read.text as NSString).substring(with: $0) },
                    "again": TelegramWritten.markdown(read.text, read.quotes.map { .messageEntityBlockquote(.init(flags: 0, offset: Int32($0.location), length: Int32($0.length))) })])
    case "pauses":
        return say(["event": "pauses", "seconds": ComputerConnection.Retry().pauses, "wait": TelegramWorld.waitLimit])
    default:
        break
    }
    let named = command["on"] as? String
    guard let world = catalogue.worlds.first(where: { named == nil || $0.computer.id == named }) else {
        say(["event": "no computer"])
        return
    }
    let chat = (command["chat"] as? String).flatMap { world.chats[$0] }
    switch command["do"] as! String {
    case "frame":
        world.connection.inject(command["frame"] as! [String: Any])
    case "readBranch":
        chat!.branch = command["branch"] as? String
    case "permission frames":
        say(["event": "permission frames", "frames": world.connection.outgoingPermissions])
    case "offline connection":
        let open = command["open"] as! Bool
        world.connection.connected?(open)
        if open { world.connection.announced?(["repeat_send", "machine_passage"]) }
    case "outgoing":
        say(["event": "outgoing", "chats": world.connection.outgoingChats])
    case "read":
        world.read(chat!, command["direct"] as? Bool == true ? .agent : .forum) { say(["event": "read", "found": $0]) }
    case "create":
        say(["event": "created", "chat": world.create(in: world.projects[0], title: "New", untitled: true, message: (command["random"] as? NSNumber)?.int64Value ?? 0).id])
    case "send":
        let name = command["as"] as! String
        world.send(chat!, text: command["text"] as! String, files: files(command), random: (command["random"] as? NSNumber)?.int64Value ?? 0) { sent in
            say(["event": "sent", "as": name, "taken": sent != nil, "messages": sent?.ids.count ?? 0])
        }
    case "write":
        write(command, in: world, chat)
    case "set":
        let kind = command["kind"] as! String
        world.choose(turnChoice(kind, command["value"]!), for: chat!) { saySettings(chat!, after: kind) }
    case "read settings":
        world.readSettings(of: chat!) { saySettings(chat!, after: "read") }
    case "settings":
        saySettings(chat!, after: "")
    case "models":
        world.readModels(for: chat!) { models, complete in
            say(["event": "models", "complete": complete, "models": models.map(\.key), "efforts": Dictionary(uniqueKeysWithValues: models.map { ($0.key, $0.efforts) })])
        }
    case "worktree":
        let worktree = TelegramGlance.settings(in: chat!.channel, topic: chat!.topic)?.worktree
        say(["event": "worktree", "worktree": worktree.map { [$0.name, $0.path, $0.branch, $0.repository] } ?? []])
    case "permission modes":
        let (current, harness) = (command["current"] as! String, command["harness"] as! String)
        say(["event": "permission modes", "shown": TelegramPermissionModes.name(of: current, harness: harness, zh: false),
             "names": TelegramPermissionModes.offered(current: current, harness: harness, zh: false).map(\.name)])
    case "efforts":
        world.readEfforts(of: chat!) { say(["event": "efforts", "levels": $0 ?? ["unknown"]]) }
    case "begin topic":
        server.call("messages.createForumTopic", [
            "peer": Api.InputPeer.inputPeerChannel(.init(channelId: world.projects[0].channel)), "title": command["title"] as! String,
            "flags": Int32(1 << 4), "random_id": Int64(1),
        ]) { _ in say(["event": "topic", "titles": world.chats.values.filter(\.local).map(\.title)]) }
    case "upload":
        // Parts of one file, of so many bytes each.
        let kept = (command["parts"] as! [Int]).enumerated().map { part, bytes in
            catalogue.uploads.keep(part: Int32(part), of: 1, Data(count: bytes), exceeded: { catalogue.tell("exceeded") })
        }
        say(["event": "uploaded", "kept": kept])
    case "shown messages":
        say(["event": "shown messages", "messages": world.messages(of: chat!, .forum).map { ["id": $0.id, "text": $0.text] as [String: Any] }])
    case "show more":
        world.showMore(chat!, turn: 0, row: 0, block: 0, part: TelegramToolResult.Part(rawValue: command["part"] as? String ?? "result")!) { say(["event": "more", "refusal": $0 ?? ""]) }
    case "result":
        let block = chat!.turns[0]![0].blocks[0]
        say(["event": "result", "length": (block["result"] as! String).count, "shown": TelegramToolResult.shown(block), "input": TelegramToolResult.shown(block, .input), "partial": TelegramToolResult.isPartial(block)])
    case "computer settings":
        world.settings { rows in
            say(["event": "computer settings", "rows": (rows ?? []).map { row in
                ["key": row.key, "group": row.group, "label": row.label, "kind": "\(row.kind)", "shown": row.shown, "explanation": row.explanation,
                 "negative": row.allowsNegative, "question": row.question("Mac") != nil] as [String: Any]
            }])
        }
    case "change setting":
        let setting = ComputerSetting(["key": command["key"] as! String, "widget": "number"])!
        world.change(setting, to: command["value"]!) { change in
            switch change {
            case let .saved(value, note):
                say(["event": "setting", "result": "saved", "kept": setting.with(value).value, "note": note ?? ""])
            case let .refused(reason):
                say(["event": "setting", "result": "refused", "reason": reason])
            case .unanswered:
                say(["event": "setting", "result": "unanswered"])
            }
        }
    case "stop":
        world.stop(chat!)
    case "answer":
        world.answerWait(chat!.waits.first { $0.id == command["wait"] as? String }!, in: chat!, answer: command["answer"]!, summary: "Approved")
    case "plain":
        say(["event": "plain", "plain": ComputerReach.isPlain(command["address"] as! String)])
    case "decide":
        // What the person says about the files of the folder that were shown last.
        FolderTrustAlert.answer!(command["body"] as! [String: Any]) { next in
            say(["event": "decided", "state": next?["state"] ?? "", "files": (next?["pending"] as? [Any])?.count ?? -1])
        }
    case "note":
        DeclineNoteAlert.decline!(command["text"] as! String)
    case "wait frames":
        say(["event": "wait frames", "frames": world.connection.waitFrames, "load": world.connection.loadId ?? ""])
    case "press saved":
        var request = savedButton
        if let payload = command["payload"] as? String { request["data"] = Data(payload.utf8) }
        if command["wrong"] as? Bool == true { request["msg_id"] = chat!.topic }
        server.call("messages.getBotCallbackAnswer", request) { _ in say(["event": "pressed"]) }
    case "press":
        // A button under a message of the chat, by its title.
        let title = command["button"] as! String
        let direct = command["direct"] as? Bool == true
        for entry in world.messages(of: chat!, direct ? .agent : .forum) {
            if case let .message(data) = entry.message, let payload = buttons(data).first(where: { $0.title == title })?.payload {
                if command["save"] as? Bool == true {
                    let source = direct ? Api.InputPeer.inputPeerUser(.init(userId: world.agent(chat!.agent)!.user)) : peer(chat!)
                    savedButton = ["peer": source, "msg_id": entry.id, "data": payload]
                    return say(["event": "saved button"])
                }
                return server.call("messages.getBotCallbackAnswer", ["peer": peer(chat!), "msg_id": entry.id, "data": payload]) { answer in
                    if case let .value(told) = answer, case let .botCallbackAnswer(data)? = told as? Api.messages.BotCallbackAnswer {
                        say(["event": "pressed", "message": data.message ?? ""])
                    }
                }
            }
        }
        say(["event": "no button"])
    case "agent":
        // The button under the call that began a sub-agent.
        let entry = world.messages(of: chat!, .forum).last!
        server.call("messages.getBotCallbackAnswer", ["peer": peer(chat!), "msg_id": entry.id, "data": Data("ops:\(command["agent"] as! String)".utf8)]) { answer in
            if case let .value(told) = answer, case let .botCallbackAnswer(data)? = told as? Api.messages.BotCallbackAnswer {
                say(["event": "pressed", "message": data.message ?? ""])
            }
        }
    case "agents":
        // What is shown of the sub-agents, each in the steps of the one that began it.
        func steps(_ blocks: [[String: Any]]) -> [Any] {
            return blocks.filter { $0["type"] as? String == "tool" }.map { block -> [String: Any] in
                let said = (block["conversation"] as? [[String: Any]])?.map { entry in
                    [entry["prompt"] as? String ?? entry["text"] as? String ?? "", steps(entry["blocks"] as? [[String: Any]] ?? [])] as [Any]
                }
                return ["tool": block["tool"] as? String ?? "", "agent": (block["agent"] as? [String: String])?["key"] ?? "", "said": said ?? "closed"]
            }
        }
        say(["event": "agents", "steps": chat!.turns[command["turn"] as? Int ?? 0]!.flatMap { steps($0.blocks) }, "mark": world.messages(of: chat!, .forum).last!.mark])
    case "edit":
        var arguments: [String: Any] = ["peer": peer(chat!), "id": said(command["of"] as! String, in: chat!), "message": command["text"]!]
        if command["file"] as? Bool == true {
            arguments["media"] = true
        }
        server.call("messages.editMessage", arguments) { say(["event": "edited", "refusal": refusal($0)]) }
    case "link":
        guard let link = TelegramFileLink(command["url"] as! String) else {
            return say(["event": "link", "found": "address"])
        }
        world.file(link, in: chat!) { found in
            switch found {
            case .notAFile:
                say(["event": "link", "found": "address", "path": link.path])
            case let .refused(text):
                say(["event": "link", "found": "refused", "text": text, "path": link.path])
            case let .file(name, data):
                say(["event": "link", "found": "file", "name": name, "content": String(decoding: data, as: UTF8.self), "path": link.path])
            }
        }
    case "decline":
        world.declineWait(chat!.waits.first { $0.id == command["wait"] as? String }!, in: chat!, summary: "Declined")
    case "waits":
        say(["event": "waits", "waits": chat!.waits.map { ["id": $0.id, "summary": $0.resolvedSummary ?? "", "refusal": $0.refusal ?? ""] }])
    case "wake":
        DispatchQueue.main.async { ComputerStore.shared.woke.send() }
    case "choose":
        catalogue.choose(world.computer.id, for: .forum(command["channel"] as! Int64))
    case "home":
        // Which computer the next chat of a forum runs on.
        say(["event": "home", "computer": catalogue.home(of: .forum(command["channel"] as! Int64))?.world.computer.id ?? ""])
    case "thought":
        // The language a thought can be translated into.
        say(["event": "thought", "into": TelegramRich.translation(of: command["text"] as! String)?.rawValue ?? ""])
    case "colour":
        // Of a chat's icon, in its project and with its agent.
        say(["event": "colour", "colours": [TelegramWorld.Side.forum, .agent].map { side -> Int32 in
            guard case let .forumTopic(topic) = world.topic(chat!, side) else {
                return 0
            }
            return topic.iconColor
        }])
    case "tabs":
        // The tabs over the projects, and how often Telegram was told to read them again.
        say(["event": "tabs", "again": tabsAgain, "tabs": catalogue.tabs.map { ["id": $0.id, "title": $0.title, "channels": $0.channels, "pinned": $0.pinned] as [String: Any] }])
    case "call":
        // A call of Telegram's screens about a row, or a chat of it.
        call(command, chat)
    case "marks":
        say(["event": "marks", "marks": catalogue.marks().map { mark in
            func texts(_ values: [Int32: String]) -> [String: String] {
                return Dictionary(uniqueKeysWithValues: values.map { (String($0.key), $0.value) })
            }
            return ["row": mark.row.key, "name": mark.name ?? "", "source": mark.source ?? "", "names": texts(mark.names), "subtitles": texts(mark.subtitles),
                    "new": mark.newLine?.text ?? "", "unread": mark.unread.sorted(),
                    "choices": mark.newLine?.choices.map(\.name) ?? [], "title": mark.newLine?.title ?? ""] as [String: Any]
        }])
    case "computers":
        DispatchQueue.main.async {
            let list = ComputerStore.shared.list.computers
            queue.async {
                say(["event": "computers", "states": catalogue.worlds.map { catalogue.state(of: $0) }, "computers": list.map { computer in
                    ["id": computer.id, "name": computer.name, "host": computer.host ?? "", "linked": computer.isLinked, "passages": computer.passages.count,
                     "key": computer.key ?? "", "mine": computer.mine.map { $0 as Any } ?? NSNull(), "addresses": computer.addresses] as [String: Any]
                }])
            }
        }
    case "signatures":
        // What is signed, and whose signature counts, in the fixture the computers are tested with too.
        let given = try! JSONSerialization.jsonObject(with: Data(contentsOf: URL(fileURLWithPath: command["file"] as! String))) as! [String: Any]
        let all = (given["signatures"] as! [[String: Any]]) + (given["refused"] as! [[String: Any]])
        let own = DeviceKey.key!
        say(["event": "signatures", "key": own,
             "bytes": all.map { DeviceKey.bytes($0["purpose"] as! String, $0["fields"] as! [String]).map(DeviceCredential.text) ?? "" },
             "right": all.map { DeviceKey.check($0["key"] as! String, $0["sig"] as! String, $0["purpose"] as! String, $0["fields"] as! [String]) },
             "own": DeviceKey.check(own, DeviceKey.sign("hello", "a", "b")!, "hello", ["a", "b"]),
             "numbers": (given["envelopes"] as! [[String: Any]]).map { DeviceEnvelope($0["envelope"])!.number },
             "cards": (given["envelopes"] as! [[String: Any]]).map { DeviceCard(DeviceEnvelope($0["envelope"])!).map { [$0.key, $0.name] + $0.ways } ?? [] }])
    case "paired":
        // The person scanned the computer's code.
        catalogue.devices.paired(command["id"] as! String)
    case "devices":
        // The Devices screen, beside the computers of the phone.
        say(["event": "devices", "names": TelegramGlance.devices.values.sorted(), "others": catalogue.devices.others.map { [$0.device.name, $0.state, $0.note] },
             "notes": catalogue.worlds.reduce(into: [String: String]()) { $0[$1.computer.id] = catalogue.devices.note(of: $1) }])
    case "say":
        let choice = question!.choices.first(where: { $0.title == command["choice"] as? String })!
        question = nil
        choice.run()
    case "remove device":
        // As the Devices screen does (TelegramComputers.swift).
        let hash = TelegramGlance.devices.first(where: { $0.value == command["name"] as? String })!.key
        let key = catalogue.devices.key(of: hash)!
        catalogue.devices.remove(key, lost: command["lost"] as? Bool ?? false)
        DispatchQueue.main.async { ComputerStore.shared.forget(key: key) }
    case "leave":
        say(["event": "left", "told": catalogue.devices.leave()])
    case "withdraw":
        world.withdraw(command["random"] as! Int64)
    case "reached":
        say(["event": "reached", "base": world.connection.target?.base ?? "", "open": world.connected])
    case "add":
        // A second computer, as if the phone showed several.
        catalogue.add(computer(command["id"] as! String, at: "http://127.0.0.1:9"))
    case "demo":
        // The demo beside the computer: its chats with what their tools were given, and its files.
        catalogue.add(computer(Computer.demoID, at: ""))
        let demo = catalogue.worlds.first(where: \.isDemo)!
        var files: [String: String] = [:]
        var sizes: [String: Int64] = [:]
        func look(_ path: String) {
            for node in demo.demoFileNodes(path: path) {
                if node.isDir, node.path.split(separator: "/").count < 4 {
                    look(node.path)
                } else if !node.isDir {
                    files[node.path] = demo.demoFileContent(path: node.path)
                    sizes[node.path] = node.size
                }
            }
        }
        look("")
        say(["event": "demo", "files": files, "sizes": sizes, "chats": demo.chats.values.map { chat in
            ["title": chat.title, "line": chat.preview, "rows": chat.turns.values.flatMap { $0 }.map { ["text": $0.content, "blocks": $0.blocks] as [String: Any] },
             "waits": chat.waits.flatMap { $0.content.parts.map(\.words) + $0.content.rows.flatMap { $0 }.map(\.title) }] as [String: Any]
        }])
    case "rows":
        say(["event": "rows", "rows": catalogue.projects.map { project in
            ["channel": project.channel, "name": project.name, "computers": project.parts.map(\.world.computer.id),
             "chats": catalogue.chats(of: project).map { ["id": $0.id, "computer": $0.world.computer.id, "topic": $0.topic, "direct": $0.direct] as [String: Any] }] as [String: Any]
        }])
    case "lists":
        say(lists())
    case "reach":
        // Telegram opens a chat at a message a search found.
        world.read(chat!) { _ in
            world.reach(chat!, .forum, Int32(command["id"] as! Int)) { id in
                say(["event": "reached message", "id": id, "text": world.messages(of: chat!, .forum).first(where: { $0.id == id })?.text ?? ""])
            }
        }
    case "stamp":
        // The number a message of the chat has, or is given now.
        let name = TelegramIdentity.name(world.computer.id, chat!.id)
        let row = TelegramIdentity.Spot.row(turn: command["turn"] as! Int, row: 0)
        say(["event": "stamp", "forum": catalogue.identity.stamp(in: chat!.channel, of: name, row, at: 0, after: 0),
             "agent": catalogue.identity.stamp(in: TelegramIdentity.account, of: name, row, at: 0, after: 0)])
    case "open":
        // The chat is on the screen.
        catalogue.shown(.forum(chat!.channel), chat: chat, true)
    case "close":
        catalogue.shown(.forum(chat!.channel), chat: chat, false)
    case "draft open":
        let channel = (command["channel"] as? NSNumber)?.int64Value ?? world.projects[0].channel
        catalogue.shown(.forum(channel), chat: nil, true)
        say(["event": "draft opened", "channel": channel])
    case "draft set":
        let channel = (command["channel"] as? NSNumber)?.int64Value ?? world.projects[0].channel
        let row = TelegramCatalogue.Row.forum(channel)
        let kind = command["kind"] as! String
        catalogue.chooseDraft(turnChoice(kind, command["value"]!), for: row)
        let state = catalogue.draftState(for: row)
        let glance = TelegramGlance.draftSettings(for: row.key)
        say(["event": "draft state", "model": [state?.settings.provider ?? "", state?.settings.model ?? ""],
             "harness": state?.settings.harness ?? "", "agent": state?.agentId ?? "",
             "effort": state?.settings.thinkingEffort ?? "", "permission": state?.settings.permissionMode ?? "",
             "web": state?.settings.webSearch ?? false, "fast": state?.settings.fastMode ?? false,
             "sandbox": state?.settings.sandboxEnabled ?? false,
             "glance": ["harness": glance?.harness ?? "", "provider": glance?.provider ?? "", "model": glance?.model ?? "",
                        "effort": glance?.effort ?? "", "permission": glance?.permission ?? ""]])
    case "draft state":
        let channel = (command["channel"] as? NSNumber)?.int64Value ?? world.projects[0].channel
        let row = TelegramCatalogue.Row.forum(channel)
        let state = catalogue.draftState(for: row)
        let glance = TelegramGlance.draftSettings(for: row.key)
        say(["event": "draft state", "model": [state?.settings.provider ?? "", state?.settings.model ?? ""],
             "harness": state?.settings.harness ?? "", "agent": state?.agentId ?? "",
             "effort": state?.settings.thinkingEffort ?? "", "permission": state?.settings.permissionMode ?? "",
             "web": state?.settings.webSearch ?? false, "fast": state?.settings.fastMode ?? false,
             "sandbox": state?.settings.sandboxEnabled ?? false,
             "glance": ["harness": glance?.harness ?? "", "provider": glance?.provider ?? "", "model": glance?.model ?? "",
                        "effort": glance?.effort ?? "", "permission": glance?.permission ?? ""]])
    case "draft efforts":
        let channel = (command["channel"] as? NSNumber)?.int64Value ?? world.projects[0].channel
        let row = TelegramCatalogue.Row.forum(channel)
        world.readEfforts(sessionId: nil, choices: catalogue.draftChoices(for: row)) { levels in
            say(["event": "draft efforts", "levels": levels ?? ["unknown"]])
        }
    case "mark read":
        world.markRead(chat!)
    case "free":
        catalogue.free()
    case "keep busy":
        // The server's queue is busy, and Telegram's screens ask what they show meanwhile.
        queue.async { Thread.sleep(forTimeInterval: command["seconds"] as! Double) }
        let (channel, topic) = (chat!.channel, chat!.topic)
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.05) {
            let began = DispatchTime.now()
            let settings = TelegramGlance.settings(in: channel, topic: topic)
            let homes = TelegramGlance.homes(of: channel)
            let waited = Double(DispatchTime.now().uptimeNanoseconds - began.uptimeNanoseconds) / 1e9
            say(["event": "glance", "waited": waited, "model": settings?.model ?? "", "project": homes != nil, "computers": TelegramGlance.computers.map(\.name)])
        }
    case "missed":
        // What a Telegram that stands at this point of the forum's updates is given; none: it is to read all again.
        let pts = catalogue.pts(channel: 1001)
        let missed = catalogue.updates(channel: 1001, after: Int32(command["after"] as? Int ?? 0))
        say(["event": "missed", "pts": pts, "count": missed.map { $0.count as Any } ?? NSNull()])
    case "pushed":
        // What Telegram was given since this was asked last, and what it cost.
        let cost: [String: Any] = ["formats": TelegramRich.formats, "touched": touched.sorted()]
        TelegramRich.formats = 0
        touched = []
        let gone = server.gone()
        let order = server.order()
        let ticks = server.ticks()
        let taken = server.taken()
        say(["event": "pushed", "gone": gone, "order": order, "ticks": ticks, "messages": taken.messages, "read": taken.read, "pinned": taken.pinned, "cost": cost])
    case "told":
        say(["event": "told", "times": told])
    case "forget":
        DispatchQueue.main.async { ComputerStore.shared.forget(command["id"] as! String) }
    case "delete":
        world.delete(chat!)
    case "archive":
        world.archive(chat!)
    case "archived chats":
        world.archivedChats(of: chat?.project ?? world.projects[0].id) { chats, refusal in
            say(["event": "archived chats", "titles": (chats ?? []).map(\.title), "refusal": refusal])
        }
    case "unarchive":
        world.unarchive(command["id"] as! String) { say(["event": "unarchived", "refusal": $0 ?? ""]) }
    case "menu":
        // What the computer can do with the message that says so, and the entry of it that is chosen.
        let row = world.messages(of: chat!, .forum).last(where: { $0.row?.content == command["of"] as? String })?.row
        let versions = world.versions(row, in: chat!)
        if command["regenerate"] as? Bool == true {
            world.regenerate(row!, in: chat!) { say(["event": "chosen", "refusal": $0 ?? ""]) }
        } else if command["previous"] as? Bool == true {
            world.show(version: versions!.previous!, in: chat!) { say(["event": "chosen", "refusal": $0 ?? ""]) }
        } else {
            say(["event": "menu", "regenerate": world.canRegenerate(row, in: chat!), "version": versions.map { [$0.index, $0.total] } ?? []])
        }
    case "folders":
        world.folders(in: command["path"] as! String) { say(["event": "folders", "path": $0?.path ?? "", "folders": $0?.folders ?? [], "refusal": $1]) }
    case "new project":
        world.createProject(in: command["path"] as! String) { say(["event": "new project", "refusal": $0 ?? ""]) }
    case "projects":
        say(["event": "projects", "names": world.projects.map(\.name)])
    case "rename":
        world.rename(chat!, title: command["title"] as! String)
    case "pin":
        world.pin(chat!, command["pinned"] as! Bool)
    case "read again":
        // The button of a chat that could not be read.
        world.readAgain(chat!) { say(["event": "read again", "failure": chat!.failure?.text ?? ""]) }
    case "messages":
        // What Telegram is given of the chat, below its first message; the buttons of each.
        say(["event": "messages", "messages": world.messages(of: chat!, .forum).dropFirst().map { entry in
            guard case let .message(data) = entry.message else {
                return ["id": entry.id, "text": entry.text, "buttons": []] as [String: Any]
            }
            let quotes = (data.entities ?? []).compactMap { entity -> String? in
                guard case let .messageEntityBlockquote(quote) = entity else { return nil }
                return (data.message as NSString).substring(with: NSRange(location: Int(quote.offset), length: Int(quote.length)))
            }
            return ["id": entry.id, "text": entry.text, "message": data.message, "quotes": quotes, "buttons": buttons(data).map(\.title)] as [String: Any]
        }])
    case "computer":
        let next = computer(command["id"] as! String, at: command["origin"] as! String)
        DispatchQueue.main.async { ComputerStore.shared.use(next) }
    case "voice local only":
        say(["event": "voice local only", "localOnly": UserDefaults.standard.bool(forKey: TelegramWorld.localOnlyDictationKey)])
    case "transcribe":
        let msgId = Int32(command["msg_id"] as! Int)
        server.call("messages.transcribeAudio", ["peer": peer(chat!), "msg_id": msgId]) { answer in
            switch answer {
            case let .error(_, text):
                say(["event": "transcribe_rpc", "error": text])
            case let .value(found):
                if case let .transcribedAudio(tx) = found as? Api.messages.TranscribedAudio {
                    say(["event": "transcribe_rpc", "pending": (tx.flags & 1) != 0, "transcription_id": tx.transcriptionId, "text": tx.text])
                } else {
                    say(["event": "transcribe_rpc", "error": "UNEXPECTED"])
                }
            }
        }
    case "waiting":
        // The chat's scheduled messages: read, or `call`ed on for the one that says `of`.
        var arguments: [String: Any] = ["peer": peer(chat!)]
        if let name = command["call"] as? String {
            let id = world.waitingEntries(of: chat!, .forum).first { $0.text == command["of"] as? String }!.id
            arguments["id"] = name == "messages.editMessage" ? id as Any : [id]
            if let text = command["text"] {
                arguments["message"] = text
                arguments["schedule_date"] = Int32(1)
            }
            return server.call(name, arguments) { say(["event": "waiting changed", "refusal": refusal($0)]) }
        }
        server.call("messages.getScheduledHistory", arguments) { answer in
            guard case let .value(found) = answer, case let .messages(all) = found as? Api.messages.Messages else { return }
            say(["event": "waiting", "texts": all.messages.compactMap { message -> String? in
                if case let .message(data) = message { return data.message }
                return nil
            }])
        }
    case "show":
        guard let chat else {
            say(["event": "chat", "gone": true])
            return
        }
        let turns = chat.turns.sorted { $0.key < $1.key }.map { turn in
            turn.value.map { ["role": $0.role, "text": $0.content, "files": $0.files.map(\.path), "details": $0.blocks.compactMap { $0["detail"] as? String },
                              "steps": $0.blocks.filter { $0["type"] as? String == "tool" }.map { [$0["tool"] as? String ?? "", $0["result"] as? String ?? ""] }] as [String: Any] }
        }
        say(["event": "chat", "turns": turns, "branch": chat.branch ?? "", "waiting": chat.queuedSends.count, "running": chat.runActive, "draft": chat.draftText, "writing": chat.transcript.turns.last?.rows.last?.writing?.text ?? "", "local": chat.local, "unread": chat.unread, "title": chat.title, "pinned": chat.pinned, "known": world.files.known])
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
TelegramWorld.startTime = 0.3
// The pauses between two attempts, in the app 5, 10, 20, 40 and 60 seconds.
if let given = ProcessInfo.processInfo.environment["RETRY_SECONDS"] {
    ComputerConnection.retry.pauses = given.split(separator: ",").map { Double($0)! }
}
if let given = ProcessInfo.processInfo.environment["WAIT_LIMIT_SECONDS"].flatMap(Double.init) {
    TelegramWorld.waitLimit = given
}
if let given = ProcessInfo.processInfo.environment["JOIN_SECONDS"] {
    MyDevices.pauses = given.split(separator: ",").map { Double($0)! }
    MyDevices.secondTry = MyDevices.pauses[0]
}
// Every address here is of this machine: by its name it stands for a remote one.
ComputerReach.localhostIsRemote = true
TelegramKept.delay = 0.1
server.registerLive()
server.registerWaiting()
server.registerArrangement()
server.registerSearch()
server.registerWaits()
catalogue.asks = { asked in
    question = asked
    say(["event": "asked", "text": asked.text, "choices": asked.choices.map(\.title), "guarded": asked.choices.filter(\.isGuarded).map(\.title)])
}
catalogue.forgotten = { say(["event": "forgotten", "files": $0.sorted()]) }
let sync = catalogue.touched
catalogue.touched = {
    told[$0.world.computer.id, default: 0] += 1
    touched.insert($0.id)
    sync?($0)
}
catalogue.changed = { updates in
    guard case let .updates(batch) = updates else { return }
    for update in batch.updates {
        if case let .updateServiceNotification(notice) = update {
            say(["event": "alert", "popup": notice.flags & 1 != 0, "text": notice.message])
        }
        if case let .updateTranscribedAudio(tx) = update {
            say(["event": "transcribed", "msg_id": tx.msgId, "pending": (tx.flags & 1) != 0, "transcription_id": tx.transcriptionId, "text": tx.text])
        }
        if case .updateDialogFilters = update {
            tabsAgain += 1
        }
        if case .updateUserStatus = update {
            let names = batch.users.compactMap { user -> String? in
                if case let .user(data) = user { return data.firstName }
                return nil
            }
            say(["event": "users updated", "names": names])
        }
    }
}
catalogue.chatListRead()
catalogue.reachable = { say(["event": "reachable", "open": $0]) }
if CommandLine.arguments[1] == "--offline" {
    // The commands run on this thread, which is never free for a timer.
    catalogue.start(queue: .main)
    let world = catalogue.add(computer("one", at: "http://127.0.0.1:9"))
    world.connection.announced?(Set(CommandLine.arguments.dropFirst(2)))
    for id in world.built ? [] : ["c", "d"] {
        let chat = TelegramWorld.Chat(world: world, id: id, title: id, preview: "", updated: 0, created: 0, pinned: false, unread: false, agent: "", project: "p")
        chat.total = 0
        world.chats[id] = chat
    }
    while let line = readLine() {
        run(try! JSONSerialization.jsonObject(with: Data(line.utf8)) as! [String: Any])
    }
    exit(0)
}
let named = ["one", "two", "three", "four", "five"]
ComputerStore.shared.use(all: zip(named, CommandLine.arguments.dropFirst().prefix { !$0.hasPrefix("-") }).map { computer($0, at: $1) })
queue.async {
    catalogue.start(queue: queue)
    catalogue.whenReady { say(["event": "ready"]) }
}
DispatchQueue.global().async {
    while let line = readLine() {
        let command = try! JSONSerialization.jsonObject(with: Data(line.utf8)) as! [String: Any]
        queue.async { run(command) }
    }
    // The person leaves the app, and iOS ends it; or the test is over, however it ended.
    queue.async {
        catalogue.rest()
        exit(0)
    }
}
dispatchMain()
