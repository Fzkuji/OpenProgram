import UIKit

/// `/share` and `/export` of a conversation, as the system's own alerts: what
/// a link shows, who can open it, for how long and with which password, and
/// the formats of a file. The computer makes the copy and serves the link;
/// this only asks it. The file needs nothing of Telegram's source, so it can
/// be type-checked with `AppLanguage` alone.
@MainActor
enum ShareAlert {
    /// One of the computer's calls: method, path, body, and what it answered.
    typealias Call = (_ method: String, _ path: String, _ body: [String: Any]?, _ answer: @escaping @MainActor (Any?) -> Void) -> Void
    /// A file of the computer: its content, or nil and the reason.
    typealias Fetch = (_ path: String, _ answer: @escaping @MainActor (_ content: Data?, _ said: String) -> Void) -> Void

    private static var zh: Bool {
        return AppLanguage.isChinese
    }

    // MARK: - A link

    static func share(chatId: String, call: @escaping Call) {
        call("GET", "/api/shares?session_id=\(chatId)", nil) { answer in
            guard let listing = answer as? [String: Any], let reach = listing["reach"] as? [String: Any] else {
                Self.say(zh ? "无法分享" : "Not Shared", zh ? "电脑没有回应，或者电脑上的 OpenProgram 版本还不支持分享链接。" : "The computer did not answer, or its version of OpenProgram has no shared links yet.")
                return
            }
            let links = listing["shares"] as? [[String: Any]] ?? []
            Self.askParts(chatId: chatId, reach: reach, links: links, call: call)
        }
    }

    private static func askParts(chatId: String, reach: [String: Any], links: [[String: Any]], call: @escaping Call) {
        let lan = reach["lan"] as? Bool == true
        let tailnet = reach["tailnet"] as? Bool == true
        var actions: [UIAlertAction] = []
        var message: String
        if lan || tailnet {
            message = zh
                ? "链接打开的是这个对话当前内容的副本，由你的电脑提供。只有电脑开机且 OpenProgram 正在运行时才能打开，内容不会发布到互联网。已知的密钥和密码会从副本中移除。"
                : "A link opens a copy of this conversation as it is now, and your computer serves it. It opens only while the computer is on and OpenProgram runs. Nothing is put on the internet. Known keys and passwords are removed from the copy."
            let choices: [(String, [String: Any])] = [
                (zh ? "仅消息" : "Messages Only", [:]),
                (zh ? "消息和文件" : "Messages and Files", ["files": true]),
                (zh ? "全部，含工具调用和思考过程" : "All, with Tool Calls and Thinking", ["files": true, "tools": true, "thinking": true]),
            ]
            for (title, parts) in choices {
                actions.append(UIAlertAction(title: title, style: .default) { _ in
                    Self.askWho(parts: parts, lan: lan, tailnet: tailnet) { body in
                        Self.make(chatId: chatId, body: body, call: call)
                    }
                })
            }
        } else {
            message = zh ? "电脑没有连接可以打开链接的网络，请连接后重试。" : "The computer is on no network a link could be opened from. Connect it, then try again."
        }
        if !links.isEmpty {
            actions.append(UIAlertAction(title: zh ? "已有链接（\(links.count)）" : "Links There Are (\(links.count))", style: .default) { _ in
                Self.list(links, reach: reach, call: call)
            })
        }
        Self.ask(zh ? "用链接分享" : "Share by Link", message, actions)
    }

    private static func askWho(parts: [String: Any], lan: Bool, tailnet: Bool, then: @escaping @MainActor ([String: Any]) -> Void) {
        guard lan, tailnet else {
            Self.askTime(body: parts.merging(["ways": [lan ? "lan" : "tailnet"]]) { $1 }, problem: "", then: then)
            return
        }
        let choices: [(String, [String])] = [
            (Self.name(of: "lan"), ["lan"]),
            (Self.name(of: "tailnet"), ["tailnet"]),
            (zh ? "两者" : "Both", ["lan", "tailnet"]),
        ]
        Self.ask(
            zh ? "谁可以打开" : "Who Can Open It",
            zh ? "电脑所在网络是指同一 Wi-Fi 或有线网络中的设备。Tailscale 网络是指你自己装有 Tailscale 的设备。" : "The computer's network is the devices on the same Wi-Fi or cable. Your tailnet is your own devices with Tailscale.",
            choices.map { title, ways in
                UIAlertAction(title: title, style: .default) { _ in
                    Self.askTime(body: parts.merging(["ways": ways]) { $1 }, problem: "", then: then)
                }
            }
        )
    }

    private static func askTime(body: [String: Any], problem: String, then: @escaping @MainActor ([String: Any]) -> Void) {
        let message = zh ? "可以设置密码，至少 6 个字符；留空表示不设密码。" : "A password is optional and has at least 6 characters."
        let alert = UIAlertController(title: zh ? "有效期" : "How Long", message: problem.isEmpty ? message : "\(problem)\n\(message)", preferredStyle: .alert)
        alert.addTextField { input in
            input.placeholder = zh ? "密码（可选）" : "Password (optional)"
            input.isSecureTextEntry = true
            input.autocapitalizationType = .none
            input.autocorrectionType = .no
            input.textContentType = .oneTimeCode
        }
        let times: [(String, Any)] = [
            (zh ? "1 小时" : "1 Hour", 1),
            (zh ? "1 天" : "1 Day", 24),
            (zh ? "7 天" : "7 Days", 168),
            (zh ? "直到我手动结束" : "Until I End It", NSNull()),
        ]
        for (title, hours) in times {
            alert.addAction(UIAlertAction(title: title, style: .default) { [weak alert] _ in
                let password = alert?.textFields?.first?.text ?? ""
                if !password.isEmpty, !(6 ... 200).contains(password.unicodeScalars.count) {
                    Self.askTime(body: body, problem: zh ? "密码需要 6 至 200 个字符。" : "The password needs 6 to 200 characters.", then: then)
                    return
                }
                then(body.merging(["hours": hours, "password": password]) { $1 })
            })
        }
        alert.addAction(UIAlertAction(title: zh ? "取消" : "Cancel", style: .cancel))
        Self.present(alert)
    }

    private static func make(chatId: String, body: [String: Any], call: @escaping Call) {
        let whole = body.merging(["kind": "conversation", "session_id": chatId, "language": zh ? "zh" : "en"]) { $1 }
        Self.wait(zh ? "正在生成副本…" : "Making the Copy…") { done in
            call("POST", "/api/shares", whole) { answer in
                done { Self.answered(answer, title: zh ? "链接已生成" : "The Link Is Ready", call: call) }
            }
        }
    }

    /// The link a call answered with, or why there is none.
    private static func answered(_ answer: Any?, title: String, call: @escaping Call) {
        guard let reply = answer as? [String: Any], let share = reply["share"] as? [String: Any] else {
            Self.say(zh ? "没有完成" : "Not Done", Self.reason(answer))
            return
        }
        Self.show(share, reach: reply["reach"] as? [String: Any] ?? [:], title: title, call: call)
    }

    private static func show(_ share: [String: Any], reach: [String: Any], title: String, call: @escaping Call) {
        let id = share["id"] as? String ?? ""
        var lines: [String] = []
        var addresses: [(String, URL)] = []
        for link in share["links"] as? [[String: Any]] ?? [] {
            let way = Self.name(of: link["way"] as? String ?? "")
            if let text = link["url"] as? String, let url = URL(string: text), !text.isEmpty {
                addresses.append((way, url))
                lines.append("\(way)\n\(text)")
            } else {
                lines.append(zh ? "\(way)：当前没有地址" : "\(way): no address now")
            }
        }
        lines.append(Self.until(share) + "\n" + (zh ? "电脑需要保持开机并运行 OpenProgram。" : "The computer has to be on, with OpenProgram running."))
        if let removed = share["secrets_removed"] as? Int, removed > 0 {
            lines.append(zh ? "已从副本中移除 \(removed) 处疑似凭据的内容。" : "Removed from the copy, as they look like secrets: \(removed).")
        }
        if let left = share["left_out"] as? Int, left > 0 {
            lines.append(zh ? "有 \(left) 个文件未包含在内：文件过大、已隐藏，或名称表明含有凭据。" : "Files left out as too large, hidden or named like a secret: \(left).")
        }
        if let warning = reach["warning"] as? String, !warning.isEmpty {
            let command = reach["firewall_command"] as? String ?? ""
            lines.append(zh && !command.isEmpty ? "电脑的 Windows 防火墙阻止了其他设备打开链接。请在电脑上以管理员身份在 PowerShell 中运行：\(command)" : warning)
        }
        var actions: [UIAlertAction] = []
        for (way, url) in addresses {
            let to = addresses.count > 1 ? (zh ? "（\(way)）" : " (\(way))") : ""
            actions.append(UIAlertAction(title: (zh ? "发送…" : "Send…") + to, style: .default) { _ in
                Self.give([url])
            })
        }
        if let url = addresses.first?.1 {
            actions.append(UIAlertAction(title: zh ? "复制地址" : "Copy the Address", style: .default) { _ in
                UIPasteboard.general.string = url.absoluteString
            })
        }
        actions.append(UIAlertAction(title: zh ? "更新副本" : "Update the Copy", style: .default) { _ in
            Self.wait(zh ? "正在生成副本…" : "Making the Copy…") { done in
                call("POST", "/api/shares/\(id)/update", [:]) { answer in
                    done { Self.answered(answer, title: zh ? "副本已更新" : "The Copy Was Updated", call: call) }
                }
            }
        })
        actions.append(UIAlertAction(title: zh ? "结束链接" : "End the Link", style: .destructive) { _ in
            call("DELETE", "/api/shares/\(id)", nil) { answer in
                let ended = (answer as? [String: Any])?["shares"] != nil
                Self.say(ended ? (zh ? "链接已结束" : "The Link Has Ended") : (zh ? "没有完成" : "Not Done"), ended ? "" : Self.reason(answer))
            }
        })
        Self.ask(title, lines.joined(separator: "\n\n"), actions, close: zh ? "完成" : "Done")
    }

    private static func list(_ links: [[String: Any]], reach: [String: Any], call: @escaping Call) {
        Self.ask(zh ? "这个对话的链接" : "Links to This Conversation", "", links.map { share in
            let views = share["views"] as? Int ?? 0
            let title = Self.until(share) + (zh ? " · 已打开 \(views) 次" : " · opened \(views)×")
            return UIAlertAction(title: title, style: .default) { _ in
                Self.show(share, reach: reach, title: zh ? "分享链接" : "Shared Link", call: call)
            }
        })
    }

    private static func name(of way: String) -> String {
        if way == "tailnet" {
            return zh ? "我的 Tailscale 网络" : "My Tailnet"
        }
        return zh ? "电脑所在网络" : "The Computer's Network"
    }

    private static func until(_ share: [String: Any]) -> String {
        guard let ends = share["expires_at"] as? Double else {
            return zh ? "在你结束前一直有效" : "Until you end it"
        }
        let format = DateFormatter()
        format.locale = AppLanguage.locale
        format.dateStyle = .medium
        format.timeStyle = .short
        let at = format.string(from: Date(timeIntervalSince1970: ends))
        return zh ? "有效期至 \(at)" : "Until \(at)"
    }

    // MARK: - A file

    static func export(chatId: String, fetch: @escaping Fetch) {
        let formats: [(String, String)] = [("PDF", "pdf"), (zh ? "HTML 网页" : "HTML Page", "html"), ("Markdown", "md")]
        Self.ask(
            zh ? "导出对话" : "Export the Conversation",
            zh ? "包含工具调用，已知的密钥和密码会被移除。" : "With its tool calls, without known keys and passwords.",
            formats.map { title, format in
                UIAlertAction(title: title, style: .default) { _ in
                    Self.wait(zh ? "正在生成文件…" : "Making the File…") { done in
                        fetch("/api/sessions/\(chatId)/export?format=\(format)&language=\(zh ? "zh" : "en")") { content, said in
                            done { Self.received(content, said: said, format: format) }
                        }
                    }
                }
            }
        )
    }

    private static func received(_ content: Data?, said: String, format: String) {
        let failed = zh ? "没有导出" : "Not Exported"
        guard let content else {
            Self.say(failed, said)
            return
        }
        // In a folder of its own: two conversations may have one title.
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        let file = folder.appendingPathComponent(said.isEmpty ? "conversation.\(format)" : said)
        do {
            try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
            try content.write(to: file, options: .completeFileProtection)
        } catch {
            Self.say(failed, error.localizedDescription)
            return
        }
        Self.give([file]) {
            try? FileManager.default.removeItem(at: folder)
        }
    }

    // MARK: - The system's own views

    private static func reason(_ answer: Any?) -> String {
        guard let reply = answer as? [String: Any] else {
            return zh ? "电脑没有回应。" : "The computer did not answer."
        }
        if zh, let said = reply["message_zh"] as? String, !said.isEmpty {
            return said
        }
        return reply["error"] as? String ?? reply["detail"] as? String ?? (zh ? "电脑没有说明原因。" : "The computer gave no reason.")
    }

    private static func say(_ title: String, _ message: String) {
        Self.ask(title, message, [], close: zh ? "好" : "OK")
    }

    private static func ask(_ title: String, _ message: String, _ actions: [UIAlertAction], close: String? = nil) {
        let alert = UIAlertController(title: title, message: message.isEmpty ? nil : message, preferredStyle: .alert)
        for action in actions {
            alert.addAction(action)
        }
        let closing = UIAlertAction(title: close ?? (zh ? "取消" : "Cancel"), style: .cancel)
        alert.addAction(closing)
        if actions.isEmpty {
            alert.preferredAction = closing
        }
        Self.present(alert)
    }

    /// Shows that something is going on until `work` calls what it is given, with what comes after.
    private static func wait(_ title: String, _ work: @escaping @MainActor (@escaping @MainActor (@escaping @MainActor () -> Void) -> Void) -> Void) {
        let alert = UIAlertController(title: title, message: nil, preferredStyle: .alert)
        // An alert that is still coming up cannot be dismissed, so the work begins when it is there.
        Self.top()?.present(alert, animated: true) {
            work { next in
                alert.dismiss(animated: true) { next() }
            }
        }
    }

    private static func give(_ items: [Any], finished: (@MainActor () -> Void)? = nil) {
        guard let presenter = Self.top() else {
            return
        }
        let sheet = UIActivityViewController(activityItems: items, applicationActivities: nil)
        sheet.completionWithItemsHandler = { _, _, _, _ in finished?() }
        // An iPad shows it at a place.
        sheet.popoverPresentationController?.sourceView = presenter.view
        sheet.popoverPresentationController?.sourceRect = CGRect(x: presenter.view.bounds.midX, y: presenter.view.bounds.midY, width: 0, height: 0)
        sheet.popoverPresentationController?.permittedArrowDirections = []
        presenter.present(sheet, animated: true)
    }

    private static func present(_ controller: UIViewController) {
        Self.top()?.present(controller, animated: true)
    }

    private static func top() -> UIViewController? {
        let windows = UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }.flatMap { $0.windows }
        var controller = (windows.first(where: { $0.isKeyWindow }) ?? windows.first)?.rootViewController
        while let presented = controller?.presentedViewController, !presented.isBeingDismissed {
            controller = presented
        }
        return controller
    }
}
