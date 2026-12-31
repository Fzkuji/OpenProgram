import AccountContext
import Display
import Foundation
import ItemListUI
import PresentationDataUtils
import SwiftSignalKit
import TelegramPresentationData
import TelegramStringFormatting
import UIKit

/// A list of Telegram's rows that is read from the computer: the folders to
/// choose a project's from, and the chats in the archive.
private struct RowsState: Equatable {
    var rows: [Row]?
    var header = ""
    var error = ""

    struct Row: Equatable {
        let id: String
        let title: String
        var label = ""
        var isFolder = false
    }
}

private enum RowsEntry: ItemListNodeEntry {
    case header(String)
    case row(Int, RowsState.Row)

    var section: ItemListSectionId {
        return 0
    }

    var stableId: String {
        switch self {
        case .header: return "header"
        case let .row(_, row): return "row " + row.id
        }
    }

    private var order: Int {
        switch self {
        case .header: return -1
        case let .row(index, _): return index
        }
    }

    static func < (lhs: RowsEntry, rhs: RowsEntry) -> Bool {
        return lhs.order < rhs.order
    }

    func item(presentationData: ItemListPresentationData, arguments: Any) -> ListViewItem {
        switch self {
        case let .header(text):
            return ItemListSectionHeaderItem(presentationData: presentationData, text: text, sectionId: self.section)
        case let .row(_, row):
            return ItemListDisclosureItem(presentationData: presentationData, systemStyle: .glass, icon: row.isFolder ? PresentationResourcesSettings.chatFolders : nil, title: row.title, label: row.label, sectionId: self.section, style: .blocks, disclosureStyle: row.isFolder ? .arrow : .none, action: {
                (arguments as! (RowsState.Row) -> Void)(row)
            })
        }
    }
}

private func rowsController(context: AccountContext, title: String, empty: String, state: Signal<RowsState, NoError>, button: ItemListNavigationButton? = nil, open: @escaping (RowsState.Row) -> Void) -> ItemListController {
    let signal = combineLatest(queue: .mainQueue(), context.sharedContext.presentationData, state)
    |> map { presentationData, state -> (ItemListControllerState, (ItemListNodeState, Any)) in
        let rows = state.rows ?? []
        var entries: [RowsEntry] = state.header.isEmpty || rows.isEmpty ? [] : [.header(state.header)]
        entries += rows.enumerated().map { .row($0.offset, $0.element) }
        var emptyStateItem: ItemListControllerEmptyStateItem?
        if state.rows == nil, state.error.isEmpty {
            emptyStateItem = ItemListLoadingIndicatorEmptyStateItem(theme: presentationData.theme)
        } else if rows.isEmpty {
            emptyStateItem = ItemListTextEmptyStateItem(text: state.error.isEmpty ? empty : state.error)
        }
        let controllerState = ItemListControllerState(
            presentationData: ItemListPresentationData(presentationData), title: .text(title), leftNavigationButton: nil,
            rightNavigationButton: state.rows == nil ? nil : button, backNavigationButton: ItemListBackButton(title: presentationData.strings.Common_Back))
        let listState = ItemListNodeState(presentationData: ItemListPresentationData(presentationData), entries: entries, style: .blocks, emptyStateItem: emptyStateItem, animateChanges: true)
        return (controllerState, (listState, open))
    }
    return ItemListController(context: context, state: signal)
}

private func tell(_ text: String, on controller: ViewController?, context: AccountContext) {
    let strings = context.sharedContext.currentPresentationData.with { $0 }.strings
    controller?.present(textAlertController(context: context, title: nil, text: text, actions: [
        TextAlertAction(type: .defaultAction, title: strings.Common_OK, action: {}),
    ]), in: .window(.root))
}

/// The folders of one of the computer's: a tap opens one, and Done makes a
/// project of the folder that is shown.
func makeNewProjectController(context: AccountContext, world: TelegramWorld, path: String = "", title: String? = nil) -> ViewController {
    let zh = AppLanguage.isChinese
    let state = Promise<RowsState>(RowsState())
    var shown = path
    weak var controller: ItemListController?
    let done = ItemListNavigationButton(content: .text(zh ? "选择" : "Choose"), style: .bold, enabled: true, action: {
        let folder = shown
        world.queue.async {
            world.createProject(in: folder) { refusal in
                DispatchQueue.main.async {
                    if let refusal {
                        tell(refusal, on: controller, context: context)
                    } else {
                        // The project is in the list there.
                        (controller?.navigationController as? NavigationController)?.popToRoot(animated: true)
                    }
                }
            }
        }
    })
    let made = rowsController(context: context, title: title ?? (zh ? "新建项目" : "New Project"), empty: zh ? "这个文件夹里没有文件夹。" : "No folders in this folder.", state: state.get(), button: done) { row in
        controller?.push(makeNewProjectController(context: context, world: world, path: row.id, title: row.title))
    }
    controller = made
    world.queue.async {
        world.folders(in: path) { folder, refusal in
            DispatchQueue.main.async {
                guard let folder else {
                    state.set(.single(RowsState(error: refusal)))
                    return
                }
                shown = folder.path
                let start = folder.path == "/" ? "/" : folder.path + "/"
                state.set(.single(RowsState(rows: folder.folders.map { RowsState.Row(id: start + $0, title: $0, isFolder: true) }, header: folder.path)))
            }
        }
    }
    return made
}

/// The chats of a project that are in its computers' archives: a tap asks
/// whether to take one out.
func makeArchivedChatsController(context: AccountContext, homes: [(world: TelegramWorld, project: String, name: String)]) -> ViewController {
    let zh = AppLanguage.isChinese
    let strings = context.sharedContext.currentPresentationData.with { $0 }.strings
    let state = Promise<RowsState>(RowsState())
    var read: [Int: [TelegramWorld.ArchivedChat]] = [:]
    var refusals: [String] = []
    weak var controller: ItemListController?

    func show() {
        guard read.count + refusals.count >= homes.count else {
            return
        }
        let presentationData = context.sharedContext.currentPresentationData.with { $0 }
        let chats = read.flatMap { place, chats in chats.map { (place, $0) } }.sorted(by: { $0.1.updated > $1.1.updated })
        state.set(.single(RowsState(rows: chats.map { place, chat in
            let date = stringForMediumDate(timestamp: chat.updated, strings: presentationData.strings, dateTimeFormat: presentationData.dateTimeFormat, withTime: false)
            return RowsState.Row(id: "\(place)/\(chat.id)", title: chat.title, label: homes.count > 1 ? homes[place].name : date)
        }, error: refusals.first ?? "")))
    }

    func load() {
        read = [:]
        refusals = []
        for (place, home) in homes.enumerated() {
            home.world.queue.async {
                home.world.archivedChats(of: home.project) { chats, refusal in
                    DispatchQueue.main.async {
                        if let chats {
                            read[place] = chats
                        } else {
                            refusals.append(refusal)
                        }
                        show()
                    }
                }
            }
        }
    }

    let made = rowsController(context: context, title: strings.ChatList_ArchivedChatsTitle, empty: zh ? "没有已归档的对话。" : "No archived chats.", state: state.get()) { row in
        guard let slash = row.id.firstIndex(of: "/"), let place = Int(row.id[..<slash]) else {
            return
        }
        let (world, chat) = (homes[place].world, String(row.id[row.id.index(after: slash)...]))
        controller?.present(textAlertController(context: context, title: nil, text: row.title, actions: [
            TextAlertAction(type: .genericAction, title: strings.Common_Cancel, action: {}),
            TextAlertAction(type: .defaultAction, title: strings.ChatList_UnarchiveAction, action: {
                world.queue.async {
                    world.unarchive(chat) { refusal in
                        DispatchQueue.main.async {
                            if let refusal {
                                tell(refusal, on: controller, context: context)
                            } else {
                                read[place]?.removeAll(where: { $0.id == chat })
                                show()
                            }
                        }
                    }
                }
            }),
        ]), in: .window(.root))
    }
    controller = made
    load()
    return made
}
