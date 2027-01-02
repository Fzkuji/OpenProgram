import UIKit

/// The files a folder brings that would instruct the agent or run something, as the system's own alerts: which
/// they are, their text, and what the person says about them (`/api/folder-trust`). The file needs nothing of
/// Telegram's source, so it can be type-checked with `AppLanguage` alone.
@MainActor
enum FolderTrustAlert {
    /// Keeps an answer, and gives the review as it is then; nil when the computer did not answer.
    typealias Decide = (_ body: [String: Any], _ done: @escaping @MainActor ([String: Any]?) -> Void) -> Void

    private static let listed = 8

    private static var zh: Bool {
        return AppLanguage.isChinese
    }

    /// `review` is what `/api/folder-trust` answered, empty when it did not.
    static func show(_ review: [String: Any], decide: @escaping Decide) {
        guard let state = review["state"] as? String else {
            Self.ask(zh ? "无法读取" : "Not Read", Self.reason(review), [], close: zh ? "好" : "OK")
            return
        }
        let folder = review["folder"] as? String ?? ""
        guard !folder.isEmpty else {
            Self.ask(zh ? "这个文件夹带有的文件" : "Files This Folder Brings", zh ? "此对话不在任何项目文件夹中工作。" : "This chat works in no project folder.", [], close: zh ? "好" : "OK")
            return
        }
        let files = state == "ask" ? review["pending"] as? [[String: Any]] ?? [] : []
        var place = folder
        if let computer = review["computer"] as? String, !computer.isEmpty {
            place += zh ? "（位于 \(computer)）" : " on \(computer)"
        }
        var lines = [place]
        var actions: [UIAlertAction] = []
        if files.isEmpty {
            lines.append(Self.words(review, state: state))
            if state != "ask" || Self.count(review, "agreed") + Self.count(review, "declined") > 0 {
                actions.append(UIAlertAction(title: zh ? "重新查看" : "Review Again", style: .default) { _ in
                    Self.answer("reset", files: [], decide: decide, showsNext: true)
                })
            }
        } else {
            lines.append(files.prefix(Self.listed).map { "\($0["path"] as? String ?? "") · \(Self.kind(of: $0))" }.joined(separator: "\n"))
            if files.count > Self.listed {
                lines.append(zh ? "另有 \(files.count - Self.listed) 个文件。" : "And \(files.count - Self.listed) more.")
            }
            lines.append(zh ? "这些文件的内容由编写它们的人决定。它们会向 Agent 下达指令，或在该电脑上直接运行程序。在你同意之前不会使用它们。" : "Whoever wrote these files decides what they say. They instruct the agent or run programs on that computer without asking again. Until you agree they are not used.")
            if review["starts"] as? Bool == false {
                lines.append(zh ? "在此之前，外部 Agent 不会在这个文件夹中启动。同意后请重新发送消息。" : "The outside agent does not start in this folder before that. Send your message again after you agreed.")
            }
            actions.append(UIAlertAction(title: zh ? "查看文件" : "Review Files", style: .default) { _ in
                Self.list(files, review: review, decide: decide)
            })
            actions.append(UIAlertAction(title: zh ? "使用这些文件" : "Use These Files", style: .default) { _ in
                Self.answer("files", files: files, decide: decide, showsNext: false)
            })
            actions.append(UIAlertAction(title: zh ? "始终信任此文件夹" : "Always Trust This Folder", style: .default) { _ in
                Self.answer("always", files: [], decide: decide, showsNext: false)
            })
            actions.append(UIAlertAction(title: zh ? "不使用" : "Never Use Them", style: .default) { _ in
                Self.answer("off", files: [], decide: decide, showsNext: false)
            })
        }
        if review["partial"] as? Bool == true {
            lines.append(zh ? "文件夹过大，无法完整查看：Agent 可能会遇到未在此列出的文件。" : "The folder is too large to be looked through completely: the agent may come upon a file that is not listed here.")
        }
        Self.ask(
            files.isEmpty ? (zh ? "这个文件夹带有的文件" : "Files This Folder Brings") : (zh ? "使用这个文件夹带有的文件？" : "Use the Files This Folder Brings?"),
            lines.joined(separator: "\n\n"),
            actions,
            close: files.isEmpty ? (zh ? "完成" : "Done") : (zh ? "以后再说" : "Not Now")
        )
    }

    private static func list(_ files: [[String: Any]], review: [String: Any], decide: @escaping Decide) {
        let back: @MainActor () -> Void = { Self.show(review, decide: decide) }
        Self.ask(zh ? "这个文件夹带有的文件" : "Files This Folder Brings", "", files.map { file in
            UIAlertAction(title: file["path"] as? String ?? "", style: .default) { _ in
                var lines = [Self.kind(of: file)]
                if file["changed"] as? Bool == true {
                    lines.append(zh ? "在你同意之后有改动" : "Changed since you agreed to it")
                }
                if let names = file["named_by"] as? [String], !names.isEmpty {
                    lines.append(zh ? "由 \(names.joined(separator: "、")) 引用；不使用此文件时，引用它的文件也不会使用" : "Named by \(names.joined(separator: ", ")), not used without it")
                }
                lines.append(file["text"] as? String ?? "")
                if file["cut"] as? Bool == true {
                    let size = file["size"] as? Int ?? 0
                    lines.append(zh ? "只显示开头部分，文件共 \(size) 字节。在 App 或浏览器中可以查看全部。" : "Only the beginning is shown; the file has \(size) bytes. The App or a browser shows all of it.")
                }
                Self.ask(file["path"] as? String ?? "", lines.joined(separator: "\n\n"), [], close: zh ? "返回" : "Back") {
                    Self.list(files, review: review, decide: decide)
                }
            }
        }, close: zh ? "返回" : "Back", closed: back)
    }

    /// `showsNext`: the review that comes of the answer is shown.
    private static func answer(_ answer: String, files: [[String: Any]], decide: @escaping Decide, showsNext: Bool) {
        var body: [String: Any] = ["answer": answer]
        if answer == "files" {
            // As they were shown: a file that has another text by now is asked about again.
            body["files"] = Dictionary(files.map { ($0["path"] as? String ?? "", $0["sha256"] as? String ?? "") }) { $1 }
        }
        decide(body) { next in
            guard let next, next["state"] is String else {
                Self.ask(zh ? "未保存" : "Not Saved", Self.reason(next), [], close: zh ? "好" : "OK")
                return
            }
            let waits = next["state"] as? String == "ask" && Self.count(next, "pending") > 0
            if showsNext || waits {
                Self.show(next, decide: decide)
            }
        }
    }

    // MARK: - Words

    private static func count(_ review: [String: Any], _ name: String) -> Int {
        return (review[name] as? [Any])?.count ?? 0
    }

    /// What was said about the folder, as `reviewWords` of the web app says it.
    private static func words(_ review: [String: Any], state: String) -> String {
        let by = review["by"] as? String
        if by == "setting" {
            if Self.count(review, "declined") > 0 {
                return zh ? "未开启新文件夹的查看，其中的文件都会使用；按你的选择，不使用这个项目的 hook。" : "New folders are not reviewed and their files are used, except this project's hooks, as you chose."
            }
            if Self.count(review, "agreed") > 0 {
                return zh ? "未开启新文件夹的查看，其中的文件都会使用；按你的同意使用这个项目的 hook，hook 有改动时会再次询问。" : "New folders are not reviewed and their files are used, this project's hooks as you agreed. A change to the hooks asks again."
            }
            return zh ? "未开启新文件夹的查看，所有文件夹中的文件都会使用。" : "New folders are not reviewed; the files of every folder are used."
        }
        if state == "all" {
            if by == "update" {
                return zh ? "这个文件夹在此功能推出之前就在使用，其中的文件会使用。技能、命令、Agent 和 OpenProgram 的 hook 在你信任之后才使用。" : "This folder was in use before files were reviewed; its files are used. Skills, commands, agents and OpenProgram's hooks are used once you trust them."
            }
            return zh ? "使用所有文件，包括以后新增的。" : "Every file is used, later ones too."
        }
        if state == "off" {
            return zh ? "不使用其中任何文件，也不再询问。" : "None of these files is used, and nothing is asked."
        }
        let (agreed, declined) = (Self.count(review, "agreed"), Self.count(review, "declined"))
        if agreed + declined == 0 {
            return zh ? "文件夹中没有这类文件。" : "The folder has no such files."
        }
        return zh ? "使用 \(agreed) 个文件，不使用 \(declined) 个。文件有改动时会再次询问。" : "Files used: \(agreed). Left out: \(declined). A change asks again."
    }

    private static func kind(of file: [String: Any]) -> String {
        switch file["kind"] as? String {
        case "instructions":
            return zh ? "给 Agent 的指令" : "Instructions to the agent"
        case "command":
            return zh ? "斜杠命令" : "Slash command"
        case "agent":
            return "Agent"
        case "plugins":
            return zh ? "要加载的插件" : "Plugins to load"
        case "settings":
            return zh ? "设置，可能包含 hook 和权限" : "Settings; can hold hooks and permissions"
        case "servers":
            return zh ? "要启动的 MCP 服务器" : "MCP servers to start"
        case "skill":
            return zh ? "技能" : "Skill"
        case "script":
            return zh ? "会运行的脚本" : "Script that is run"
        case "setup":
            return zh ? "准备新 worktree 的命令；只会提供给你选择，不会自动运行" : "Command that prepares a new worktree; offered to you, not run by itself"
        default:
            return zh ? "文件" : "File"
        }
    }

    private static func reason(_ answer: [String: Any]?) -> String {
        return answer.flatMap(AppLanguage.reason) ?? (zh ? "电脑没有回应，或者电脑上的 OpenProgram 版本还不支持。" : "The computer did not answer, or its version of OpenProgram has no such review yet.")
    }

    // MARK: - The system's own views

    private static func ask(_ title: String, _ message: String, _ actions: [UIAlertAction], close: String, closed: (@MainActor () -> Void)? = nil) {
        let alert = UIAlertController(title: title, message: message.isEmpty ? nil : message, preferredStyle: .alert)
        for action in actions {
            alert.addAction(action)
        }
        let closing = UIAlertAction(title: close, style: .cancel) { _ in closed?() }
        alert.addAction(closing)
        if actions.isEmpty {
            alert.preferredAction = closing
        }
        let windows = UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }.flatMap { $0.windows }
        var controller = (windows.first(where: { $0.isKeyWindow }) ?? windows.first)?.rootViewController
        while let presented = controller?.presentedViewController, !presented.isBeingDismissed {
            controller = presented
        }
        controller?.present(alert, animated: true)
    }
}
