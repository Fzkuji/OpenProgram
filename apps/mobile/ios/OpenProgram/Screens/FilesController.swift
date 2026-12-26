import AccountContext
import Display
import Foundation
import ItemListUI
import OverlayStatusController
import PresentationDataUtils
import SwiftSignalKit
import TelegramPresentationData
import UIKit

private struct ProjectFileNode: Equatable {
    let name: String
    let path: String
    let isDir: Bool
    let size: Int64?
}

private struct FilesState: Equatable {
    var loading: Bool = true
    var nodes: [ProjectFileNode] = []
    var error: String?
}

private final class FilesArguments {
    let context: AccountContext
    let openNode: (ProjectFileNode) -> Void

    init(context: AccountContext, openNode: @escaping (ProjectFileNode) -> Void) {
        self.context = context
        self.openNode = openNode
    }
}

private enum FilesSection: Int32 {
    case entries
}

private enum FilesEntry: ItemListNodeEntry {
    case header(String)
    case loading(String)
    case error(String)
    case node(index: Int, ProjectFileNode)

    var section: ItemListSectionId {
        return FilesSection.entries.rawValue
    }

    var stableId: String {
        switch self {
        case .header: return "header"
        case .loading: return "loading"
        case .error: return "error"
        case let .node(_, node): return "node_\(node.path)"
        }
    }

    static func <(lhs: FilesEntry, rhs: FilesEntry) -> Bool {
        return lhs.sortOrder < rhs.sortOrder
    }

    private var sortOrder: Int {
        switch self {
        case .header: return 0
        case let .node(index, _): return 1 + index
        // Below what is there already.
        case .loading: return Int.max - 1
        case .error: return Int.max
        }
    }

    func item(presentationData: ItemListPresentationData, arguments: Any) -> ListViewItem {
        let args = arguments as! FilesArguments
        switch self {
        case let .header(title):
            return ItemListSectionHeaderItem(presentationData: presentationData, text: title, sectionId: self.section)
        case let .loading(text):
            return ItemListActivityTextItem(displayActivity: true, presentationData: presentationData, text: text, color: .generic, sectionId: self.section)
        case let .error(text):
            return ItemListTextItem(presentationData: presentationData, text: .plain(text), sectionId: self.section)
        case let .node(_, node):
            // One row of Telegram's for both: a folder leads on, a file says its size.
            return ItemListDisclosureItem(
                presentationData: presentationData,
                systemStyle: .glass,
                icon: node.isDir ? PresentationResourcesSettings.chatFolders : PresentationResourcesSettings.files,
                title: node.name,
                label: node.isDir ? "" : node.size.map { dataSizeString($0, formatting: DataSizeStringFormatting(strings: presentationData.strings, decimalSeparator: presentationData.dateTimeFormat.decimalSeparator)) } ?? "",
                sectionId: self.section,
                style: .blocks,
                disclosureStyle: node.isDir ? .arrow : .none,
                action: {
                    args.openNode(node)
                }
            )
        }
    }
}

func makeFilesController(context: AccountContext, world: TelegramWorld, projectId: String, path: String, title: String) -> ViewController {
    let zh = AppLanguage.isChinese
    let stateValue = ValuePromise<FilesState>(FilesState(), ignoreRepeated: true)
    let stateRef = Atomic<FilesState>(value: FilesState())
    var pushControllerImpl: ((ViewController) -> Void)?
    var presentControllerImpl: ((ViewController) -> Void)?

    func load() {
        let loadingState = stateRef.modify { current in
            var copy = current
            copy.loading = true
            copy.error = nil
            return copy
        }
        stateValue.set(loadingState)

        TelegramServer.shared.queue.async {
            if world.isDemo {
                let nodes = world.demoFileNodes(path: path).map {
                    ProjectFileNode(name: $0.name, path: $0.path, isDir: $0.isDir, size: $0.size)
                }
                DispatchQueue.main.async {
                    let updated = stateRef.modify { current in
                        var copy = current
                        copy.loading = false
                        copy.nodes = nodes
                        return copy
                    }
                    stateValue.set(updated)
                }
                return
            }
            // The computer sorts the folder; each part is shown as it arrives.
            func fetchPage(cursor: String?, snapshotId: String?, held: [ProjectFileNode]) {
                var frame: [String: Any] = ["action": "project_file_tree", "project_id": projectId, "path": path]
                if let cursor { frame["cursor"] = cursor }
                if let snapshotId, !snapshotId.isEmpty { frame["snapshot_id"] = snapshotId }
                world.request(frame) { respType, data in
                    let rawEntries = (data["entries"] as? [[String: Any]]) ?? (data["items"] as? [[String: Any]]) ?? []
                    let nodes = held + rawEntries.compactMap { item -> ProjectFileNode? in
                        guard let name = item["name"] as? String else { return nil }
                        let itemPath = (item["path"] as? String) ?? (path.isEmpty ? name : "\(path)/\(name)")
                        let kind = (item["kind"] as? String) ?? (item["type"] as? String) ?? "file"
                        let isDir = kind == "dir" || kind == "directory" || (item["is_dir"] as? Bool) == true
                        let size = (item["size"] as? Int64) ?? (item["size"] as? Int).map(Int64.init)
                        return ProjectFileNode(name: name, path: itemPath, isDir: isDir, size: size)
                    }
                    let err: String?
                    if respType == "timeout" {
                        err = zh ? "请求超时" : "Request timed out"
                    } else if respType == "operation_error" {
                        err = AppLanguage.reason(data) ?? (data["code"] as? String) ?? (zh ? "请求失败" : "Request failed")
                    } else {
                        err = AppLanguage.read(data, "error")
                    }
                    let next = err?.isEmpty ?? true ? (data["next_cursor"] as? String).flatMap { $0.isEmpty ? nil : $0 } : nil
                    DispatchQueue.main.async {
                        let updated = stateRef.modify { current in
                            var copy = current
                            copy.loading = next != nil
                            copy.nodes = nodes
                            copy.error = err
                            return copy
                        }
                        stateValue.set(updated)
                    }
                    if let next {
                        fetchPage(cursor: next, snapshotId: data["snapshot_id"] as? String ?? snapshotId, held: nodes)
                    }
                }
            }
            fetchPage(cursor: nil, snapshotId: nil, held: [])
        }
    }

    func tell(_ text: String) {
        let presentationData = context.sharedContext.currentPresentationData.with { $0 }
        presentControllerImpl?(textAlertController(context: context, title: nil, text: text, actions: [
            TextAlertAction(type: .defaultAction, title: presentationData.strings.Common_OK, action: {}),
        ]))
    }
    func openFile(_ name: String, _ data: Data) {
        ComputerFiles.open(name, data, context: context) { pushControllerImpl?($0) }
    }

    let arguments = FilesArguments(
        context: context,
        openNode: { node in
            if node.isDir {
                pushControllerImpl?(makeFilesController(context: context, world: world, projectId: projectId, path: node.path, title: node.name))
                return
            }
            TelegramServer.shared.queue.async {
                if world.isDemo {
                    let content = Data(world.demoFileContent(path: node.path).utf8)
                    DispatchQueue.main.async {
                        openFile(node.name, content)
                    }
                    return
                }
                var status: ViewController?
                DispatchQueue.main.async {
                    let shown = OverlayStatusController(theme: context.sharedContext.currentPresentationData.with { $0 }.theme, type: .loading(cancelled: nil))
                    status = shown
                    presentControllerImpl?(shown)
                }
                world.connection.rawFile(projectId: projectId, path: node.path) { result in
                    status?.dismiss()
                    switch result {
                    case let .success(data):
                        openFile(node.name, data)
                    case let .failure(error):
                        tell((zh ? "无法读取“\(node.name)”：" : "“\(node.name)” could not be read: ") + error.localizedDescription)
                    }
                }
            }
        }
    )

    let signal = combineLatest(queue: .mainQueue(), context.sharedContext.presentationData, stateValue.get())
    |> map { presentationData, state -> (ItemListControllerState, (ItemListNodeState, Any)) in
        var entries: [FilesEntry] = []
        if !state.nodes.isEmpty {
            entries.append(.header(path.isEmpty ? (zh ? "根目录" : "ROOT") : path))
        }
        for (index, node) in state.nodes.enumerated() {
            entries.append(.node(index: index, node))
        }
        let error = state.error.flatMap { $0.isEmpty ? nil : $0 }
        var emptyStateItem: ItemListControllerEmptyStateItem?
        if state.nodes.isEmpty {
            emptyStateItem = state.loading ? ItemListLoadingIndicatorEmptyStateItem(theme: presentationData.theme) : ItemListTextEmptyStateItem(text: error ?? (zh ? "目录为空" : "Empty folder"))
        } else if state.loading {
            entries.append(.loading(zh ? "正在读取文件…" : "Loading files…"))
        } else if let error {
            entries.append(.error(error))
        }

        let navTitle = title.isEmpty ? (zh ? "文件" : "Files") : title
        let controllerState = ItemListControllerState(
            presentationData: ItemListPresentationData(presentationData),
            title: .text(navTitle),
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
    pushControllerImpl = { [weak controller] next in
        controller?.push(next)
    }
    presentControllerImpl = { [weak controller] next in
        controller?.present(next, in: .window(.root))
    }
    load()
    return controller
}
