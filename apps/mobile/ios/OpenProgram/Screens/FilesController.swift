import AccountContext
import Display
import Foundation
import ItemListUI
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
    let openNode: (ProjectFileNode) -> Void

    init(openNode: @escaping (ProjectFileNode) -> Void) {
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
        case .loading: return 1
        case .error: return 2
        case let .node(index, _): return 10 + index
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
            let label: String
            if node.isDir {
                label = "📁"
            } else if let size = node.size {
                label = ByteCountFormatter.string(fromByteCount: size, countStyle: .file)
            } else {
                label = ""
            }
            return ItemListDisclosureItem(
                presentationData: presentationData,
                systemStyle: .glass,
                title: node.name,
                label: label,
                sectionId: self.section,
                style: .blocks,
                action: {
                    args.openNode(node)
                }
            )
        }
    }
}

func makeFilesController(context: AccountContext, projectId: String, path: String, title: String) -> ViewController {
    let zh = Locale.preferredLanguages.first?.hasPrefix("zh") == true
    let stateValue = ValuePromise<FilesState>(FilesState(), ignoreRepeated: true)
    let stateRef = Atomic<FilesState>(value: FilesState())
    var pushControllerImpl: ((ViewController) -> Void)?

    func load() {
        let loadingState = stateRef.modify { current in
            var copy = current
            copy.loading = true
            copy.error = nil
            return copy
        }
        stateValue.set(loadingState)

        TelegramServer.shared.queue.async {
            let world = TelegramServer.shared.world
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
            func fetchPage(cursor: String?, snapshotId: String?, accumulated: [ProjectFileNode]) {
                var frame: [String: Any] = ["action": "project_file_tree", "project_id": projectId, "path": path, "page_size": 100]
                if let cursor, !cursor.isEmpty { frame["cursor"] = cursor }
                if let snapshotId, !snapshotId.isEmpty { frame["snapshot_id"] = snapshotId }
                world.request(frame) { respType, data in
                    let rawEntries = (data["entries"] as? [[String: Any]]) ?? (data["items"] as? [[String: Any]]) ?? []
                    let pageNodes = rawEntries.compactMap { item -> ProjectFileNode? in
                        guard let name = item["name"] as? String else { return nil }
                        let itemPath = (item["path"] as? String) ?? (path.isEmpty ? name : "\(path)/\(name)")
                        let kind = (item["kind"] as? String) ?? (item["type"] as? String) ?? "file"
                        let isDir = kind == "dir" || kind == "directory" || (item["is_dir"] as? Bool) == true
                        let size = (item["size"] as? Int64) ?? (item["size"] as? Int).map(Int64.init)
                        return ProjectFileNode(name: name, path: itemPath, isDir: isDir, size: size)
                    }
                    let combined = accumulated + pageNodes
                    if let nextCursor = data["next_cursor"] as? String, !nextCursor.isEmpty, combined.count < 500 {
                        fetchPage(cursor: nextCursor, snapshotId: data["snapshot_id"] as? String ?? snapshotId, accumulated: combined)
                        return
                    }
                    let nodes = combined.sorted { a, b in
                        if a.isDir != b.isDir { return a.isDir }
                        return a.name.localizedStandardCompare(b.name) == .orderedAscending
                    }
                    let err: String?
                    if respType == "timeout" {
                        err = zh ? "请求超时" : "Request timed out"
                    } else if respType == "operation_error" {
                        err = (data["message"] as? String) ?? (data["code"] as? String) ?? (zh ? "请求失败" : "Request failed")
                    } else {
                        err = data["error"] as? String
                    }
                    DispatchQueue.main.async {
                        let updated = stateRef.modify { current in
                            var copy = current
                            copy.loading = false
                            copy.nodes = nodes
                            copy.error = err
                            return copy
                        }
                        stateValue.set(updated)
                    }
                }
            }
            fetchPage(cursor: nil, snapshotId: nil, accumulated: [])
        }
    }

    let arguments = FilesArguments(
        openNode: { node in
            if node.isDir {
                pushControllerImpl?(makeFilesController(context: context, projectId: projectId, path: node.path, title: node.name))
                return
            }
            TelegramServer.shared.queue.async {
                let world = TelegramServer.shared.world
                if world.isDemo {
                    let content = world.demoFileContent(path: node.path)
                    DispatchQueue.main.async {
                        let theme = context.sharedContext.currentPresentationData.with { $0 }.theme
                        let attr = NSAttributedString(string: content, attributes: [
                            .font: UIFont.monospacedSystemFont(ofSize: 12.5, weight: .regular),
                            .foregroundColor: theme.list.itemPrimaryTextColor,
                        ])
                        pushControllerImpl?(MonospaceViewerController(context: context, title: node.name, content: attr, plainText: content))
                    }
                    return
                }
                world.request(["action": "project_file_read", "project_id": projectId, "path": node.path]) { respType, data in
                    let content: String
                    if (data["binary"] as? Bool) == true || (data["status"] as? String) == "binary" {
                        content = zh ? "二进制文件，无法以文本预览" : "Binary file — cannot preview as text"
                    } else if respType == "timeout" {
                        content = zh ? "请求超时" : "Request timed out"
                    } else {
                        content = (data["content"] as? String) ?? (data["error"] as? String) ?? (data["message"] as? String) ?? (zh ? "无法读取此文件" : "Unable to read file")
                    }
                    DispatchQueue.main.async {
                        let theme = context.sharedContext.currentPresentationData.with { $0 }.theme
                        let attr = NSAttributedString(string: content, attributes: [
                            .font: UIFont.monospacedSystemFont(ofSize: 12.5, weight: .regular),
                            .foregroundColor: theme.list.itemPrimaryTextColor,
                        ])
                        pushControllerImpl?(MonospaceViewerController(context: context, title: node.name, content: attr, plainText: content))
                    }
                }
            }
        }
    )

    let signal = combineLatest(queue: .mainQueue(), context.sharedContext.presentationData, stateValue.get())
    |> map { presentationData, state -> (ItemListControllerState, (ItemListNodeState, Any)) in
        var entries: [FilesEntry] = []
        let headerText = path.isEmpty ? (zh ? "根目录" : "ROOT") : path
        entries.append(.header(headerText))
        if state.loading {
            entries.append(.loading(zh ? "正在读取文件…" : "Loading files…"))
        } else if let err = state.error, !err.isEmpty {
            entries.append(.error(err))
        } else if state.nodes.isEmpty {
            entries.append(.error(zh ? "目录为空" : "Empty folder"))
        } else {
            for (index, node) in state.nodes.enumerated() {
                entries.append(.node(index: index, node))
            }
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
            animateChanges: true
        )
        return (controllerState, (listState, arguments))
    }

    let controller = ItemListController(context: context, state: signal)
    pushControllerImpl = { [weak controller] next in
        controller?.push(next)
    }
    load()
    return controller
}
