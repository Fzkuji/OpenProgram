import AccountContext
import Display
import Foundation
import ItemListUI
import PresentationDataUtils
import SwiftSignalKit
import TelegramPresentationData
import UIKit

/// Seconds a listing or a diff may take: git in a folder on another machine answers over several connections.
private let reviewWait = 120.0

private struct ChangedFileEntry: Equatable {
    let path: String
    let displayPath: String
    let status: String
    let additions: Int
    let deletions: Int
    let binary: Bool
}

private struct ChangesState: Equatable {
    var loading: Bool = true
    var scope: String = "unstaged"
    var snapshotId: String?
    var files: [ChangedFileEntry] = []
    var facts: [String] = []
    var error: String?
}

private final class ChangesArguments {
    let toggleScope: (String) -> Void
    let openFile: (ChangedFileEntry) -> Void

    init(toggleScope: @escaping (String) -> Void, openFile: @escaping (ChangedFileEntry) -> Void) {
        self.toggleScope = toggleScope
        self.openFile = openFile
    }
}

private enum ChangesSection: Int32 {
    case scope
    case files
}

private enum ChangesEntry: ItemListNodeEntry {
    case scopeHeader(String)
    case scopeOption(index: Int, key: String, title: String, selected: Bool)
    case filesHeader(String)
    case loading(String)
    case error(String)
    case fact(index: Int, String)
    case file(index: Int, ChangedFileEntry)

    var section: ItemListSectionId {
        switch self {
        case .scopeHeader, .scopeOption:
            return ChangesSection.scope.rawValue
        case .filesHeader, .loading, .error, .fact, .file:
            return ChangesSection.files.rawValue
        }
    }

    var stableId: String {
        switch self {
        case .scopeHeader: return "scopeHeader"
        case let .scopeOption(_, key, _, _): return "scope_\(key)"
        case .filesHeader: return "filesHeader"
        case .loading: return "loading"
        case .error: return "error"
        case let .fact(index, _): return "fact_\(index)"
        case let .file(_, file): return "file_\(file.path)"
        }
    }

    static func <(lhs: ChangesEntry, rhs: ChangesEntry) -> Bool {
        return lhs.sortOrder < rhs.sortOrder
    }

    private var sortOrder: Int {
        switch self {
        case .scopeHeader: return 0
        case let .scopeOption(index, _, _, _): return 1 + index
        case .filesHeader: return 100
        case .loading: return 101
        case .error: return 102
        case let .fact(index, _): return 110 + index
        case let .file(index, _): return 200 + index
        }
    }

    func item(presentationData: ItemListPresentationData, arguments: Any) -> ListViewItem {
        let args = arguments as! ChangesArguments
        switch self {
        case let .scopeHeader(title):
            return ItemListSectionHeaderItem(presentationData: presentationData, text: title, sectionId: self.section)
        case let .scopeOption(_, key, title, selected):
            return ItemListCheckboxItem(
                presentationData: presentationData,
                systemStyle: .glass,
                title: title,
                style: .right,
                checked: selected,
                zeroSeparatorInsets: false,
                sectionId: self.section,
                action: {
                    args.toggleScope(key)
                }
            )
        case let .filesHeader(title):
            return ItemListSectionHeaderItem(presentationData: presentationData, text: title, sectionId: self.section)
        case let .loading(text):
            return ItemListActivityTextItem(displayActivity: true, presentationData: presentationData, text: text, color: .generic, sectionId: self.section)
        case let .error(text), let .fact(_, text):
            return ItemListTextItem(presentationData: presentationData, text: .plain(text), sectionId: self.section)
        case let .file(_, file):
            let stats = file.binary ? "Binary" : ((file.additions > 0 || file.deletions > 0) ? "+\(file.additions) −\(file.deletions)" : file.status)
            return ItemListDisclosureItem(
                presentationData: presentationData,
                systemStyle: .glass,
                title: file.displayPath,
                label: stats,
                sectionId: self.section,
                style: .blocks,
                action: {
                    args.openFile(file)
                }
            )
        }
    }
}

func makeChangesController(context: AccountContext, chatId: String, title: String) -> ViewController {
    let zh = Locale.preferredLanguages.first?.hasPrefix("zh") == true
    let stateValue = ValuePromise<ChangesState>(ChangesState(), ignoreRepeated: true)
    let stateRef = Atomic<ChangesState>(value: ChangesState())
    var pushControllerImpl: ((ViewController) -> Void)?

    func load(scope: String) {
        let next = stateRef.modify { current in
            var copy = current
            copy.scope = scope
            copy.loading = true
            copy.facts = []
            copy.error = nil
            return copy
        }
        stateValue.set(next)

        TelegramServer.shared.queue.async {
            let world = TelegramServer.shared.world
            if world.isDemo {
                let files = world.demoChangedFiles(scope: scope).map {
                    ChangedFileEntry(path: $0.path, displayPath: $0.path, status: $0.status, additions: $0.add, deletions: $0.del, binary: false)
                }
                DispatchQueue.main.async {
                    let updated = stateRef.modify { current in
                        var copy = current
                        copy.loading = false
                        copy.snapshotId = nil
                        copy.files = files
                        return copy
                    }
                    stateValue.set(updated)
                }
                return
            }
            world.request(["action": "review_scope", "session_id": chatId, "scope": scope], wait: reviewWait) { respType, data in
                let snapshotId = data["snapshot_id"] as? String
                let rawFiles = (data["files"] as? [[String: Any]]) ?? []
                let files = rawFiles.compactMap { row -> ChangedFileEntry? in
                    guard let serverPath = (row["path"] as? String) ?? (row["rel"] as? String) else { return nil }
                    let displayPath = (row["rel"] as? String) ?? serverPath
                    let status = (row["op"] as? String) ?? (row["status"] as? String) ?? "modified"
                    let add = (row["added"] as? Int) ?? (row["additions"] as? Int) ?? (row["insertions"] as? Int) ?? 0
                    let del = (row["removed"] as? Int) ?? (row["deletions"] as? Int) ?? 0
                    let binary = (row["binary"] as? Bool) ?? ((row["diff_state"] as? String) == "binary")
                    return ChangedFileEntry(path: serverPath, displayPath: displayPath, status: status, additions: add, deletions: del, binary: binary)
                }
                let facts = snapshotFacts(data, zh: zh)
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
                        copy.snapshotId = snapshotId
                        copy.files = files
                        copy.facts = facts
                        copy.error = err
                        return copy
                    }
                    stateValue.set(updated)
                }
            }
        }
    }

    let arguments = ChangesArguments(
        toggleScope: { scope in
            load(scope: scope)
        },
        openFile: { file in
            let (currentScope, currentSnapshot) = stateRef.with { ($0.scope, $0.snapshotId) }
            TelegramServer.shared.queue.async {
                let world = TelegramServer.shared.world
                if world.isDemo {
                    let diff = world.demoDiff(for: file.path)
                    DispatchQueue.main.async {
                        let attr = formatUnifiedDiff(diff, theme: context.sharedContext.currentPresentationData.with { $0 }.theme)
                        let viewer = MonospaceViewerController(context: context, title: (file.displayPath as NSString).lastPathComponent, content: attr, plainText: diff)
                        pushControllerImpl?(viewer)
                    }
                    return
                }
                var frame: [String: Any] = ["action": "review_file_diff", "session_id": chatId, "scope": currentScope, "path": file.path]
                if let snap = currentSnapshot, !snap.isEmpty {
                    frame["snapshot_id"] = snap
                }
                world.request(frame, wait: reviewWait) { respType, data in
                    let diff = (data["diff"] as? String) ?? ""
                    let fallback: String
                    if (data["diff_state"] as? String) == "binary" || file.binary {
                        fallback = zh ? "二进制文件，无法显示文本差异" : "Binary file — text diff unavailable"
                    } else if respType == "timeout" {
                        fallback = zh ? "请求超时" : "Request timed out"
                    } else if let modes = data["modes"] as? [String], modes.count == 2 {
                        fallback = zh ? "权限由 \(modes[0]) 改为 \(modes[1])" : "Permissions changed from \(modes[0]) to \(modes[1])"
                    } else {
                        fallback = (data["error"] as? String) ?? (data["message"] as? String) ?? (zh ? "暂无差异内容" : "No diff available")
                    }
                    let text = diff.isEmpty ? fallback : diff
                    DispatchQueue.main.async {
                        let attr = formatUnifiedDiff(text, theme: context.sharedContext.currentPresentationData.with { $0 }.theme)
                        let viewer = MonospaceViewerController(context: context, title: (file.displayPath as NSString).lastPathComponent, content: attr, plainText: text)
                        pushControllerImpl?(viewer)
                    }
                }
            }
        }
    )

    let signal = combineLatest(queue: .mainQueue(), context.sharedContext.presentationData, stateValue.get())
    |> map { presentationData, state -> (ItemListControllerState, (ItemListNodeState, Any)) in
        var entries: [ChangesEntry] = []
        entries.append(.scopeHeader(zh ? "范围" : "SCOPE"))
        entries.append(.scopeOption(index: 0, key: "unstaged", title: zh ? "工作区未暂存改动" : "Unstaged Changes", selected: state.scope == "unstaged"))
        entries.append(.scopeOption(index: 1, key: "branch", title: zh ? "当前分支全部改动" : "Branch Changes", selected: state.scope == "branch"))

        entries.append(.filesHeader(zh ? "文件列表" : "CHANGED FILES"))
        if state.loading {
            entries.append(.loading(zh ? "正在读取改动…" : "Loading changes…"))
        } else if let err = state.error, !err.isEmpty {
            entries.append(.error(err))
        } else {
            if state.files.isEmpty {
                entries.append(.error(zh ? "没有检测到改动" : "No changes"))
            }
            for (index, fact) in state.facts.enumerated() {
                entries.append(.fact(index: index, fact))
            }
            for (index, file) in state.files.enumerated() {
                entries.append(.file(index: index, file))
            }
        }

        let navTitle = title.isEmpty ? (zh ? "改动" : "Changes") : "\(zh ? "改动" : "Changes") · \(title)"
        let controllerState = ItemListControllerState(
            presentationData: ItemListPresentationData(presentationData),
            title: .text(navTitle),
            leftNavigationButton: nil,
            rightNavigationButton: ItemListNavigationButton(
                content: .text(zh ? "刷新" : "Refresh"),
                style: .regular,
                enabled: !state.loading,
                action: {
                    load(scope: stateRef.with { $0.scope })
                }
            ),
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
    load(scope: "unstaged")
    return controller
}

/// Why the list of what commands changed can be incomplete, and which other conversation worked in the
/// folder at the same time. The sentences are those of `apps/web/lib/files/project-snapshots.ts`.
private func snapshotFacts(_ data: [String: Any], zh: Bool) -> [String] {
    var facts: [String] = []
    let limits = data["snapshot_limits"] as? [String: Any]
    let reasons = (data["no_snapshots"] as? [String]) ?? []
    for reason in reasons {
        switch reason {
        case "too_large":
            let files = (limits?["files"] as? Int) ?? 0
            let gigabytes = ((limits?["bytes"] as? Int) ?? 0) / 1_073_741_824
            facts.append(zh ? "项目超过 \(files) 个文件或 \(gigabytes) GB，超出快照的上限。" : "The project has more than \(files) files or \(gigabytes) GB, too many for snapshots.")
        case "no_git":
            facts.append(zh ? "快照需要 Git，但运行 OpenProgram 的电脑上没有找到。" : "Snapshots need Git, and none was found on the computer that runs OpenProgram.")
        case "disk_full":
            facts.append(zh ? "快照需要项目两倍大小的磁盘剩余空间，现在不够。" : "Snapshots need free disk space of twice the project's size.")
        case "no_folder":
            facts.append(zh ? "无法读取项目文件夹，没有建立快照。" : "The project folder could not be read for a snapshot.")
        case "off":
            facts.append(zh ? "快照已在“设置”的“备份”里关闭。" : "Snapshots are switched off in Settings, Backup.")
        case "home":
            facts.append(zh ? "这段对话没有项目，所以它的文件夹没有快照。" : "This conversation has no project, so its folder gets no snapshots.")
        case "first_copy":
            facts.append(zh ? "当时这个项目的第一份快照还没有完成。" : "The first snapshot of this project was not complete yet.")
        default:
            facts.append(zh ? "有一次项目快照没有成功。" : "A snapshot of the project failed.")
        }
    }
    let beside = (data["beside"] as? [[String: Any]]) ?? []
    if !beside.isEmpty {
        let names = beside.map { one -> String in
            guard one["session_id"] is String else {
                return zh ? "一段私密或已删除的对话" : "one that is private or deleted"
            }
            let title = (one["title"] as? String) ?? ""
            return "“" + (title.isEmpty ? (zh ? "未命名" : "Untitled") : title) + "”"
        }.joined(separator: zh ? "、" : ", ")
        facts.append(zh
            ? "同一时间有其他对话在这个文件夹里工作：\(names)。其中一些改动可能是它们做的。"
            : "Other conversations worked in this folder at the same time: \(names). Some of these changes can be theirs.")
    }
    return facts
}

private func formatUnifiedDiff(_ text: String, theme: PresentationTheme) -> NSAttributedString {
    let result = NSMutableAttributedString()
    let font = UIFont.monospacedSystemFont(ofSize: 12.5, weight: .regular)
    let addBg = UIColor.systemGreen.withAlphaComponent(0.14)
    let delBg = UIColor.systemRed.withAlphaComponent(0.14)
    let hunkColor = theme.list.itemAccentColor
    let primaryColor = theme.list.itemPrimaryTextColor
    let secondaryColor = theme.list.itemSecondaryTextColor

    for line in text.components(separatedBy: "\n") {
        var attrs: [NSAttributedString.Key: Any] = [.font: font, .foregroundColor: primaryColor]
        if line.hasPrefix("+") && !line.hasPrefix("+++") {
            attrs[.foregroundColor] = UIColor.systemGreen
            attrs[.backgroundColor] = addBg
        } else if line.hasPrefix("-") && !line.hasPrefix("---") {
            attrs[.foregroundColor] = UIColor.systemRed
            attrs[.backgroundColor] = delBg
        } else if line.hasPrefix("@@") {
            attrs[.foregroundColor] = hunkColor
        } else if line.hasPrefix("diff ") || line.hasPrefix("index ") || line.hasPrefix("---") || line.hasPrefix("+++") {
            attrs[.foregroundColor] = secondaryColor
        }
        result.append(NSAttributedString(string: line + "\n", attributes: attrs))
    }
    return result
}
