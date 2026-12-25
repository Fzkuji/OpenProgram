import AccountContext
import Display
import Foundation
import ItemListUI
import PresentationDataUtils
import SwiftSignalKit
import TelegramPresentationData
import UIKit

struct TurnSettingsState: Equatable {
    var settings: TelegramWorld.Chat.ChatSettings
    var agentId: String
    var agentName: String

    /// Made on the server's queue.
    init(_ chat: TelegramWorld.Chat) {
        self.settings = chat.settings
        self.agentId = chat.agent
        self.agentName = chat.world.agent(chat.agent)?.name ?? (chat.agent.isEmpty ? "OpenProgram" : chat.agent)
    }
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

func makeTurnSettingsController(context: AccountContext, chat: TelegramWorld.Chat, initial: TurnSettingsState) -> ViewController {
    let world = chat.world
    let queue = TelegramServer.shared.queue
    let zh = TelegramCatalogue.zh
    let stateRef = Atomic<TurnSettingsState>(value: initial)
    let stateValue = ValuePromise<TurnSettingsState>(initial, ignoreRepeated: true)
    var pushImpl: ((ViewController) -> Void)?
    var popImpl: (() -> Void)?

    func show(_ state: TurnSettingsState) {
        _ = stateRef.swap(state)
        stateValue.set(state)
    }

    /// Called on the server's queue: what the chat says now.
    let changed: () -> Void = {
        let state = TurnSettingsState(chat)
        DispatchQueue.main.async {
            show(state)
        }
    }

    func choose(_ choice: TelegramChoice) {
        queue.async {
            world.choose(choice, for: chat, changed: changed)
        }
    }

    /// A switch has moved already: it is shown so, and back if the choice does not stand.
    func turn(_ choice: TelegramChoice, _ apply: (inout TelegramWorld.Chat.ChatSettings) -> Void) {
        var state = stateRef.with { $0 }
        apply(&state.settings)
        show(state)
        choose(choice)
    }

    func label(_ level: String) -> String {
        return labelForThinking(level, zh: zh)
    }

    /// Shows a list the computer gives, and what it has given of it so far. While
    /// the computer is away there is none, and the person is told that.
    func pick(_ title: String, selected: String, _ read: @escaping (_ found: @escaping ([PickerOption]?) -> Void) -> Void) {
        queue.async {
            if let absence = world.catalogue.absence(of: world, seen: false) {
                world.catalogue.tell(absence + (zh ? "。" : "."))
                return
            }
            let options = Promise<[PickerOption]?>(nil)
            DispatchQueue.main.async {
                pushImpl?(makeOptionPickerController(context: context, title: title, options: options.get(), selected: selected) { _ in popImpl?() })
            }
            read { found in
                DispatchQueue.main.async {
                    options.set(.single(found))
                    if let found, found.isEmpty {
                        popImpl?()
                    }
                }
                if let found, found.isEmpty {
                    world.catalogue.tell(zh ? "电脑没有给出可选项。" : "The computer gave nothing to choose from.")
                }
            }
        }
    }

    queue.async {
        world.readSettings(of: chat, changed: changed)
    }

    let arguments = TurnSettingsArguments(
        pickHarness: {
            let current = stateRef.with { $0.settings.harness }
            pick(zh ? "执行器 (Harness)" : "Harness", selected: current.isEmpty ? TelegramHarnessOption.none : current) { found in
                world.readHarnesses(for: chat) { harnesses in
                    found((harnesses ?? []).map { harness in
                        let detail = harness.id == TelegramHarnessOption.none ? [zh ? "内置" : "Built-in"] : [harness.version, harness.signedIn ? "" : zh ? "未登录" : "Not signed in"]
                        return PickerOption(id: harness.id, name: harness.name, subtitle: detail.filter { !$0.isEmpty }.joined(separator: " · ")) {
                            choose(.harness(id: harness.id, provider: harness.first?.provider ?? "", model: harness.first?.id ?? "", efforts: harness.first?.efforts ?? []))
                        }
                    })
                }
            }
        },
        pickModel: {
            pick(zh ? "模型" : "Model", selected: stateRef.with { "\($0.settings.provider):\($0.settings.model)" }) { found in
                world.readModels(for: chat) { models, complete in
                    guard complete || !models.isEmpty else {
                        return
                    }
                    found(models.map { model in
                        PickerOption(id: model.key, name: model.name, subtitle: model.source) {
                            choose(.model(provider: model.provider, id: model.id, efforts: model.efforts))
                        }
                    })
                }
            }
        },
        pickAgent: {
            queue.async {
                let options = world.agents.map { agent in
                    PickerOption(id: agent.id, name: agent.name, subtitle: agent.about) { choose(.agent(agent.id)) }
                }
                DispatchQueue.main.async {
                    pushImpl?(makeOptionPickerController(context: context, title: zh ? "Agent" : "Agent", options: .single(options), selected: stateRef.with { $0.agentId }) { _ in popImpl?() })
                }
            }
        },
        pickThinking: {
            let current = stateRef.with { $0.settings.thinkingEffort }
            pick(zh ? "思考强度" : "Thinking Effort", selected: current) { found in
                world.readEfforts(of: chat) { levels in
                    // The level that is set is in the list, whichever the model names.
                    let named = ["default"] + (levels ?? [])
                    found((named.contains(current) ? named : named + [current]).map { level in
                        PickerOption(id: level, name: label(level)) { choose(.effort(level)) }
                    })
                }
            }
        },
        pickPermission: {
            let options = [
                ("ask", zh ? "每次询问" : "Ask"),
                ("acceptEdits", zh ? "自动接受编辑" : "Accept Edits"),
                ("plan", zh ? "规划模式（只读）" : "Plan (Read-only)"),
                ("auto", zh ? "自动审批" : "Auto Approve"),
                ("bypass", zh ? "完全访问" : "Bypass Permissions"),
            ].map { mode, name in
                PickerOption(id: mode, name: name, subtitle: mode == "bypass" ? (zh ? "无审批限制" : "No approval prompts") : nil) { choose(.permission(mode)) }
            }
            let current = normalizePermissionKey(stateRef.with { $0.settings.permissionMode })
            pushImpl?(makeOptionPickerController(context: context, title: zh ? "权限模式" : "Permissions", options: .single(options), selected: current) { _ in popImpl?() })
        },
        toggleWebSearch: { on in
            turn(.webSearch(on)) { $0.webSearch = on }
        },
        toggleFastMode: { on in
            turn(.fast(on)) { $0.fastMode = on }
        },
        toggleSandbox: { on in
            turn(.sandbox(on)) { $0.sandboxEnabled = on }
        },
        toggleUnattended: { on in
            turn(.unattended(on)) { $0.unattended = on }
        },
        share: { OpenProgramHooksSetup.share(chat.id, on: world) },
        export: { OpenProgramHooksSetup.export(chat.id, on: world) }
    )

    let signal = combineLatest(queue: .mainQueue(), context.sharedContext.presentationData, stateValue.get())
    |> map { presentationData, shown -> (ItemListControllerState, (ItemListNodeState, Any)) in
        let state = shown.settings
        var entries: [TurnSettingsEntry] = []
        entries.append(.modelHeader(zh ? "模型与 Agent" : "MODEL & AGENT"))
        entries.append(.harness(zh ? "执行器" : "Harness", state.harness.isEmpty ? "OpenProgram" : state.harness))
        let modelLabel = state.model.isEmpty ? (zh ? "默认" : "Default") : state.model
        entries.append(.model(zh ? "模型" : "Model", modelLabel))
        entries.append(.agent(zh ? "Agent" : "Agent", shown.agentName))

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
        // A second tap before the list is there opens it once.
        if let controller, controller.navigationController?.topViewController === controller {
            controller.push(next)
        }
    }
    popImpl = { [weak controller] in
        // Not this screen itself, when the person went back meanwhile.
        if let controller, let navigation = controller.navigationController, navigation.topViewController !== controller {
            navigation.popViewController(animated: true)
        }
    }
    return controller
}

private func labelForThinking(_ value: String, zh: Bool) -> String {
    switch value {
    case "default": return zh ? "默认" : "Default"
    case "off": return zh ? "关闭" : "Off"
    case "minimal": return zh ? "最低" : "Minimal"
    case "low": return zh ? "低" : "Low"
    case "medium": return zh ? "中" : "Medium"
    case "high": return zh ? "高" : "High"
    case "xhigh": return zh ? "很高" : "Extra High"
    case "max": return zh ? "最高" : "Max"
    default: return value
    }
}

private func normalizePermissionKey(_ value: String) -> String {
    switch value.lowercased() {
    case "ask", "default": return "ask"
    case "acceptedits", "accept_edits": return "acceptEdits"
    case "bypass", "full_access": return "bypass"
    default: return value
    }
}

private func labelForPermission(_ value: String, zh: Bool) -> String {
    switch normalizePermissionKey(value) {
    case "ask": return zh ? "每次询问" : "Ask"
    case "acceptEdits": return zh ? "自动编辑" : "Accept Edits"
    case "plan": return zh ? "规划模式" : "Plan"
    case "auto": return zh ? "自动审批" : "Auto"
    case "bypass": return zh ? "完全访问" : "Bypass"
    case "": return zh ? "未知" : "Unknown"
    default: return value
    }
}

private enum OptionPickerSection: Int32 {
    case list
}

/// One line of a list to choose from. `choose` is run when it is tapped.
struct PickerOption {
    let id: String
    let name: String
    var subtitle: String?
    var choose: () -> Void = {}
}

private struct OptionPickerEntry: ItemListNodeEntry {
    let index: Int
    let option: PickerOption
    /// The text under the options, which is no option itself.
    var isFooter = false
    let checked: Bool
    let select: (PickerOption) -> Void

    var section: ItemListSectionId { return OptionPickerSection.list.rawValue }
    var stableId: String { return self.isFooter ? "footer" : "option \(self.option.id)" }

    static func ==(lhs: OptionPickerEntry, rhs: OptionPickerEntry) -> Bool {
        return lhs.index == rhs.index && lhs.option.id == rhs.option.id && lhs.option.name == rhs.option.name && lhs.option.subtitle == rhs.option.subtitle && lhs.checked == rhs.checked
    }

    static func <(lhs: OptionPickerEntry, rhs: OptionPickerEntry) -> Bool {
        return lhs.index < rhs.index
    }

    func item(presentationData: ItemListPresentationData, arguments: Any) -> ListViewItem {
        if self.isFooter {
            return ItemListTextItem(presentationData: presentationData, text: .plain(self.option.name), sectionId: self.section)
        }
        return ItemListCheckboxItem(
            presentationData: presentationData,
            systemStyle: .glass,
            title: self.option.name,
            subtitle: self.option.subtitle.flatMap { $0.isEmpty ? nil : $0 },
            style: .right,
            checked: self.checked,
            zeroSeparatorInsets: false,
            sectionId: self.section,
            action: {
                self.option.choose()
                self.select(self.option)
            }
        )
    }
}

/// A list to choose from; while `options` gives nil, as one that loads.
func makeOptionPickerController(
    context: AccountContext,
    title: String,
    options: Signal<[PickerOption]?, NoError>,
    selected: String,
    footer: String = "",
    onSelect: @escaping (PickerOption) -> Void
) -> ViewController {
    let signal = combineLatest(queue: .mainQueue(), context.sharedContext.presentationData, options)
    |> map { presentationData, options -> (ItemListControllerState, (ItemListNodeState, Any)) in
        var entries = (options ?? []).enumerated().map { index, option in
            OptionPickerEntry(index: index, option: option, checked: option.id == selected, select: onSelect)
        }
        if !footer.isEmpty {
            entries.append(OptionPickerEntry(index: entries.count, option: PickerOption(id: "footer", name: footer), isFooter: true, checked: false, select: { _ in }))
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
            emptyStateItem: options == nil ? ItemListLoadingIndicatorEmptyStateItem(theme: presentationData.theme) : nil,
            animateChanges: false
        )
        return (controllerState, (listState, ()))
    }
    return ItemListController(context: context, state: signal)
}
