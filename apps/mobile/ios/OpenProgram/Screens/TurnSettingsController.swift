import AccountContext
import Display
import Foundation
import ItemListUI
import PresentationDataUtils
import SwiftSignalKit
import TelegramPresentationData
import UIKit

enum TurnSettingsTarget {
    case chat(TelegramWorld.Chat)
    case draft(row: TelegramCatalogue.Row, world: TelegramWorld)

    var world: TelegramWorld {
        switch self {
        case let .chat(chat):
            return chat.world
        case let .draft(_, world):
            return world
        }
    }

    var isDraft: Bool {
        if case .draft = self {
            return true
        }
        return false
    }

    var allowsAgentPick: Bool {
        switch self {
        case .chat:
            return true
        case let .draft(row, _):
            if case .forum = row {
                return true
            }
            return false
        }
    }
}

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

    init(settings: TelegramWorld.Chat.ChatSettings, agentId: String, agentName: String) {
        self.settings = settings
        self.agentId = agentId
        self.agentName = agentName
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
    case worktree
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
    case worktreeHeader(String)
    case worktree(String, String)
    case worktreeFooter(String)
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
        case .worktreeHeader, .worktree, .worktreeFooter:
            return TurnSettingsSection.worktree.rawValue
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
        case .worktreeHeader: return 25
        case .worktree: return 26
        case .worktreeFooter: return 27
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
        case let .modelHeader(title), let .behaviorHeader(title), let .togglesHeader(title), let .worktreeHeader(title):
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
        case let .worktree(title, value):
            return ItemListDisclosureItem(presentationData: presentationData, systemStyle: .glass, title: title, label: value, sectionId: self.section, style: .blocks, disclosureStyle: .none, action: nil)
        case let .worktreeFooter(text):
            return ItemListTextItem(presentationData: presentationData, text: .plain(text), sectionId: self.section)
        case let .share(title):
            return ItemListDisclosureItem(presentationData: presentationData, systemStyle: .glass, title: title, label: "", sectionId: self.section, style: .blocks, action: { args.share() })
        case let .export(title):
            return ItemListDisclosureItem(presentationData: presentationData, systemStyle: .glass, title: title, label: "", sectionId: self.section, style: .blocks, action: { args.export() })
        }
    }
}

func makeTurnSettingsController(context: AccountContext, chat: TelegramWorld.Chat, initial: TurnSettingsState, modal: Bool = false) -> ViewController {
    return makeTurnSettingsController(context: context, target: .chat(chat), initial: initial, modal: modal)
}

func makeTurnSettingsController(context: AccountContext, target: TurnSettingsTarget, initial: TurnSettingsState, modal: Bool = false) -> ViewController {
    let world = target.world
    let queue = TelegramServer.shared.queue
    let zh = TelegramCatalogue.zh
    let stateRef = Atomic<TurnSettingsState>(value: initial)
    let stateValue = ValuePromise<TurnSettingsState>(initial, ignoreRepeated: true)
    var pushImpl: ((ViewController) -> Void)?
    var popImpl: (() -> Void)?
    var dismissImpl: (() -> Void)?

    func show(_ state: TurnSettingsState) {
        _ = stateRef.swap(state)
        stateValue.set(state)
    }

    func currentTargetState() -> TurnSettingsState {
        switch target {
        case let .chat(chat):
            return TurnSettingsState(chat)
        case let .draft(row, fallbackWorld):
            if let draft = world.catalogue.draftState(for: row) {
                let agentName = draft.world.agent(draft.agentId)?.name ?? (draft.agentId.isEmpty ? "OpenProgram" : draft.agentId)
                return TurnSettingsState(settings: draft.settings, agentId: draft.agentId, agentName: agentName)
            }
            return TurnSettingsState(settings: fallbackWorld.defaultSettings, agentId: "", agentName: "OpenProgram")
        }
    }

    /// Called on the server's queue: what the chat or new-chat draft says now.
    let changed: () -> Void = {
        let state = currentTargetState()
        DispatchQueue.main.async {
            show(state)
        }
    }

    func choose(_ choice: TelegramChoice) {
        queue.async {
            switch target {
            case let .chat(chat):
                world.choose(choice, for: chat, changed: changed)
            case let .draft(row, _):
                world.catalogue.chooseDraft(choice, for: row)
                changed()
            }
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
        switch target {
        case let .chat(chat):
            world.readSettings(of: chat, changed: changed)
            world.readWorktrees(of: chat, changed: changed)
        case let .draft(row, _):
            world.readDefaultSettings {
                world.catalogue.refreshDraftGlance(for: row)
                changed()
            }
        }
    }

    let arguments = TurnSettingsArguments(
        pickHarness: {
            let current = stateRef.with { $0.settings.harness }
            pick(zh ? "执行器 (Harness)" : "Harness", selected: current.isEmpty ? TelegramHarnessOption.none : current) { found in
                let handle: ([TelegramHarnessOption]?) -> Void = { harnesses in
                    found((harnesses ?? []).map { harness in
                        let detail = harness.id == TelegramHarnessOption.none ? [zh ? "内置" : "Built-in"] : [harness.version, harness.signedIn ? "" : zh ? "未登录" : "Not signed in"]
                        return PickerOption(id: harness.id, name: harness.name, subtitle: detail.filter { !$0.isEmpty }.joined(separator: " · ")) {
                            choose(.harness(id: harness.id, provider: harness.first?.provider ?? "", model: harness.first?.id ?? "", efforts: harness.first?.efforts ?? []))
                        }
                    })
                }
                switch target {
                case let .chat(chat):
                    world.readHarnesses(for: chat, completion: handle)
                case .draft:
                    world.readHarnesses(sessionId: "", completion: handle)
                }
            }
        },
        pickModel: {
            let snapshot = stateRef.with { $0.settings }
            pick(zh ? "模型" : "Model", selected: "\(snapshot.provider):\(snapshot.model)") { found in
                let handle: ([TelegramModelOption], Bool) -> Void = { models, complete in
                    guard complete || !models.isEmpty else {
                        return
                    }
                    found(models.map { model in
                        PickerOption(id: model.key, name: model.name, subtitle: model.source) {
                            choose(.model(provider: model.provider, id: model.id, efforts: model.efforts))
                        }
                    })
                }
                switch target {
                case let .chat(chat):
                    world.readModels(for: chat, handle)
                case .draft:
                    world.readModels(sessionId: "", harness: snapshot.harness, handle)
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
                let handle: ([String]?) -> Void = { levels in
                    // The level that is set is in the list, whichever the model names.
                    let named = ["default"] + (levels ?? [])
                    found((named.contains(current) ? named : named + [current]).map { level in
                        PickerOption(id: level, name: label(level)) { choose(.effort(level)) }
                    })
                }
                switch target {
                case let .chat(chat):
                    world.readEfforts(of: chat, completion: handle)
                case let .draft(row, _):
                    world.readEfforts(sessionId: nil, choices: world.catalogue.draftChoices(for: row), completion: handle)
                }
            }
        },
        pickPermission: {
            let settings = stateRef.with { $0.settings }
            let options = TelegramPermissionModes.offered(current: settings.permissionMode, harness: settings.harness, zh: zh).map { mode in
                PickerOption(id: mode.id, name: mode.name) { choose(.permission(mode.id)) }
            }
            let current = TelegramPermissionModes.shown(settings.permissionMode, harness: settings.harness)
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
        share: {
            if case let .chat(chat) = target {
                OpenProgramHooksSetup.share(chat.id, on: world)
            }
        },
        export: {
            if case let .chat(chat) = target {
                OpenProgramHooksSetup.export(chat.id, on: world)
            }
        }
    )

    let signal = combineLatest(queue: .mainQueue(), context.sharedContext.presentationData, stateValue.get())
    |> map { presentationData, shown -> (ItemListControllerState, (ItemListNodeState, Any)) in
        let state = shown.settings
        var entries: [TurnSettingsEntry] = []
        entries.append(.modelHeader(zh ? "模型与 Agent" : "MODEL & AGENT"))
        entries.append(.harness(zh ? "执行器" : "Harness", state.harness.isEmpty ? "OpenProgram" : state.harness))
        let modelLabel = state.model.isEmpty ? (zh ? "默认" : "Default") : TelegramModelOption.label(provider: state.provider, model: state.model, zh: zh)
        entries.append(.model(zh ? "模型" : "Model", modelLabel))
        if target.allowsAgentPick {
            entries.append(.agent(zh ? "Agent" : "Agent", shown.agentName))
        }

        entries.append(.behaviorHeader(zh ? "运行控制" : "EXECUTION"))
        entries.append(.thinking(zh ? "思考强度" : "Thinking", labelForThinking(state.thinkingEffort, zh: zh)))
        entries.append(.permission(zh ? "权限模式" : "Permissions", labelForPermission(state.permissionMode, harness: state.harness, zh: zh, isDraft: target.isDraft)))

        entries.append(.togglesHeader(zh ? "能力开关" : "OPTIONS"))
        entries.append(.webSearch(zh ? "网页搜索" : "Web Search", state.webSearch))
        entries.append(.fastMode(zh ? "快速模式" : "Fast Mode", state.fastMode))
        entries.append(.sandbox(zh ? "沙盒隔离" : "Sandbox", state.sandboxEnabled, state.sandboxAvailable))
        entries.append(.unattended(zh ? "无人值守" : "Unattended", state.unattended))

        if let worktree = state.worktree {
            entries.append(.worktreeHeader(zh ? "工作树" : "WORKTREE"))
            entries.append(.worktree(
                zh ? "工作树" : "Worktree",
                worktree.name.isEmpty ? (zh ? "工作目录" : "Checkout") : worktree.name
            ))
            let footer: String
            if worktree.name.isEmpty {
                footer = zh ? "这个分支直接在 \(worktree.repository) 里工作。" : "This branch works in \(worktree.repository)."
            } else {
                footer = worktree.path + "\n" + (zh
                    ? "\(worktree.repository) 的分支 \(worktree.branch)。合并前工作目录保持不动。"
                    : "Branch \(worktree.branch) of \(worktree.repository). The checkout is untouched until you merge.")
            }
            entries.append(.worktreeFooter(footer))
        }

        if !target.isDraft {
            entries.append(.share(zh ? "用链接分享…" : "Share by Link…"))
            entries.append(.export(zh ? "导出…" : "Export…"))
        }

        let leftNavigationButton = modal ? ItemListNavigationButton(content: .icon(.close), style: .regular, enabled: true, action: {
            dismissImpl?()
        }) : nil

        let controllerState = ItemListControllerState(
            presentationData: ItemListPresentationData(presentationData),
            title: .text(zh ? "对话设置" : "Turn Settings"),
            leftNavigationButton: leftNavigationButton,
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
    if modal {
        controller.navigationPresentation = .modal
        controller.supportedOrientations = ViewControllerSupportedOrientations(regularSize: .all, compactSize: .portrait)
    }
    dismissImpl = { [weak controller] in
        controller?.dismiss()
    }
    pushImpl = { [weak controller] next in
        // A second tap before the list is there opens it once.
        if let controller, controller.navigationController?.topViewController === controller {
            controller.push(next)
        }
    }
    popImpl = { [weak controller] in
        // Not this screen itself, and never after this screen left the stack (e.g. modal dismissed while loading).
        if let controller,
           let navigation = controller.navigationController,
           navigation.viewControllers.contains(where: { $0 === controller }),
           navigation.topViewController !== controller {
            navigation.popViewController(animated: true)
        }
    }
    return controller
}

func labelForThinking(_ value: String, zh: Bool) -> String {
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

func labelForPermission(_ value: String, harness: String, zh: Bool, isDraft: Bool = false) -> String {
    if value.isEmpty {
        return isDraft ? (zh ? "默认" : "Default") : (zh ? "未知" : "Unknown")
    }
    return TelegramPermissionModes.name(of: value, harness: harness, zh: zh)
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
