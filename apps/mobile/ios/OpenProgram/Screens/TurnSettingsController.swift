import AccountContext
import Display
import Foundation
import ItemListUI
import PresentationDataUtils
import SwiftSignalKit
import TelegramPresentationData
import UIKit

private struct TurnSettingsState: Equatable {
    var provider: String
    var model: String
    var harness: String
    var agentId: String
    var agentName: String
    var thinkingEffort: String
    var permissionMode: String
    var permissionVersion: Int
    var webSearch: Bool
    var fastMode: Bool
    var sandboxEnabled: Bool
    var sandboxAvailable: Bool
    var unattended: Bool
    var branch: String?
}

private final class TurnSettingsArguments {
    let pickHarness: () -> Void
    let pickModel: () -> Void
    let pickAgent: () -> Void
    let pickThinking: () -> Void
    let pickPermission: () -> Void
    let toggleWebSearch: (Bool) -> Void
    let toggleFastMode: (Bool) -> Void
    let toggleSandbox: (Bool) -> Void
    let toggleUnattended: (Bool) -> Void
    let share: () -> Void
    let export: () -> Void

    init(
        pickHarness: @escaping () -> Void,
        pickModel: @escaping () -> Void,
        pickAgent: @escaping () -> Void,
        pickThinking: @escaping () -> Void,
        pickPermission: @escaping () -> Void,
        toggleWebSearch: @escaping (Bool) -> Void,
        toggleFastMode: @escaping (Bool) -> Void,
        toggleSandbox: @escaping (Bool) -> Void,
        toggleUnattended: @escaping (Bool) -> Void,
        share: @escaping () -> Void,
        export: @escaping () -> Void
    ) {
        self.pickHarness = pickHarness
        self.pickModel = pickModel
        self.pickAgent = pickAgent
        self.pickThinking = pickThinking
        self.pickPermission = pickPermission
        self.toggleWebSearch = toggleWebSearch
        self.toggleFastMode = toggleFastMode
        self.toggleSandbox = toggleSandbox
        self.toggleUnattended = toggleUnattended
        self.share = share
        self.export = export
    }
}

private enum TurnSettingsSection: Int32 {
    case model
    case behavior
    case toggles
    case give
}

private enum TurnSettingsEntry: ItemListNodeEntry {
    case modelHeader(String)
    case harness(String, String)
    case model(String, String)
    case agent(String, String)
    case behaviorHeader(String)
    case thinking(String, String)
    case permission(String, String)
    case togglesHeader(String)
    case webSearch(String, Bool)
    case fastMode(String, Bool)
    case sandbox(String, Bool, Bool)
    case unattended(String, Bool)
    case share(String)
    case export(String)

    var section: ItemListSectionId {
        switch self {
        case .modelHeader, .harness, .model, .agent:
            return TurnSettingsSection.model.rawValue
        case .behaviorHeader, .thinking, .permission:
            return TurnSettingsSection.behavior.rawValue
        case .togglesHeader, .webSearch, .fastMode, .sandbox, .unattended:
            return TurnSettingsSection.toggles.rawValue
        case .share, .export:
            return TurnSettingsSection.give.rawValue
        }
    }

    var stableId: Int {
        switch self {
        case .modelHeader: return 0
        case .harness: return 1
        case .model: return 2
        case .agent: return 3
        case .behaviorHeader: return 10
        case .thinking: return 11
        case .permission: return 12
        case .togglesHeader: return 20
        case .webSearch: return 21
        case .fastMode: return 22
        case .sandbox: return 23
        case .unattended: return 24
        case .share: return 30
        case .export: return 31
        }
    }

    static func <(lhs: TurnSettingsEntry, rhs: TurnSettingsEntry) -> Bool {
        return lhs.stableId < rhs.stableId
    }

    func item(presentationData: ItemListPresentationData, arguments: Any) -> ListViewItem {
        let args = arguments as! TurnSettingsArguments
        switch self {
        case let .modelHeader(title), let .behaviorHeader(title), let .togglesHeader(title):
            return ItemListSectionHeaderItem(presentationData: presentationData, text: title, sectionId: self.section)
        case let .harness(title, value):
            return ItemListDisclosureItem(presentationData: presentationData, systemStyle: .glass, title: title, label: value, sectionId: self.section, style: .blocks, action: { args.pickHarness() })
        case let .model(title, value):
            return ItemListDisclosureItem(presentationData: presentationData, systemStyle: .glass, title: title, label: value, sectionId: self.section, style: .blocks, action: { args.pickModel() })
        case let .agent(title, value):
            return ItemListDisclosureItem(presentationData: presentationData, systemStyle: .glass, title: title, label: value, sectionId: self.section, style: .blocks, action: { args.pickAgent() })
        case let .thinking(title, value):
            return ItemListDisclosureItem(presentationData: presentationData, systemStyle: .glass, title: title, label: value, sectionId: self.section, style: .blocks, action: { args.pickThinking() })
        case let .permission(title, value):
            return ItemListDisclosureItem(presentationData: presentationData, systemStyle: .glass, title: title, label: value, sectionId: self.section, style: .blocks, action: { args.pickPermission() })
        case let .webSearch(title, value):
            return ItemListSwitchItem(presentationData: presentationData, systemStyle: .glass, title: title, value: value, sectionId: self.section, style: .blocks, updated: { args.toggleWebSearch($0) })
        case let .fastMode(title, value):
            return ItemListSwitchItem(presentationData: presentationData, systemStyle: .glass, title: title, value: value, sectionId: self.section, style: .blocks, updated: { args.toggleFastMode($0) })
        case let .sandbox(title, value, enabled):
            return ItemListSwitchItem(presentationData: presentationData, systemStyle: .glass, title: title, value: value, enableInteractiveChanges: enabled, enabled: enabled, sectionId: self.section, style: .blocks, updated: { args.toggleSandbox($0) })
        case let .unattended(title, value):
            return ItemListSwitchItem(presentationData: presentationData, systemStyle: .glass, title: title, value: value, sectionId: self.section, style: .blocks, updated: { args.toggleUnattended($0) })
        case let .share(title):
            return ItemListDisclosureItem(presentationData: presentationData, systemStyle: .glass, title: title, label: "", sectionId: self.section, style: .blocks, action: { args.share() })
        case let .export(title):
            return ItemListDisclosureItem(presentationData: presentationData, systemStyle: .glass, title: title, label: "", sectionId: self.section, style: .blocks, action: { args.export() })
        }
    }
}

func makeTurnSettingsController(context: AccountContext, chatId: String) -> ViewController {
    let zh = Locale.preferredLanguages.first?.hasPrefix("zh") == true
    let initial = TelegramServer.shared.queue.sync { () -> TurnSettingsState in
        let world = TelegramServer.shared.world
        let chat = world.chats[chatId]
        let s = chat?.settings ?? TelegramWorld.Chat.ChatSettings()
        let agentId = chat?.agent ?? ""
        let agentName = world.agent(agentId)?.name ?? (agentId.isEmpty ? "OpenProgram" : agentId)
        return TurnSettingsState(
            provider: s.provider,
            model: s.model,
            harness: s.harness,
            agentId: agentId,
            agentName: agentName,
            thinkingEffort: s.thinkingEffort,
            permissionMode: s.permissionMode,
            permissionVersion: s.permissionVersion,
            webSearch: s.webSearch,
            fastMode: s.fastMode,
            sandboxEnabled: s.sandboxEnabled,
            sandboxAvailable: s.sandboxAvailable,
            unattended: s.unattended,
            branch: chat?.branch
        )
    }

    let stateRef = Atomic<TurnSettingsState>(value: initial)
    let stateValue = ValuePromise<TurnSettingsState>(initial, ignoreRepeated: true)
    var pushImpl: ((ViewController) -> Void)?
    var popImpl: (() -> Void)?

    func syncChat(_ mutate: @escaping (TelegramWorld.Chat) -> Void) {
        TelegramServer.shared.queue.async {
            if let chat = TelegramServer.shared.world.chats[chatId] {
                mutate(chat)
            }
        }
    }

    func updateState(_ transform: (inout TurnSettingsState) -> Void) {
        let next = stateRef.modify { cur in
            var copy = cur
            transform(&copy)
            return copy
        }
        DispatchQueue.main.async {
            stateValue.set(next)
        }
    }

    func saveBranchSetting(_ body: [String: Any]) {
        TelegramServer.shared.queue.async {
            let world = TelegramServer.shared.world
            guard !world.isDemo else { return }
            world.connection.http("/api/sessions/\(chatId)/branch_settings", body: body) { _ in }
        }
    }

    func hydrateBranchSettings() {
        TelegramServer.shared.queue.async {
            let world = TelegramServer.shared.world
            guard !world.isDemo else { return }
            world.connection.http("/api/sessions/\(chatId)/branch_settings") { raw in
                guard let dict = raw as? [String: Any],
                      let values = dict["values"] as? [String: Any] else { return }
                let agentId = (values["agent_id"] as? String) ?? ""
                let agentName = agentId.isEmpty ? nil : (world.agent(agentId)?.name ?? agentId)
                let effort = (values["thinking_effort"] as? String) ?? "default"
                let perm = values["permission_mode"] as? String
                let web = values["web_search"] as? Bool
                let tier = (values["service_tier"] as? String) ?? ""
                let fast = (tier == "priority" || tier == "fast")
                let sandbox = values["sandbox_enabled"] as? Bool
                let prov = (values["provider_override"] as? String) ?? ""
                let mod = (values["model_override"] as? String) ?? ""
                let inferredHarness = (values["harness"] as? String) ?? (prov.isEmpty ? nil : TelegramWorld.harnessFromProvider(prov))
                if let chat = world.chats[chatId] {
                    if !agentId.isEmpty { chat.agent = agentId }
                    chat.settings.thinkingEffort = effort.isEmpty ? "default" : effort
                    if let perm { chat.settings.permissionMode = perm }
                    if let web { chat.settings.webSearch = web }
                    chat.settings.fastMode = fast
                    if let sandbox { chat.settings.sandboxEnabled = sandbox }
                    if !prov.isEmpty { chat.settings.provider = prov }
                    if !mod.isEmpty { chat.settings.model = mod }
                    if let h = inferredHarness, !h.isEmpty { chat.settings.harness = h }
                }
                updateState { st in
                    if !agentId.isEmpty { st.agentId = agentId }
                    if let agentName { st.agentName = agentName }
                    st.thinkingEffort = effort.isEmpty ? "default" : effort
                    if let perm { st.permissionMode = perm }
                    if let web { st.webSearch = web }
                    st.fastMode = fast
                    if let sandbox { st.sandboxEnabled = sandbox }
                    if !prov.isEmpty { st.provider = prov }
                    if !mod.isEmpty { st.model = mod }
                    if let h = inferredHarness, !h.isEmpty { st.harness = h }
                }
            }
            world.request(["action": "set_permission", "session_id": chatId]) { _, data in
                guard data["error"] == nil else { return }
                let ver = data["version"] as? Int
                let mode = data["mode"] as? String
                if let chat = world.chats[chatId] {
                    if let ver { chat.settings.permissionVersion = ver }
                    if let mode { chat.settings.permissionMode = mode }
                }
                updateState { st in
                    if let ver { st.permissionVersion = ver }
                    if let mode { st.permissionMode = mode }
                }
            }
        }
    }

    func sendPermission(mode pickedId: String, expectedVersion: Int, retried: Bool) {
        TelegramServer.shared.queue.async {
            let world = TelegramServer.shared.world
            guard !world.isDemo else { return }
            world.request(["action": "set_permission", "session_id": chatId, "mode": pickedId, "expected_version": expectedVersion]) { _, data in
                if (data["error"] as? String) == "permission_version_conflict",
                   let ver = data["version"] as? Int {
                    updateState { $0.permissionVersion = ver }
                    syncChat { $0.settings.permissionVersion = ver }
                    if !retried {
                        sendPermission(mode: pickedId, expectedVersion: ver, retried: true)
                    } else if let mode = data["mode"] as? String {
                        updateState { $0.permissionMode = mode }
                        syncChat { $0.settings.permissionMode = mode }
                    }
                    return
                }
                if let ver = data["version"] as? Int {
                    updateState { $0.permissionVersion = ver }
                    syncChat { $0.settings.permissionVersion = ver }
                }
                if let mode = data["mode"] as? String {
                    updateState { $0.permissionMode = mode }
                    syncChat { $0.settings.permissionMode = mode }
                }
            }
        }
    }

    hydrateBranchSettings()

    let arguments = TurnSettingsArguments(
        pickHarness: {
            TelegramServer.shared.queue.async {
                let world = TelegramServer.shared.world
                let present: ([(id: String, name: String, subtitle: String?, defaultModel: String?)]) -> Void = { items in
                    DispatchQueue.main.async {
                        let current = stateRef.with { $0.harness.isEmpty ? "openprogram" : $0.harness }
                        let picker = makeOptionPickerController(
                            context: context,
                            title: zh ? "执行器 (Harness)" : "Harness",
                            options: items.map { ($0.id, $0.name, $0.subtitle) },
                            selected: current
                        ) { pickedId, _ in
                            let prev = stateRef.with { ($0.harness, $0.provider, $0.model) }
                            let defaultModel = items.first(where: { $0.id == pickedId })?.defaultModel
                            updateState { $0.harness = pickedId == "openprogram" ? "" : pickedId }
                            syncChat { $0.settings.harness = pickedId == "openprogram" ? "" : pickedId }
                            TelegramServer.shared.queue.async {
                                let world = TelegramServer.shared.world
                                guard !world.isDemo else { return }
                                var body: [String: Any] = ["harness": pickedId]
                                if pickedId != "openprogram", let def = defaultModel, !def.isEmpty {
                                    body["model"] = def
                                }
                                world.connection.http("/api/sessions/\(chatId)/harness", body: body) { raw in
                                    guard let res = raw as? [String: Any] else { return }
                                    if res["error"] != nil {
                                        updateState {
                                            $0.harness = prev.0
                                            $0.provider = prev.1
                                            $0.model = prev.2
                                        }
                                        syncChat {
                                            $0.settings.harness = prev.0
                                            $0.settings.provider = prev.1
                                            $0.settings.model = prev.2
                                        }
                                        return
                                    }
                                    let prov = (res["provider_override"] as? String) ?? (res["provider"] as? String)
                                    let mod = (res["model_override"] as? String) ?? (res["model"] as? String)
                                    let h = (res["harness"] as? String) ?? (pickedId == "openprogram" ? "" : pickedId)
                                    updateState {
                                        $0.harness = h
                                        if let prov { $0.provider = prov }
                                        if let mod { $0.model = mod }
                                    }
                                    syncChat {
                                        $0.settings.harness = h
                                        if let prov { $0.settings.provider = prov }
                                        if let mod { $0.settings.model = mod }
                                    }
                                }
                            }
                            popImpl?()
                        }
                        pushImpl?(picker)
                    }
                }
                if world.isDemo {
                    present([("openprogram", "OpenProgram", zh ? "内置" : "Built-in", nil), ("claude-code", "Claude Code", nil, nil), ("codex", "Codex CLI", nil, nil)])
                    return
                }
                world.request(["action": "list_harnesses", "session_id": chatId]) { _, data in
                    var items: [(id: String, name: String, subtitle: String?, defaultModel: String?)] = [
                        ("openprogram", "OpenProgram", zh ? "内置" : "Built-in", nil),
                    ]
                    for h in (data["harnesses"] as? [[String: Any]]) ?? [] {
                        guard let id = h["id"] as? String else { continue }
                        let installed = (h["installed"] as? Bool) ?? (h["available"] as? Bool) ?? false
                        guard installed else { continue }
                        let label = (h["label"] as? String) ?? (h["name"] as? String) ?? id
                        let version = (h["version"] as? String) ?? ""
                        let signedIn = (h["signedIn"] as? Bool) ?? true
                        let subtitle: String?
                        if !signedIn {
                            let notSigned = zh ? "未登录" : "Not signed in"
                            subtitle = version.isEmpty ? notSigned : "\(version) · \(notSigned)"
                        } else {
                            subtitle = version.isEmpty ? nil : version
                        }
                        let models = (h["models"] as? [[String: Any]]) ?? []
                        let defaultModel = (models.first(where: { ($0["default"] as? Bool) == true })?["id"] as? String)
                            ?? (models.first?["id"] as? String)
                        items.append((id, label, subtitle, defaultModel))
                    }
                    present(items)
                }
            }
        },
        pickModel: {
            TelegramServer.shared.queue.async {
                let world = TelegramServer.shared.world
                let present: ([(id: String, name: String, subtitle: String?)]) -> Void = { items in
                    DispatchQueue.main.async {
                        let current = stateRef.with {
                            $0.provider.isEmpty ? $0.model : "\($0.provider):\($0.model)"
                        }
                        let picker = makeOptionPickerController(
                            context: context,
                            title: zh ? "模型" : "Model",
                            options: items,
                            selected: current
                        ) { pickedId, _ in
                            let parts = pickedId.split(separator: ":", maxSplits: 1).map(String.init)
                            let prov = parts.count == 2 ? parts[0] : stateRef.with { $0.provider }
                            let mod = parts.count == 2 ? parts[1] : pickedId
                            let inferredHarness = TelegramWorld.harnessFromProvider(prov)
                            updateState {
                                $0.provider = prov
                                $0.model = mod
                                $0.harness = inferredHarness
                            }
                            syncChat {
                                $0.settings.provider = prov
                                $0.settings.model = mod
                                $0.settings.harness = inferredHarness
                            }
                            TelegramServer.shared.queue.async {
                                let world = TelegramServer.shared.world
                                guard !world.isDemo else { return }
                                var frame: [String: Any] = ["action": "switch_model", "session_id": chatId, "model": mod]
                                if !prov.isEmpty {
                                    frame["provider"] = prov
                                }
                                world.connection.send(frame)
                            }
                            popImpl?()
                        }
                        pushImpl?(picker)
                    }
                }
                if world.isDemo {
                    present([
                        ("anthropic:claude-opus-4-6", "Claude Opus 4.6", "Anthropic"),
                        ("anthropic:claude-sonnet-4-6", "Claude Sonnet 4.6", "Anthropic"),
                        ("openai:gpt-5.4", "GPT-5.4", "OpenAI"),
                        ("gemini:gemini-3-pro", "Gemini 3 Pro", "Google Gemini"),
                    ])
                    return
                }
                let activeHarness = stateRef.with { $0.harness }
                let loadStandardModels: ([(id: String, name: String, subtitle: String?)]) -> Void = { harnessItems in
                    world.requestByType(["action": "list_models"], expecting: "models_list") { raw in
                        let dict = (raw as? [String: Any]) ?? [:]
                        let provider = (dict["provider"] as? String) ?? ""
                        let models = (dict["models"] as? [String]) ?? []
                        let options: [(id: String, name: String, subtitle: String?)] = models.map { m in
                            let id = m.contains(":") || provider.isEmpty ? m : "\(provider):\(m)"
                            return (id, m, provider.isEmpty ? nil : provider)
                        }
                        world.connection.http("/api/providers/list") { listRaw in
                            var extra: [(id: String, name: String, subtitle: String?)] = []
                            if let list = (listRaw as? [String: Any])?["providers"] as? [[String: Any]] {
                                let configured = list.filter {
                                    ($0["configured"] as? Bool) == true && ($0["enabled"] as? Bool) != false
                                }.compactMap { item -> (id: String, label: String)? in
                                    guard let pid = (item["id"] as? String) ?? (item["name"] as? String), !pid.isEmpty else { return nil }
                                    return (pid, (item["label"] as? String) ?? pid)
                                }
                                if !configured.isEmpty {
                                    let group = DispatchGroup()
                                    let lock = NSLock()
                                    for prov in configured {
                                        group.enter()
                                        world.connection.http("/api/providers/\(prov.id)/models") { mRaw in
                                            let mList = (mRaw as? [String: Any])?["models"] as? [Any] ?? []
                                            var enabledChunk: [(id: String, name: String, subtitle: String?)] = []
                                            var allChunk: [(id: String, name: String, subtitle: String?)] = []
                                            for item in mList {
                                                if let s = item as? String {
                                                    allChunk.append(("\(prov.id):\(s)", s, prov.label))
                                                } else if let d = item as? [String: Any], let mid = d["id"] as? String {
                                                    let label = (d["name"] as? String) ?? mid
                                                    let entry = ("\(prov.id):\(mid)", label, prov.label)
                                                    allChunk.append(entry)
                                                    if (d["enabled"] as? Bool) == true {
                                                        enabledChunk.append(entry)
                                                    }
                                                }
                                            }
                                            let chosen = enabledChunk.isEmpty ? allChunk : enabledChunk
                                            lock.lock()
                                            extra.append(contentsOf: chosen)
                                            lock.unlock()
                                            group.leave()
                                        }
                                    }
                                    group.notify(queue: .main) {
                                        var seen = Set<String>()
                                        var merged: [(id: String, name: String, subtitle: String?)] = []
                                        for opt in harnessItems + extra + options where !seen.contains(opt.id) {
                                            seen.insert(opt.id)
                                            merged.append(opt)
                                        }
                                        present(merged)
                                    }
                                    return
                                }
                            }
                            var seen = Set<String>()
                            var merged: [(id: String, name: String, subtitle: String?)] = []
                            for opt in harnessItems + options where !seen.contains(opt.id) {
                                seen.insert(opt.id)
                                merged.append(opt)
                            }
                            present(merged)
                        }
                    }
                }
                if !activeHarness.isEmpty && activeHarness != "openprogram" {
                    world.request(["action": "list_harnesses", "session_id": chatId]) { _, hData in
                        var hItems: [(id: String, name: String, subtitle: String?)] = []
                        for h in (hData["harnesses"] as? [[String: Any]]) ?? [] {
                            guard (h["id"] as? String) == activeHarness,
                                  let hProv = h["provider"] as? String, !hProv.isEmpty else { continue }
                            let hLabel = (h["label"] as? String) ?? activeHarness
                            for m in (h["models"] as? [[String: Any]]) ?? [] {
                                guard let mid = m["id"] as? String, !mid.isEmpty else { continue }
                                let mLabel = (m["label"] as? String) ?? (m["name"] as? String) ?? mid
                                hItems.append(("\(hProv):\(mid)", mLabel, hLabel))
                            }
                        }
                        loadStandardModels(hItems)
                    }
                } else {
                    loadStandardModels([])
                }
            }
        },
        pickAgent: {
            TelegramServer.shared.queue.async {
                let agents = TelegramServer.shared.world.agents.map { ($0.id, $0.name, $0.about.isEmpty ? nil : $0.about) }
                DispatchQueue.main.async {
                    let picker = makeOptionPickerController(
                        context: context,
                        title: zh ? "智能体" : "Agent",
                        options: agents,
                        selected: stateRef.with { $0.agentId }
                    ) { pickedId, pickedName in
                        updateState {
                            $0.agentId = pickedId
                            $0.agentName = pickedName
                        }
                        syncChat { $0.agent = pickedId }
                        TelegramServer.shared.queue.async {
                            let world = TelegramServer.shared.world
                            guard !world.isDemo else { return }
                            world.connection.http("/api/sessions/\(chatId)/agent", body: ["agent_id": pickedId]) { _ in }
                        }
                        popImpl?()
                    }
                    pushImpl?(picker)
                }
            }
        },
        pickThinking: {
            let options: [(id: String, name: String, subtitle: String?)] = [
                ("default", zh ? "默认" : "Default", nil),
                ("off", zh ? "关闭" : "Off", nil),
                ("low", zh ? "低" : "Low", nil),
                ("medium", zh ? "中" : "Medium", nil),
                ("high", zh ? "高" : "High", nil),
                ("max", zh ? "最高" : "Max", nil),
            ]
            let picker = makeOptionPickerController(
                context: context,
                title: zh ? "思考强度" : "Thinking Effort",
                options: options,
                selected: stateRef.with { $0.thinkingEffort }
            ) { pickedId, _ in
                updateState { $0.thinkingEffort = pickedId }
                syncChat { $0.settings.thinkingEffort = pickedId }
                if pickedId == "default" {
                    saveBranchSetting(["reset_fields": ["thinking_effort"]])
                } else {
                    saveBranchSetting(["thinking_effort": pickedId])
                }
                popImpl?()
            }
            pushImpl?(picker)
        },
        pickPermission: {
            let options: [(id: String, name: String, subtitle: String?)] = [
                ("ask", zh ? "每次询问" : "Ask", nil),
                ("acceptEdits", zh ? "自动接受编辑" : "Accept Edits", nil),
                ("plan", zh ? "规划模式（只读）" : "Plan (Read-only)", nil),
                ("auto", zh ? "自动审批" : "Auto Approve", nil),
                ("bypass", zh ? "完全访问" : "Bypass Permissions", zh ? "无审批限制" : "No approval prompts"),
            ]
            let current = normalizePermissionKey(stateRef.with { $0.permissionMode })
            let picker = makeOptionPickerController(
                context: context,
                title: zh ? "权限模式" : "Permissions",
                options: options,
                selected: current
            ) { pickedId, _ in
                let curVersion = stateRef.with { $0.permissionVersion }
                updateState { $0.permissionMode = pickedId }
                syncChat { $0.settings.permissionMode = pickedId }
                sendPermission(mode: pickedId, expectedVersion: curVersion, retried: false)
                popImpl?()
            }
            pushImpl?(picker)
        },
        toggleWebSearch: { val in
            updateState { $0.webSearch = val }
            syncChat { $0.settings.webSearch = val }
            saveBranchSetting(["web_search": val])
        },
        toggleFastMode: { val in
            updateState { $0.fastMode = val }
            syncChat { $0.settings.fastMode = val }
            saveBranchSetting(["service_tier": val ? "priority" : "default"])
        },
        toggleSandbox: { val in
            updateState { $0.sandboxEnabled = val }
            syncChat { $0.settings.sandboxEnabled = val }
            TelegramServer.shared.queue.async {
                let world = TelegramServer.shared.world
                guard !world.isDemo else { return }
                world.connection.send(["action": "set_sandbox", "session_id": chatId, "sandbox_enabled": val])
            }
        },
        toggleUnattended: { val in
            updateState { $0.unattended = val }
            syncChat { $0.settings.unattended = val }
            TelegramServer.shared.queue.async {
                let world = TelegramServer.shared.world
                guard !world.isDemo else { return }
                world.connection.send(["action": "set_attended", "session_id": chatId, "attended": !val])
            }
        },
        share: { OpenProgramHooksSetup.share(chatId: chatId) },
        export: { OpenProgramHooksSetup.export(chatId: chatId) }
    )

    let signal = combineLatest(queue: .mainQueue(), context.sharedContext.presentationData, stateValue.get())
    |> map { presentationData, state -> (ItemListControllerState, (ItemListNodeState, Any)) in
        var entries: [TurnSettingsEntry] = []
        entries.append(.modelHeader(zh ? "模型与智能体" : "MODEL & AGENT"))
        entries.append(.harness(zh ? "执行器" : "Harness", state.harness.isEmpty ? "OpenProgram" : state.harness))
        let modelLabel = state.model.isEmpty ? (zh ? "默认" : "Default") : state.model
        entries.append(.model(zh ? "模型" : "Model", modelLabel))
        entries.append(.agent(zh ? "智能体" : "Agent", state.agentName))

        entries.append(.behaviorHeader(zh ? "运行控制" : "EXECUTION"))
        entries.append(.thinking(zh ? "思考强度" : "Thinking", labelForThinking(state.thinkingEffort, zh: zh)))
        entries.append(.permission(zh ? "权限模式" : "Permissions", labelForPermission(state.permissionMode, zh: zh)))

        entries.append(.togglesHeader(zh ? "能力开关" : "OPTIONS"))
        entries.append(.webSearch(zh ? "网页搜索" : "Web Search", state.webSearch))
        entries.append(.fastMode(zh ? "快速模式" : "Fast Mode", state.fastMode))
        entries.append(.sandbox(zh ? "沙盒隔离" : "Sandbox", state.sandboxEnabled, state.sandboxAvailable))
        entries.append(.unattended(zh ? "无人值守" : "Unattended", state.unattended))

        entries.append(.share(zh ? "用链接分享…" : "Share by Link…"))
        entries.append(.export(zh ? "导出…" : "Export…"))

        let controllerState = ItemListControllerState(
            presentationData: ItemListPresentationData(presentationData),
            title: .text(zh ? "对话设置" : "Turn Settings"),
            leftNavigationButton: nil,
            rightNavigationButton: nil,
            backNavigationButton: ItemListBackButton(title: presentationData.strings.Common_Back)
        )
        let listState = ItemListNodeState(
            presentationData: ItemListPresentationData(presentationData),
            entries: entries,
            style: .blocks,
            animateChanges: true
        )
        return (controllerState, (listState, arguments))
    }

    let controller = ItemListController(context: context, state: signal)
    pushImpl = { [weak controller] next in
        controller?.push(next)
    }
    popImpl = { [weak controller] in
        controller?.navigationController?.popViewController(animated: true)
    }
    return controller
}

private func labelForThinking(_ value: String, zh: Bool) -> String {
    switch value {
    case "off": return zh ? "关闭" : "Off"
    case "low": return zh ? "低" : "Low"
    case "medium": return zh ? "中" : "Medium"
    case "high": return zh ? "高" : "High"
    case "max": return zh ? "最高" : "Max"
    default: return zh ? "默认" : "Default"
    }
}

private func normalizePermissionKey(_ value: String) -> String {
    switch value.lowercased() {
    case "ask", "default": return "ask"
    case "acceptedits", "accept_edits": return "acceptEdits"
    case "plan": return "plan"
    case "auto": return "auto"
    case "bypass", "full_access": return "bypass"
    default: return "bypass"
    }
}

private func labelForPermission(_ value: String, zh: Bool) -> String {
    switch normalizePermissionKey(value) {
    case "acceptEdits": return zh ? "自动编辑" : "Accept Edits"
    case "plan": return zh ? "规划模式" : "Plan"
    case "auto": return zh ? "自动审批" : "Auto"
    case "bypass": return zh ? "完全访问" : "Bypass"
    default: return zh ? "每次询问" : "Ask"
    }
}

private enum OptionPickerSection: Int32 {
    case list
}

private struct OptionPickerEntry: ItemListNodeEntry {
    let index: Int
    let id: String
    let title: String
    let subtitle: String?
    let checked: Bool
    let select: (String, String) -> Void

    var section: ItemListSectionId { return OptionPickerSection.list.rawValue }
    var stableId: String { return self.id }

    static func ==(lhs: OptionPickerEntry, rhs: OptionPickerEntry) -> Bool {
        return lhs.id == rhs.id && lhs.title == rhs.title && lhs.subtitle == rhs.subtitle && lhs.checked == rhs.checked
    }

    static func <(lhs: OptionPickerEntry, rhs: OptionPickerEntry) -> Bool {
        return lhs.index < rhs.index
    }

    func item(presentationData: ItemListPresentationData, arguments: Any) -> ListViewItem {
        return ItemListCheckboxItem(
            presentationData: presentationData,
            systemStyle: .glass,
            title: self.title,
            subtitle: self.subtitle,
            style: .right,
            checked: self.checked,
            zeroSeparatorInsets: false,
            sectionId: self.section,
            action: {
                self.select(self.id, self.title)
            }
        )
    }
}

func makeOptionPickerController(
    context: AccountContext,
    title: String,
    options: [(id: String, name: String, subtitle: String?)],
    selected: String,
    onSelect: @escaping (String, String) -> Void
) -> ViewController {
    let signal = context.sharedContext.presentationData
    |> map { presentationData -> (ItemListControllerState, (ItemListNodeState, Any)) in
        let entries = options.enumerated().map { index, opt in
            OptionPickerEntry(
                index: index,
                id: opt.id,
                title: opt.name,
                subtitle: opt.subtitle,
                checked: opt.id == selected,
                select: onSelect
            )
        }
        let controllerState = ItemListControllerState(
            presentationData: ItemListPresentationData(presentationData),
            title: .text(title),
            leftNavigationButton: nil,
            rightNavigationButton: nil,
            backNavigationButton: ItemListBackButton(title: presentationData.strings.Common_Back)
        )
        let listState = ItemListNodeState(
            presentationData: ItemListPresentationData(presentationData),
            entries: entries,
            style: .blocks,
            animateChanges: false
        )
        return (controllerState, (listState, ()))
    }
    return ItemListController(context: context, state: signal)
}
