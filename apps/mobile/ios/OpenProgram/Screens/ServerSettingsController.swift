import AccountContext
import AlertComponent
import AlertInputFieldComponent
import ComponentFlow
import Display
import Foundation
import ItemListUI
import PresentationDataUtils
import SettingsUI
import SwiftSignalKit
import TelegramPresentationData
import UIKit

private struct ServerSettingsState: Equatable {
    var loading: Bool = true
    var title: String?
    /// Why the computer cannot be asked; nil while it is connected.
    var absence: String?
    var rows: [ComputerSetting] = []
    var error: String?
}

private final class ServerSettingsArguments {
    let toggle: (ComputerSetting, Bool) -> Void
    let edit: (ComputerSetting) -> Void
    let computers = MetaDisposable()

    init(
        toggle: @escaping (ComputerSetting, Bool) -> Void,
        edit: @escaping (ComputerSetting) -> Void
    ) {
        self.toggle = toggle
        self.edit = edit
    }

    deinit {
        self.computers.dispose()
    }
}

private enum ServerSettingsEntry: ItemListNodeEntry {
    case loading(String)
    case error(String)
    case header(sectionId: Int32, title: String)
    case toggle(sectionId: Int32, index: Int, row: ComputerSetting)
    case disclosure(sectionId: Int32, index: Int, row: ComputerSetting)

    var section: ItemListSectionId {
        switch self {
        case .loading, .error:
            return 1
        case let .header(sectionId, _), let .toggle(sectionId, _, _), let .disclosure(sectionId, _, _):
            return sectionId
        }
    }

    var stableId: String {
        switch self {
        case .loading: return "loading"
        case .error: return "error"
        case let .header(sectionId, _): return "header_\(sectionId)"
        case let .toggle(_, _, row): return "toggle_\(row.key)"
        case let .disclosure(_, _, row): return "row_\(row.key)"
        }
    }

    static func <(lhs: ServerSettingsEntry, rhs: ServerSettingsEntry) -> Bool {
        if lhs.section != rhs.section {
            return lhs.section < rhs.section
        }
        return lhs.sortRank < rhs.sortRank
    }

    private var sortRank: Int {
        switch self {
        case .loading: return 0
        case .error: return 1
        case .header: return 0
        case let .toggle(_, index, _): return 10 + index
        case let .disclosure(_, index, _): return 10 + index
        }
    }

    func item(presentationData: ItemListPresentationData, arguments: Any) -> ListViewItem {
        let args = arguments as! ServerSettingsArguments
        switch self {
        case let .loading(text):
            return ItemListActivityTextItem(displayActivity: true, presentationData: presentationData, text: text, color: .generic, sectionId: self.section)
        case let .error(text):
            return ItemListTextItem(presentationData: presentationData, text: .plain(text), sectionId: self.section)
        case let .header(_, title):
            return ItemListSectionHeaderItem(presentationData: presentationData, text: title, sectionId: self.section)
        case let .toggle(_, _, row):
            return ItemListSwitchItem(
                presentationData: presentationData,
                systemStyle: .glass,
                title: row.label,
                text: row.explanation.isEmpty ? nil : row.explanation,
                value: row.isOn,
                maximumNumberOfLines: 0,
                sectionId: self.section,
                style: .blocks,
                updated: { val in
                    args.toggle(row, val)
                }
            )
        case let .disclosure(_, _, row):
            let isStatus = row.kind == .status
            return ItemListDisclosureItem(
                presentationData: presentationData,
                systemStyle: .glass,
                title: row.label,
                label: row.shown,
                sectionId: self.section,
                style: .blocks,
                disclosureStyle: isStatus ? .none : .arrow,
                action: isStatus ? nil : {
                    args.edit(row)
                }
            )
        }
    }
}

func makeServerSettingsController(context: AccountContext, world: TelegramWorld) -> ViewController {
    let zh = AppLanguage.isChinese
    let stateRef = Atomic<ServerSettingsState>(value: ServerSettingsState())
    let stateValue = ValuePromise<ServerSettingsState>(ServerSettingsState(), ignoreRepeated: true)
    var pushImpl: ((ViewController) -> Void)?
    var popImpl: (() -> Void)?
    var presentImpl: ((ViewController) -> Void)?

    func update(_ change: @escaping (inout ServerSettingsState) -> Void) {
        DispatchQueue.main.async {
            stateValue.set(stateRef.modify { state in
                var state = state
                change(&state)
                return state
            })
        }
    }

    /// Reads the settings when the computer is there, and says why not
    /// otherwise. Called on `TelegramServer`'s queue.
    func load() {
        let catalogue = world.catalogue
        let title = catalogue.worlds.count > 1 ? catalogue.name(of: world) : nil
        if let absence = catalogue.absence(of: world) {
            update {
                $0.title = title
                $0.absence = absence
                $0.loading = false
                $0.error = nil
            }
            return
        }
        update {
            $0.title = title
            $0.absence = nil
            $0.loading = true
            $0.error = nil
        }
        world.settings { rows in
            // A computer that went away meanwhile is told of by `follow`.
            update {
                $0.loading = false
                if let rows {
                    $0.rows = rows
                } else {
                    $0.error = zh ? "电脑没有回应" : "The computer did not answer"
                }
            }
        }
    }

    func reload() {
        TelegramServer.shared.queue.async {
            load()
        }
    }

    /// The computer may have come, gone or been named anew.
    func follow() {
        TelegramServer.shared.queue.async {
            let absence = world.catalogue.absence(of: world)
            if absence != stateRef.with(\.absence) {
                load()
            }
        }
    }

    func say(_ title: String?, _ text: String) {
        let strings = context.sharedContext.currentPresentationData.with { $0 }.strings
        presentImpl?(textAlertController(context: context, title: title, text: text, actions: [TextAlertAction(type: .defaultAction, title: strings.Common_OK, action: {})]))
    }

    func show(_ setting: ComputerSetting) {
        update { state in
            state.rows = state.rows.map { $0.key == setting.key ? setting : $0 }
        }
    }

    /// The row shows what the person chose at once, and what the computer
    /// keeps when it did not take it.
    func save(_ setting: ComputerSetting, _ value: Any) {
        show(setting.with(value))
        TelegramServer.shared.queue.async {
            world.change(setting, to: value) { change in
                let name = world.catalogue.name(of: world)
                DispatchQueue.main.async {
                    let title = zh ? "设置未保存" : "Setting Not Saved"
                    switch change {
                    case let .saved(kept, note):
                        show(setting.with(kept))
                        if let note {
                            say(nil, note)
                        }
                    case let .refused(reason):
                        show(setting)
                        say(title, reason.isEmpty ? (zh ? "\(name) 拒绝了这个更改。" : "\(name) refused the change.") : reason)
                    case .unanswered:
                        show(setting)
                        say(title, zh ? "\(name) 没有回应。" : "\(name) did not answer.")
                        reload()
                    }
                }
            }
        }
    }

    func ask(_ setting: ComputerSetting, _ value: Any) {
        TelegramServer.shared.queue.async {
            let question = setting.question(world.catalogue.name(of: world))
            DispatchQueue.main.async {
                guard let question else {
                    save(setting, value)
                    return
                }
                let strings = context.sharedContext.currentPresentationData.with { $0 }.strings
                presentImpl?(textAlertController(context: context, title: setting.label, text: question, actions: [
                    TextAlertAction(type: .genericAction, title: strings.Common_Cancel, action: {
                        show(setting)
                    }),
                    TextAlertAction(type: .defaultAction, title: strings.Common_Save, action: {
                        save(setting, value)
                    }),
                ], dismissOnOutsideTap: false))
            }
        }
    }

    let arguments = ServerSettingsArguments(
        toggle: { row, val in
            show(row.with(val))
            ask(row, val)
        },
        edit: { row in
            if row.kind == .choice {
                let options = row.choices.map { PickerOption(id: $0.value, name: $0.label) }
                pushImpl?(makeOptionPickerController(context: context, title: row.label, options: .single(options), selected: row.value, footer: row.explanation) { picked in
                    popImpl?()
                    ask(row, picked.id)
                })
                return
            }
            let presentationData = context.sharedContext.currentPresentationData.with { $0 }
            let input = AlertInputFieldComponent.ExternalState()
            var content: [AnyComponentWithIdentity<AlertComponentEnvironment>] = [
                AnyComponentWithIdentity(id: "title", component: AnyComponent(AlertTitleComponent(title: row.label))),
            ]
            if !row.explanation.isEmpty {
                content.append(AnyComponentWithIdentity(id: "text", component: AnyComponent(AlertTextComponent(content: .plain(row.explanation)))))
            }
            // Addresses, names of models and JSON are taken as typed.
            content.append(AnyComponentWithIdentity(id: "input", component: AnyComponent(AlertInputFieldComponent(
                context: context,
                initialValue: row.isSecret ? "" : row.value,
                placeholder: row.label,
                hasClearButton: true,
                isSecureTextEntry: row.isSecret,
                keyboardType: row.kind != .number ? .default : row.allowsNegative ? .numbersAndPunctuation : .numberPad,
                autocapitalizationType: .none,
                autocorrectionType: .no,
                isInitiallyFocused: true,
                externalState: input
            ))))
            presentImpl?(AlertScreen(
                configuration: AlertScreen.Configuration(allowInputInset: true),
                content: content,
                actions: [
                    .init(title: presentationData.strings.Common_Cancel),
                    .init(title: presentationData.strings.Common_Save, type: .default, action: {
                        if row.isSecret || input.value != row.value {
                            ask(row, input.value)
                        }
                    }),
                ],
                updatedPresentationData: (presentationData, context.sharedContext.presentationData)
            ))
        }
    )

    let signal = combineLatest(queue: .mainQueue(), context.sharedContext.presentationData, stateValue.get())
    |> map { presentationData, state -> (ItemListControllerState, (ItemListNodeState, Any)) in
        var entries: [ServerSettingsEntry] = []
        var emptyStateItem: ItemListControllerEmptyStateItem?
        if entries.isEmpty, state.rows.isEmpty, let text = state.loading ? "" : state.absence ?? state.error {
            emptyStateItem = state.loading ? ItemListLoadingIndicatorEmptyStateItem(theme: presentationData.theme) : ItemListTextEmptyStateItem(text: text)
        } else if state.loading, state.rows.isEmpty {
            entries.append(.loading(zh ? "正在读取设置…" : "Loading settings…"))
        } else {
            if let text = state.absence ?? state.error {
                entries.append(.error(text))
            }
            var groups: [String] = []
            var grouped: [String: [ComputerSetting]] = [:]
            for row in state.rows {
                if grouped[row.group] == nil {
                    groups.append(row.group)
                    grouped[row.group] = []
                }
                grouped[row.group]?.append(row)
            }
            for (gIdx, groupName) in groups.enumerated() {
                let sectionId = Int32(gIdx + 2)
                entries.append(.header(sectionId: sectionId, title: groupName.uppercased()))
                for (rIdx, row) in (grouped[groupName] ?? []).enumerated() {
                    if row.kind == .toggle {
                        entries.append(.toggle(sectionId: sectionId, index: rIdx, row: row))
                    } else {
                        entries.append(.disclosure(sectionId: sectionId, index: rIdx, row: row))
                    }
                }
            }
        }

        let title = zh ? "OpenProgram 设置" : "OpenProgram Settings"
        let controllerState = ItemListControllerState(
            presentationData: ItemListPresentationData(presentationData),
            title: state.title.map { .textWithSubtitle(title, $0) } ?? .text(title),
            leftNavigationButton: nil,
            rightNavigationButton: nil,
            backNavigationButton: ItemListBackButton(title: presentationData.strings.Common_Back)
        )
        let listState = ItemListNodeState(
            presentationData: ItemListPresentationData(presentationData),
            entries: entries,
            style: .blocks,
            emptyStateItem: emptyStateItem,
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
    presentImpl = { [weak controller] next in
        controller?.present(next, in: .window(.root))
    }
    arguments.computers.set((OpenProgramDeviceHooks.changed.signal()
    |> deliverOnMainQueue).startStrict(next: { _ in
        follow()
    }))
    reload()
    return controller
}
