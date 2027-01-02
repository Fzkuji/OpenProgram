import Foundation

/// One choice of how a chat's next turns run, as the person makes it.
enum TelegramChoice: Codable, Equatable {
    /// `efforts` are the levels the model thinks with.
    case model(provider: String, id: String, efforts: [String])
    /// A harness with the model it begins with; "openprogram" is none.
    case harness(id: String, provider: String, model: String, efforts: [String])
    case agent(String)
    /// "default": as the agent or the model has it.
    case effort(String)
    case permission(String)
    case webSearch(Bool)
    case fast(Bool)
    case sandbox(Bool)
    case unattended(Bool)

    /// Choices of one kind take each other's place. A model names its harness.
    enum Kind {
        case model, agent, effort, permission, webSearch, fast, sandbox, unattended
    }

    var kind: Kind {
        switch self {
        case .model, .harness: return .model
        case .agent: return .agent
        case .effort: return .effort
        case .permission: return .permission
        case .webSearch: return .webSearch
        case .fast: return .fast
        case .sandbox: return .sandbox
        case .unattended: return .unattended
        }
    }

    /// What the choices are made for: the settings of a chat, with its agent.
    struct Settings {
        var values: TelegramWorld.Chat.ChatSettings
        var agent: String

        init(_ chat: TelegramWorld.Chat) {
            self.values = chat.settings
            self.agent = chat.agent
        }

        init(values: TelegramWorld.Chat.ChatSettings, agent: String) {
            self.values = values
            self.agent = agent
        }

        static func apply(_ choices: [TelegramChoice], to base: TelegramWorld.Chat.ChatSettings, agent: inout String) -> TelegramWorld.Chat.ChatSettings {
            var state = Settings(values: base, agent: agent)
            for choice in choices {
                state.take(choice)
            }
            agent = state.agent
            return state.values
        }

        mutating func take(_ choice: TelegramChoice) {
            switch choice {
            case let .model(provider, id, _):
                (self.values.provider, self.values.model) = (provider, id)
                self.values.harness = TelegramWorld.harnessFromProvider(provider)
            case let .harness(id, provider, model, _):
                self.values.harness = id == TelegramHarnessOption.none ? "" : id
                if !model.isEmpty {
                    (self.values.provider, self.values.model) = (provider, model)
                } else if id == TelegramHarnessOption.none && !TelegramWorld.harnessFromProvider(self.values.provider).isEmpty {
                    (self.values.provider, self.values.model) = ("", "")
                }
            case let .agent(id):
                if id != self.agent {
                    // Its own model, which its computer knows.
                    (self.values.provider, self.values.model, self.values.harness) = ("", "", "")
                }
                self.agent = id
            case let .effort(level):
                self.values.thinkingEffort = level
            case let .permission(mode):
                self.values.permissionMode = mode
            case let .webSearch(on):
                self.values.webSearch = on
            case let .fast(on):
                self.values.fastMode = on
            case let .sandbox(on):
                self.values.sandboxEnabled = on
            case let .unattended(on):
                self.values.unattended = on
            }
        }

        /// Gives a chat its values of one kind.
        func put(_ kind: Kind, to chat: TelegramWorld.Chat) {
            var settings = chat.settings
            switch kind {
            case .model:
                (settings.provider, settings.model, settings.harness) = (self.values.provider, self.values.model, self.values.harness)
            case .agent:
                chat.agent = self.agent
                (settings.provider, settings.model, settings.harness) = (self.values.provider, self.values.model, self.values.harness)
            case .effort:
                settings.thinkingEffort = self.values.thinkingEffort
            case .permission:
                settings.permissionMode = self.values.permissionMode
            case .webSearch:
                settings.webSearch = self.values.webSearch
            case .fast:
                settings.fastMode = self.values.fastMode
            case .sandbox:
                settings.sandboxEnabled = self.values.sandboxEnabled
            case .unattended:
                settings.unattended = self.values.unattended
            }
            chat.settings = settings
        }
    }

    /// A choice the computer has not answered yet, and what stands without it.
    struct Pending {
        var sent: TelegramChoice
        /// The person chose again meanwhile.
        var next: TelegramChoice?
        var confirmed: Settings
        var changed: () -> Void

        var shown: TelegramChoice {
            return self.next ?? self.sent
        }
    }
}

/// A model that can answer in a chat.
struct TelegramModelOption: Equatable {
    let provider: String
    let id: String
    let name: String
    /// Who gives it.
    let source: String
    let efforts: [String]

    var key: String {
        return "\(self.provider):\(self.id)"
    }

    /// OpenProgram picks a model for each message (openprogram/models/auto_ref.py).
    static func auto(zh: Bool) -> TelegramModelOption {
        return TelegramModelOption(provider: "auto", id: "auto", name: zh ? "自动" : "Auto", source: zh ? "为每条消息从已启用的模型里选一个" : "Picks an enabled model for each message",
                                   efforts: ["low", "medium", "high"])
    }

    /// The name of the model a chat is set to.
    static func label(provider: String, model: String, zh: Bool) -> String {
        return provider == "auto" ? self.auto(zh: zh).name : model
    }
}

/// An agent program of the computer that can run a chat.
struct TelegramHarnessOption: Equatable {
    /// OpenProgram itself.
    static let none = "openprogram"

    let id: String
    let name: String
    let version: String
    let signedIn: Bool
    let provider: String
    let models: [TelegramModelOption]
    /// The model it begins with.
    let first: TelegramModelOption?
    /// It also runs the models enabled in OpenProgram, which it reaches through the computer's gateway.
    var runsEnabled = false
}

extension TelegramWorld {
    // MARK: Choosing

    /// Shows what the person chose and keeps it once the computer says it has it.
    /// If the computer refuses it or does not answer, what stood before is shown
    /// again and the person is told. `changed` is called each time what is shown
    /// may have changed. A chat the computer does not have yet holds its choices
    /// until its first message takes them along.
    func choose(_ choice: TelegramChoice, for chat: Chat, changed: @escaping () -> Void = {}) {
        if self.isDemo || chat.local {
            self.show(choice, in: chat)
            if !self.isDemo {
                chat.choices.removeAll { $0.kind == choice.kind }
                chat.choices.append(choice)
                // The model that was chosen stands whichever agent it is for.
                chat.choices.forEach { self.show($0, in: chat) }
                self.keepBegun(chat)
            }
            changed()
            return
        }
        if let absence = self.catalogue.absence(of: self, seen: false) {
            self.catalogue.tell(absence + (TelegramCatalogue.zh ? "，设置没有更改。" : ". The setting was not changed."))
            changed()
            return
        }
        if var pending = chat.choosing[choice.kind] {
            pending.next = choice
            pending.changed = changed
            chat.choosing[choice.kind] = pending
        } else {
            chat.choosing[choice.kind] = TelegramChoice.Pending(sent: choice, confirmed: TelegramChoice.Settings(chat), changed: changed)
            self.put(choice, for: chat)
        }
        self.show(choice, in: chat)
        changed()
    }

    private func show(_ choice: TelegramChoice, in chat: Chat) {
        var settings = TelegramChoice.Settings(chat)
        settings.take(choice)
        settings.put(choice.kind, to: chat)
    }

    /// What the computer says of a chat does not hide what is being chosen.
    func showChoosing(in chat: Chat) {
        for pending in chat.choosing.values {
            self.show(pending.shown, in: chat)
        }
    }

    /// A chat begun on the phone was closed with the app.
    func restore(_ choices: [TelegramChoice], in chat: Chat) {
        chat.choices = choices
        choices.forEach { self.show($0, in: chat) }
    }

    /// The choices that the first message of a chat takes along.
    static func add(_ choices: [TelegramChoice], to frame: inout Wire.ChatCommand) {
        for choice in choices {
            switch choice {
            case let .model(provider, id, _):
                frame.turnModel = "\(provider)/\(id)"
            case let .harness(_, provider, model, _):
                frame.turnModel = model.isEmpty ? nil : "\(provider)/\(model)"
            case let .effort(level):
                frame.thinkingEffort = level == "default" ? nil : level
            case let .permission(mode):
                frame.permissionMode = mode
            case let .webSearch(on):
                frame.webSearch = on
            case let .fast(on):
                frame.serviceTier = on ? "priority" : "default"
            case let .sandbox(on):
                frame.sandboxEnabled = on
            case .agent, .unattended:
                // The agent is the chat's own; the other is set once there is a chat.
                break
            }
        }
    }

    /// The computer has the chat now: what its first message could not take
    /// along, or only for the one turn, is chosen as in any other chat.
    func chooseRest(of chat: Chat) {
        let choices = chat.choices
        let rest = choices.filter { [.model, .unattended].contains($0.kind) }
        let trailingEffort = choices.contains(where: { if case .harness = $0 { return true }; return false })
            ? choices.last(where: { $0.kind == .effort })
            : nil
        chat.choices = []
        for choice in rest {
            var unset = TelegramChoice.Settings(chat)
            unset.values = Chat.ChatSettings()
            unset.put(choice.kind, to: chat)
            if case let .harness(id, _, _, _) = choice, let effort = trailingEffort {
                let expectedHarness = id == TelegramHarnessOption.none ? "" : id
                var replayed = false
                self.choose(choice, for: chat) { [weak self, weak chat] in
                    guard let self, let chat, !replayed, chat.choosing[.model] == nil else {
                        return
                    }
                    replayed = true
                    if chat.settings.harness == expectedHarness {
                        self.choose(effort, for: chat)
                    }
                }
            } else {
                self.choose(choice, for: chat)
            }
        }
    }

    private enum Answer {
        /// With what the computer says besides.
        case taken((Chat) -> Void)
        case refused(String?)
        case silent
    }

    private func put(_ choice: TelegramChoice, for chat: Chat) {
        self.ask(choice, for: chat) { [weak self, weak chat] answer in
            guard let self, let chat, var pending = chat.choosing.removeValue(forKey: choice.kind) else {
                return
            }
            if case let .taken(apply) = answer {
                pending.confirmed = TelegramChoice.Settings(chat)
                pending.confirmed.take(choice)
                if pending.next == nil {
                    pending.confirmed.put(choice.kind, to: chat)
                    apply(chat)
                }
            }
            if let next = pending.next {
                pending.sent = next
                pending.next = nil
                chat.choosing[choice.kind] = pending
                self.put(next, for: chat)
                return
            }
            let zh = TelegramCatalogue.zh
            switch answer {
            case .taken:
                break
            case let .refused(reason):
                pending.confirmed.put(choice.kind, to: chat)
                self.catalogue.tell(reason.map { (zh ? "设置没有更改：" : "The setting was not changed. ") + $0 } ?? (zh ? "电脑没有接受这项更改，设置已恢复原样。" : "The computer did not accept the change. The setting is as it was before."))
            case .silent:
                pending.confirmed.put(choice.kind, to: chat)
                self.catalogue.tell(zh ? "电脑没有确认这项更改，设置已恢复原样。" : "The computer did not confirm the change. The setting is as it was before.")
            }
            pending.changed()
        }
    }

    /// Sends one choice. It counts as taken only when the answer names it.
    private func ask(_ choice: TelegramChoice, for chat: Chat, completion: @escaping (Answer) -> Void) {
        func post(_ path: String, _ body: [String: Any], _ named: @escaping ([String: Any]) -> Bool, _ apply: @escaping ([String: Any], Chat) -> Void = { _, _ in }) {
            self.connection.http(path, body: body) { answer in
                guard let answer = answer as? [String: Any] else {
                    return completion(.silent)
                }
                completion(named(answer) ? .taken { apply(answer, $0) } : .refused(Self.reason(answer)))
            }
        }
        func setting(_ name: String, _ value: some Equatable) {
            post("/api/sessions/\(chat.id)/branch_settings", [name: value], { answer in
                (answer["values"] as? [String: Any]).map { $0[name] as? AnyHashable == value as? AnyHashable } ?? false
            })
        }
        let runner: ([String: Any], Chat) -> Void = { [weak self] answer, chat in
            self?.applyProviderInfo(answer["chat"] as? [String: Any], to: chat)
        }
        switch choice {
        case let .model(provider, id, _):
            post("/api/model", ["session_id": chat.id, "provider": provider, "model": id], {
                ($0["provider"] as? String ?? provider) == provider && $0["model"] as? String == id
            }, runner)
        case let .harness(id, _, model, _):
            post("/api/sessions/\(chat.id)/harness", model.isEmpty ? ["harness": id] : ["harness": id, "model": model], { answer in
                if answer["unchanged"] as? Bool == true {
                    return true
                }
                return (answer["chat"] as? [String: Any]).map { ($0["harness"] as? String ?? TelegramHarnessOption.none) == id } ?? false
            }, runner)
        case let .agent(id):
            // The chat follows the new agent's model.
            post("/api/sessions/\(chat.id)/agent", ["agent_id": id], { $0["agent_id"] as? String == id }) { [weak self] answer, chat in
                let model = answer["model"] as? [String: Any]
                self?.applyProviderInfo(["provider": model?["provider"] as? String ?? "", "model": model?["id"] as? String ?? ""], to: chat)
            }
        case .effort("default"):
            post("/api/sessions/\(chat.id)/branch_settings", ["reset_fields": ["thinking_effort"]], { $0["values"] != nil })
        case let .effort(level):
            setting("thinking_effort", level)
        case let .webSearch(on):
            setting("web_search", on)
        case let .fast(on):
            setting("service_tier", on ? "priority" : "default")
        case let .sandbox(on):
            setting("sandbox_enabled", on)
        case let .permission(mode):
            self.askPermission(mode, for: chat, version: chat.settings.permissionVersion, again: true, completion)
        case let .unattended(on):
            // The answer names the chat, not the request (`received`).
            self.request(["action": "set_attended", "session_id": chat.id, "attended": !on, "request_id": Self.attendedRequest(chat.id)]) { type, data in
                completion(type == "timeout" ? .silent : data["attended"] as? Bool == !on ? .taken { _ in } : .refused(nil))
            }
        }
    }

    static func attendedRequest(_ session: String) -> String {
        return "attended \(session)".lowercased()
    }

    // Permission versions are local to a branch. Never carry a queued second
    // choice across a change of branch or a new connection.
    func endPermissionChoice(in chat: Chat, switched: Bool) {
        chat.permissionGeneration += 1
        chat.permissionIdentified = false
        if let request = chat.permissionRequest {
            self.connection.withdraw(request)
            chat.permissionRequest = nil
        }
        let pending = chat.choosing.removeValue(forKey: .permission)
        if switched {
            chat.settings.permissionMode = ""
            chat.settings.permissionVersion = 0
        } else {
            pending?.confirmed.put(.permission, to: chat)
        }
        if let pending {
            self.catalogue.tell(TelegramCatalogue.zh ? "分支或连接已改变，未能确认权限更改。" : "The branch or connection changed. The permission change was not confirmed.")
            pending.changed()
        }
    }

    private func permissionQuery(_ chat: Chat) -> [String: Any] {
        var query: [String: Any] = ["action": "set_permission", "session_id": chat.id]
        if let branch = chat.branch, !branch.isEmpty {
            query["branch_id"] = branch
        } else {
            query["expected_branch_id"] = NSNull()
        }
        return query
    }

    // branch_id identifies the answer. active_branch_id may name a different
    // branch selected on another device. An omitted identity proves neither.
    private func matchesPermission(_ data: [String: Any], in chat: Chat) -> Bool {
        guard data["session_id"] as? String == chat.id else { return false }
        if let branch = chat.branch, !branch.isEmpty {
            return data["branch_id"] as? String == branch
        }
        return chat.head["active_branch_id"] is NSNull && data["branch_id"] is NSNull
    }

    func takePermission(_ data: [String: Any], in chat: Chat) {
        guard self.matchesPermission(data, in: chat),
              let mode = data["mode"] as? String, let version = data["version"] as? Int,
              version >= chat.settings.permissionVersion else { return }
        chat.permissionIdentified = true
        chat.settings.permissionVersion = version
        chat.settings.permissionMode = mode
        chat.choosing[.permission]?.confirmed.values.permissionMode = mode
        self.showChoosing(in: chat)
    }

    /// Until this Worker has answered with a branch identity, only read.
    private func askPermission(_ mode: String, for chat: Chat, version: Int, again: Bool, _ completion: @escaping (Answer) -> Void) {
        let writing = chat.permissionIdentified
        var query = self.permissionQuery(chat)
        let request = UUID().uuidString.lowercased()
        chat.permissionRequest = request
        query["request_id"] = request
        if writing {
            query["mode"] = mode
            query["expected_version"] = version
        }
        self.request(query) { [weak self, weak chat] type, data in
            guard let self, let chat, chat.permissionRequest == request, self.chats[chat.id] === chat else { return }
            chat.permissionRequest = nil
            if type == "timeout" { return completion(.silent) }
            guard type == "permission_changed", self.matchesPermission(data, in: chat),
                  let current = data["version"] as? Int, current >= chat.settings.permissionVersion,
                  data["mode"] is String else {
                chat.permissionIdentified = false
                chat.choosing[.permission]?.next = nil
                self.refreshPermissionTarget(chat)
                return completion(.refused(Self.reason(data) ?? (TelegramCatalogue.zh ? "无法确认当前分支，正在重新读取。" : "Could not confirm this branch. Refreshing the conversation.")))
            }
            let conflict = writing && data["error"] as? String == "permission_version_conflict"
            if (!writing && data["error"] == nil) || conflict {
                // Even the last conflict carries the current mode and version.
                self.takePermission(data, in: chat)
                if !writing || again {
                    return self.askPermission(mode, for: chat, version: current, again: !writing, completion)
                }
                return completion(.refused(TelegramCatalogue.zh ? "权限再次发生变化，已显示电脑确认的最新模式。" : "Permissions changed again. The latest mode confirmed by the computer is shown."))
            }
            completion(data["error"] == nil && data["mode"] as? String == mode ? .taken { _ in } : .refused(Self.reason(data)))
        }
    }

    /// Why a choice was refused, in words: the computer's own, or for a code that has some.
    private static func reason(_ answer: [String: Any]) -> String? {
        let zh = TelegramCatalogue.zh
        let codes = [answer["code"], answer["error"]].compactMap { $0 as? String }
        for code in codes {
            switch code {
            case "forbidden": return zh ? "这台手机没有更改它的权限。" : "This phone has no permission to change it."
            case "not_installed": return zh ? "电脑上没有安装它。" : "It is not installed on the computer."
            case "not_signed_in": return zh ? "它在电脑上没有登录。" : "It is not signed in on the computer."
            case "always_on_mode_mismatch" where zh: return "已有的对话不能在常驻 Agent 和普通 Agent 之间切换。"
            default: break
            }
        }
        return AppLanguage.reason(answer)
    }

    // MARK: Reading

    /// Reads how the chat's next turns run. `changed` as in `choose`.
    func readSettings(of chat: Chat, changed: @escaping () -> Void) {
        guard !self.isDemo, self.isHere else {
            return
        }
        if chat.local {
            // What the computer begins a chat with, where nothing is chosen.
            self.connection.http("/api/agent_settings") { [weak self, weak chat] answer in
                guard let self, let chat, chat.local, !chat.choices.contains(where: { $0.kind == .model }), chat.agent.isEmpty else {
                    return
                }
                self.applyProviderInfo((answer as? [String: Any])?["chat"] as? [String: Any], to: chat)
                changed()
            }
        } else {
            self.connection.http("/api/sessions/\(chat.id)/branch_settings") { [weak self, weak chat] answer in
                guard let self, let chat, let values = (answer as? [String: Any])?["values"] as? [String: Any] else {
                    return
                }
                if let agent = values["agent_id"] as? String, !agent.isEmpty {
                    chat.agent = agent
                }
                let effort = values["thinking_effort"] as? String ?? ""
                chat.settings.thinkingEffort = effort.isEmpty ? "default" : effort
                chat.settings.webSearch = values["web_search"] as? Bool ?? chat.settings.webSearch
                chat.settings.fastMode = ["priority", "fast"].contains(values["service_tier"] as? String)
                chat.settings.sandboxEnabled = values["sandbox_enabled"] as? Bool ?? chat.settings.sandboxEnabled
                if let provider = values["provider_override"] as? String, !provider.isEmpty {
                    self.applyProviderInfo(["provider": provider, "model": values["model_override"] as? String ?? "", "harness": values["harness"] ?? NSNull()], to: chat)
                } else if let harness = values["harness"] as? String {
                    chat.settings.harness = harness
                } else if values["harness"] is NSNull {
                    chat.settings.harness = ""
                }
                self.showChoosing(in: chat)
                changed()
            }
        }
        let generation = chat.permissionGeneration
        self.request(self.permissionQuery(chat)) { [weak self, weak chat] type, data in
            guard let self, let chat, generation == chat.permissionGeneration, type == "permission_changed",
                  data["session_id"] as? String == chat.id else { return }
            if chat.local {
                if let mode = data["default_mode"] as? String, !chat.choices.contains(where: { $0.kind == .permission }) {
                    chat.settings.permissionMode = mode
                }
            } else if data["error"] == nil {
                self.takePermission(data, in: chat)
            }
            changed()
        }
    }

    /// Reads the computer's default model/harness/permission for new chats.
    func readDefaultSettings(force: Bool = false, completion: @escaping () -> Void = {}) {
        if self.isDemo {
            if !self.defaultSettingsLoaded {
                self.defaultSettingsLoaded = true
                self.defaultSettings.provider = "anthropic"
                self.defaultSettings.model = "claude-sonnet-4-6"
                self.defaultSettings.harness = ""
                self.defaultSettings.thinkingEffort = "default"
                self.defaultSettings.permissionMode = "ask"
            }
            completion()
            return
        }
        guard self.isHere else {
            completion()
            return
        }
        if self.defaultSettingsLoaded && !force {
            completion()
            return
        }
        if self.defaultSettingsReading {
            self.defaultSettingsWaiters.append(completion)
            if force {
                self.defaultSettingsReloadPending = true
            }
            return
        }
        self.defaultSettingsReading = true
        self.defaultSettingsWaiters.append(completion)
        self.fetchDefaultSettings()
    }

    private func fetchDefaultSettings() {
        let connection = self.connections
        self.connection.http("/api/agent_settings") { [weak self] answer in
            guard let self, connection == self.connections else { return }
            self.defaultSettingsReading = false
            if let running = (answer as? [String: Any])?["chat"] as? [String: Any] {
                self.defaultSettingsLoaded = true
                var updated = self.defaultSettings
                let provider = running["provider"] as? String ?? ""
                let model = running["model"] as? String ?? ""
                let explicitHarness = running["harness"] as? String
                updated.provider = provider
                updated.model = model
                updated.harness = explicitHarness ?? (provider.isEmpty ? "" : Self.harnessFromProvider(provider))
                if let mode = running["permission_mode"] as? String {
                    updated.permissionMode = mode
                } else if running["permission_mode"] is NSNull {
                    updated.permissionMode = ""
                }
                self.defaultSettings = updated
            }
            if self.defaultSettingsReloadPending, self.isHere {
                self.defaultSettingsReloadPending = false
                self.defaultSettingsReading = true
                self.fetchDefaultSettings()
                return
            }
            self.defaultSettingsReloadPending = false
            let waiters = self.defaultSettingsWaiters
            self.defaultSettingsWaiters = []
            waiters.forEach { $0() }
        }
    }

    /// The levels the chat's model thinks with; nil when the computer does not say.
    func readEfforts(of chat: Chat, completion: @escaping ([String]?) -> Void) {
        self.readEfforts(sessionId: chat.local ? nil : chat.id, choices: chat.local ? chat.choices : [], completion: completion)
    }

    /// "off" turns thinking off; it is a value of the setting and no level to choose.
    func readEfforts(sessionId: String?, choices: [TelegramChoice], completion: @escaping ([String]?) -> Void) {
        if self.isDemo {
            return completion(["low", "medium", "high", "max"])
        }
        if sessionId == nil, let choice = choices.first(where: { $0.kind == .model }) {
            switch choice {
            case let .model(_, _, efforts):
                return completion(efforts)
            case let .harness(id, _, model, efforts) where !(id == TelegramHarnessOption.none && model.isEmpty):
                return completion(efforts)
            default:
                break
            }
        }
        let query = sessionId.flatMap { $0.isEmpty ? nil : "?session_id=\($0)" } ?? ""
        self.connection.http("/api/agent_settings" + query) { answer in
            let running = (answer as? [String: Any])?["chat"] as? [String: Any]
            let options = (running?["thinking"] as? [String: Any])?["options"] as? [[String: Any]]
            completion(options?.compactMap { $0["value"] as? String }.filter { $0 != "off" })
        }
    }

    /// The agent programs installed on the computer; nil when it does not say.
    /// `only` reads that one alone: the computer starts each program it reads.
    func readHarnesses(for chat: Chat, only: String? = nil, completion: @escaping ([TelegramHarnessOption]?) -> Void) {
        self.readHarnesses(sessionId: chat.id, only: only, completion: completion)
    }

    func readHarnesses(sessionId: String, only: String? = nil, completion: @escaping ([TelegramHarnessOption]?) -> Void) {
        let own = TelegramHarnessOption(id: TelegramHarnessOption.none, name: "OpenProgram", version: "", signedIn: true, provider: "", models: [], first: nil)
        if self.isDemo {
            return completion([own] + [("claude-code", "Claude Code"), ("codex", "Codex CLI")].map {
                TelegramHarnessOption(id: $0.0, name: $0.1, version: "", signedIn: true, provider: "", models: [], first: nil)
            })
        }
        var command: [String: Any] = ["action": "list_harnesses"]
        if !sessionId.isEmpty {
            command["session_id"] = sessionId
        }
        command["harness"] = only
        self.request(command) { _, data in
            guard let rows = data["harnesses"] as? [[String: Any]] else {
                return completion(nil)
            }
            completion([own] + rows.compactMap { row in
                guard let id = row["id"] as? String, row["installed"] as? Bool == true else {
                    return nil
                }
                let name = row["label"] as? String ?? id
                let provider = row["provider"] as? String ?? ""
                let given = row["models"] as? [[String: Any]] ?? []
                let models = given.compactMap { Self.option($0, provider: provider, source: name, efforts: "efforts") }
                let begins = given.first(where: { $0["default"] as? Bool == true })?["id"] as? String
                return TelegramHarnessOption(id: id, name: name, version: row["version"] as? String ?? "", signedIn: row["signedIn"] as? Bool ?? true, provider: provider,
                                             models: models, first: models.first(where: { $0.id == begins }) ?? models.first,
                                             runsEnabled: ["codex", "claude-code"].contains(id) && row["gateway"] as? Bool != false)
            })
        }
    }

    /// The models that can answer in the chat: Auto and the ones enabled on the
    /// computer, or those of the harness that runs the chat, which Codex and
    /// Claude Code follow with the enabled ones. `found` is called each time more
    /// of them are known, with `complete` once nothing more is waited for.
    func readModels(for chat: Chat, _ found: @escaping (_ models: [TelegramModelOption], _ complete: Bool) -> Void) {
        self.readModels(sessionId: chat.id, harness: chat.settings.harness, found)
    }

    func readModels(sessionId: String, harness: String, _ found: @escaping (_ models: [TelegramModelOption], _ complete: Bool) -> Void) {
        if self.isDemo {
            return found([
                ("anthropic", "claude-opus-4-6", "Claude Opus 4.6", "Anthropic"), ("anthropic", "claude-sonnet-4-6", "Claude Sonnet 4.6", "Anthropic"),
                ("openai", "gpt-5.4", "GPT-5.4", "OpenAI"), ("gemini", "gemini-3-pro", "Gemini 3 Pro", "Google Gemini"),
            ].map { TelegramModelOption(provider: $0.0, id: $0.1, name: $0.2, source: $0.3, efforts: []) }, true)
        }
        let inHarness = !harness.isEmpty && harness != TelegramHarnessOption.none
        var own: TelegramHarnessOption??
        var enabled: [TelegramModelOption]?
        func give() {
            guard inHarness else {
                let models = enabled ?? []
                return found(models.isEmpty ? [] : [.auto(zh: TelegramCatalogue.zh)] + models, true)
            }
            var models = (own ?? nil)?.models ?? []
            if let runner = own ?? nil, runner.runsEnabled {
                models += (enabled ?? []).map {
                    TelegramModelOption(provider: runner.provider, id: "openprogram:\($0.provider)/\($0.id)", name: $0.name, source: $0.source, efforts: $0.efforts)
                }
            }
            found(models, own != nil && enabled != nil)
        }
        if inHarness {
            self.readHarnesses(sessionId: sessionId, only: harness) {
                own = .some($0?.first(where: { $0.id == harness }))
                give()
            }
        }
        self.connection.http("/api/models/enabled") { answer in
            let rows = (answer as? [String: Any])?["models"] as? [[String: Any]] ?? []
            enabled = rows.compactMap { row in
                guard let provider = row["provider"] as? String, !provider.isEmpty else {
                    return nil
                }
                return Self.option(row, provider: provider, source: row["provider_label"] as? String ?? provider, efforts: "thinking_levels")
            }
            give()
        }
    }

    private static let efforts = ["minimal", "low", "medium", "high", "xhigh", "max"]

    /// A row of a list of models. `efforts` names its levels, which every list
    /// orders its own way.
    private static func option(_ row: [String: Any], provider: String, source: String, efforts name: String) -> TelegramModelOption? {
        guard let id = row["id"] as? String, !id.isEmpty else {
            return nil
        }
        let levels = Set(row[name] as? [String] ?? []).subtracting(["none", "off"])
        let known = self.efforts.filter(levels.contains)
        return TelegramModelOption(provider: provider, id: id, name: row["label"] as? String ?? row["name"] as? String ?? id, source: source,
                                   efforts: known + levels.subtracting(known).sorted())
    }
}
