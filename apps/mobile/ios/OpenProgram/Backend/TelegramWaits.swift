import Foundation
import TelegramApi

/// An open or recently resolved permission approval or agent question wait,
/// rendered in Telegram as a bot message with native inline keyboard buttons.
final class TelegramWaitItem {
    let id: String
    let orderIndex: Int
    let sessionId: String
    var kind: String
    var executionId: String
    var waitGeneration: Int
    var expectedVersion: Int
    var allowedScopes: [String]
    var prompt: String
    var detail: String
    var tool: String?
    var argsText: String?
    var riskLevel: String?
    var reason: String?
    var writeRoot: String?
    var askedBy: String?
    var options: [String]
    var multi: Bool
    var allowCustom: Bool
    var requiredCapabilities: [String]
    var targetApp: String?
    /// The page or command that asks for a password, a PIN or a code, and its fields.
    var secureForm: Wire.SecureForm?
    var createdAt: Int32
    var selectedOptions = Set<Int>()
    /// The command carrying the answer, until the computer reports its result.
    var sendingCommand: String?
    /// Why the last answer was not accepted.
    var refusal: String?
    /// The computer no longer holds this request open, and no answer from here closed it.
    var closed = false
    var resolvedSummary: String?

    init?(from dict: [String: Any], orderIndex: Int) {
        guard let id = dict["id"] as? String, !id.isEmpty,
              let sessionId = dict["session_id"] as? String, !sessionId.isEmpty else {
            return nil
        }
        self.id = id
        self.orderIndex = orderIndex
        self.sessionId = sessionId
        self.kind = (dict["kind"] as? String) ?? "question"
        self.executionId = (dict["execution_id"] as? String) ?? ""
        self.waitGeneration = (dict["wait_generation"] as? Int) ?? 0
        self.expectedVersion = (dict["expected_version"] as? Int) ?? 0
        self.allowedScopes = (dict["allowed_scopes"] as? [String]) ?? ["once"]
        self.prompt = (dict["prompt"] as? String) ?? ""
        self.detail = (dict["detail"] as? String) ?? ""
        self.tool = dict["tool"] as? String
        if let args = dict["args"], !(args is NSNull) {
            if let s = args as? String {
                self.argsText = s
            } else if let data = try? JSONSerialization.data(withJSONObject: args, options: [.prettyPrinted, .sortedKeys, .fragmentsAllowed]),
                      let s = String(data: data, encoding: .utf8) {
                self.argsText = s
            }
        }
        self.riskLevel = dict["risk_level"] as? String
        self.reason = dict["reason"] as? String
        self.writeRoot = dict["write_root"] as? String
        self.askedBy = dict["asked_by"] as? String
        self.options = Self.parseOptions(dict["options"])
        self.multi = (dict["multi"] as? Bool) ?? false
        self.secureForm = (dict["secure_form"] as? [String: Any]).map { Wire.SecureForm(json: $0) }
        // A reply typed into the chat goes to the agent, so it never answers a protected form.
        self.allowCustom = self.secureForm == nil && ((dict["allow_custom"] as? Bool) ?? true)
        if let reqCaps = dict["required_capabilities"] as? [String], !reqCaps.isEmpty {
            self.requiredCapabilities = reqCaps
        } else if let caps = dict["capabilities"] as? [[String: Any]] {
            self.requiredCapabilities = caps.compactMap { $0["id"] as? String }
        } else {
            self.requiredCapabilities = []
        }
        if let target = (dict["target_app"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines), !target.isEmpty {
            self.targetApp = target
        } else {
            self.targetApp = nil
        }
        let ts = (dict["created_at"] as? Double) ?? Date().timeIntervalSince1970
        self.createdAt = Int32(ts > 0 ? ts : Date().timeIntervalSince1970)
    }

    private static func parseOptions(_ raw: Any?) -> [String] {
        guard let list = raw as? [Any] else { return [] }
        return list.compactMap { item in
            if let s = item as? String { return s }
            if let d = item as? [String: Any] {
                return (d["label"] as? String) ?? (d["title"] as? String) ?? (d["value"] as? String)
            }
            return nil
        }
    }

    var isOpen: Bool {
        return self.resolvedSummary == nil && !self.closed
    }

    /// Open, with no answer on its way.
    var acceptsAnswer: Bool {
        return self.isOpen && self.sendingCommand == nil
    }

    /// Takes the version and generation of a newer report of the same wait.
    /// Both only increase, so an older report that arrives late changes nothing.
    func refresh(from dict: [String: Any]) {
        self.expectedVersion = max(self.expectedVersion, (dict["expected_version"] as? Int) ?? 0)
        self.waitGeneration = max(self.waitGeneration, (dict["wait_generation"] as? Int) ?? 0)
    }

    /// Says that `summary` was not accepted and why. `code` is the computer's
    /// rejection code; nil when no result came.
    static func refusal(of summary: String, code: String?) -> String {
        let zh = Self.isChinese
        guard let code else {
            return zh ? "“\(summary)”未得到电脑确认，请重试。" : "“\(summary)” was not confirmed by the computer. Try again."
        }
        let reason: String
        switch code {
        case "wait_generation", "wait_expired", "wait_not_found", "stale_live_owner":
            reason = zh ? "请求已关闭" : "the request is already closed"
        case "not_found":
            // Also the answer for a task that runs on another computer, whose
            // request can still be open there.
            reason = zh ? "这台电脑上没有该任务，或这台手机无权访问" : "this computer does not have the task, or this phone may not access it"
        case "stale_version":
            reason = zh ? "任务状态已变化" : "the task has changed since"
        case "secure_input_incomplete":
            reason = zh ? "请填写每一项" : "every field needs a value"
        case "secure_input_too_long":
            reason = zh ? "有一项超过了允许的长度" : "one entry is longer than its field takes"
        case "secure_input_not_text":
            reason = zh ? "每一项只能是一行文字" : "an entry is one line of text"
        case "secure_input_busy":
            reason = zh ? "agent 正在操作这个页面，请稍后再试" : "the agent is using this page right now, try again in a moment"
        case "secure_input_moved_on":
            reason = zh ? "提问之后页面或命令已经变化，没有填入任何内容" : "the page or the command has changed since the question, so nothing was filled in"
        case "secure_input_failed":
            reason = zh ? "页面或命令没有接受输入" : "the page or the command did not take it"
        case "secure_input_unavailable":
            reason = zh ? "发出请求的运行已经结束" : "the run that asked has ended"
        case "unauthorized", "forbidden":
            reason = zh ? "这台手机没有权限" : "this phone is not authorized"
        default:
            reason = zh ? "电脑拒绝了该命令（\(code)）" : "the computer rejected the command (\(code))"
        }
        return zh ? "“\(summary)”未被接受：\(reason)。" : "“\(summary)” was not accepted: \(reason)."
    }

    private static var isChinese: Bool {
        return Locale.preferredLanguages.first?.hasPrefix("zh") == true
    }

    private static func scopeTitle(_ scope: String, zh: Bool) -> String {
        switch scope {
        case "once":
            return zh ? "允许一次" : "Allow Once"
        case "session":
            return zh ? "本对话允许" : "Allow for Chat"
        case "always":
            return zh ? "始终允许" : "Always Allow"
        default:
            return scope
        }
    }

    private static func capabilityTitle(_ id: String, zh: Bool) -> String {
        switch id {
        case "screen_recording":
            return zh ? "屏幕录制" : "Screen Recording"
        case "accessibility":
            return zh ? "辅助功能" : "Accessibility"
        case "input_monitoring":
            return zh ? "输入监控" : "Input Monitoring"
        case "microphone":
            return zh ? "麦克风" : "Microphone"
        case "camera":
            return zh ? "相机" : "Camera"
        case "calendar":
            return zh ? "日历" : "Calendar"
        case "reminders":
            return zh ? "提醒事项" : "Reminders"
        case "contacts":
            return zh ? "通讯录" : "Contacts"
        default:
            return id
        }
    }

    /// Markdown text + native Telegram inline keyboard for this wait.
    func render() -> (markdown: String, digest: String, replyMarkup: Api.ReplyMarkup?) {
        let zh = Self.isChinese
        var lines: [String] = []
        if self.kind == "system_access" {
            let capNames = self.requiredCapabilities.map { Self.capabilityTitle($0, zh: zh) }
            let capList = capNames.joined(separator: zh ? "、" : ", ")
            lines.append(zh ? "**需要电脑系统权限**" : "**Computer System Access Required**")
            if !capList.isEmpty {
                if let targetApp = self.targetApp {
                    lines.append(zh ? "操作 \(targetApp) 需要电脑上的：\(capList)" : "Needs \(capList) on the execution computer to use \(targetApp)")
                } else {
                    lines.append(zh ? "需要电脑上的权限：\(capList)" : "Needs \(capList) on the execution computer")
                }
            } else if !self.prompt.isEmpty {
                lines.append(self.prompt)
            }
            if !self.detail.isEmpty {
                lines.append(self.detail)
            }
            if let summary = self.resolvedSummary {
                lines.append("\n✓ \(summary)")
                let md = lines.joined(separator: "\n")
                return (md, md + "\u{1}resolved", nil)
            }
            lines.append(zh ? "请在已配对的电脑上打开 OpenProgram 完成授权，授权后会自动继续。" : "Grant this permission in OpenProgram on your computer; the task will resume automatically.")
            let md = lines.joined(separator: "\n")
            return (md, md + "\u{1}system_access", nil)
        }
        if self.kind == "approval" {
            let toolName = self.tool ?? (zh ? "工具调用" : "Tool Action")
            let risk = self.riskLevel.map { " (\($0))" } ?? ""
            lines.append(zh ? "**需要权限审批：`\(toolName)`**\(risk)" : "**Approval Required: `\(toolName)`**\(risk)")
            if let askedBy = self.askedBy, !askedBy.isEmpty {
                lines.append(zh ? "来自：\(askedBy)" : "From: \(askedBy)")
            }
            if let reason = self.reason, !reason.isEmpty {
                lines.append(reason)
            }
            if !self.detail.isEmpty {
                lines.append(self.detail)
            }
            if let writeRoot = self.writeRoot, !writeRoot.isEmpty {
                lines.append(zh ? "写入目录：`\(writeRoot)`" : "Write directory: `\(writeRoot)`")
            }
            if let args = self.argsText, !args.isEmpty {
                let clipped = args.count > 600 ? String(args.prefix(600)) + "\n…" : args
                lines.append("```\n\(clipped)\n```")
            }
        } else {
            let site = self.secureForm?.site ?? ""
            let header: String
            if self.secureForm == nil {
                header = zh ? "**智能体提问**" : "**Agent Question**"
            } else if site.isEmpty {
                header = zh ? "**命令需要受保护的输入**" : "**A Command Asks for Protected Input**"
            } else {
                header = zh ? "**\(site) 需要受保护的输入**" : "**\(site) Asks for Protected Input**"
            }
            lines.append(header)
            if let askedBy = self.askedBy, !askedBy.isEmpty {
                lines.append(zh ? "来自：\(askedBy)" : "From: \(askedBy)")
            }
            if !self.prompt.isEmpty {
                lines.append(self.prompt)
            }
            if !self.detail.isEmpty {
                lines.append(self.detail)
            }
            if let form = self.secureForm {
                if let place = form.address ?? form.command, !place.isEmpty {
                    lines.append("`\(place)`")
                }
                if self.acceptsAnswer {
                    lines.append(zh ? "_请用下面的按钮填写。发到聊天里的文字会交给 agent。_" : "_Use the button below. Text sent to the chat goes to the agent._")
                }
            }
            if self.acceptsAnswer && self.allowCustom {
                lines.append(zh ? "_可直接回复自定义内容_" : "_Send a message to type a custom reply_")
            }
        }

        if let summary = self.resolvedSummary {
            lines.append("\n✓ \(summary)")
            let md = lines.joined(separator: "\n")
            return (md, md + "\u{1}resolved", nil)
        }
        if let refusal = self.refusal {
            lines.append("\n✗ \(refusal)")
        }
        if !self.acceptsAnswer {
            if self.closed {
                lines.append(zh ? "\n此请求已结束。" : "\nThis request has ended.")
            } else {
                lines.append(zh ? "\n正在发送…" : "\nSending…")
            }
            let md = lines.joined(separator: "\n")
            return (md, md + "\u{1}locked", nil)
        }

        var rows: [Api.KeyboardInlineButtonRow] = []
        if self.kind == "approval" {
            let scopes = self.allowedScopes.isEmpty ? ["once"] : self.allowedScopes
            for scope in scopes {
                let styleFlags: Int32 = scope == "once" ? (1 << 0) : (1 << 2)
                let btn = Api.KeyboardInlineButton.keyboardInlineButton(.init(
                    flags: 1 << 10,
                    style: .keyboardButtonStyle(.init(flags: styleFlags, icon: nil)),
                    text: Self.scopeTitle(scope, zh: zh),
                    type: .inlineButtonTypeCallback(.init(flags: 0, data: Buffer(data: Data("opw:\(self.id):approve:\(scope)".utf8))))
                ))
                rows.append(.keyboardInlineButtonRow(.init(buttons: [btn])))
            }
            let declineBtn = Api.KeyboardInlineButton.keyboardInlineButton(.init(
                flags: 1 << 10,
                style: .keyboardButtonStyle(.init(flags: 1 << 1, icon: nil)),
                text: zh ? "拒绝" : "Decline",
                type: .inlineButtonTypeCallback(.init(flags: 0, data: Buffer(data: Data("opw:\(self.id):decline".utf8))))
            ))
            rows.append(.keyboardInlineButtonRow(.init(buttons: [declineBtn])))
        } else {
            for (index, option) in self.options.enumerated() {
                if self.multi {
                    let picked = self.selectedOptions.contains(index)
                    let label = (picked ? "✓ " : "○ ") + option
                    let btn = Api.KeyboardInlineButton.keyboardInlineButton(.init(
                        flags: picked ? (1 << 10) : 0,
                        style: picked ? .keyboardButtonStyle(.init(flags: 1 << 0, icon: nil)) : nil,
                        text: label,
                        type: .inlineButtonTypeCallback(.init(flags: 0, data: Buffer(data: Data("opw:\(self.id):tog:\(index)".utf8))))
                    ))
                    rows.append(.keyboardInlineButtonRow(.init(buttons: [btn])))
                } else {
                    let btn = Api.KeyboardInlineButton.keyboardInlineButton(.init(
                        flags: 0,
                        style: nil,
                        text: option,
                        type: .inlineButtonTypeCallback(.init(flags: 0, data: Buffer(data: Data("opw:\(self.id):opt:\(index)".utf8))))
                    ))
                    rows.append(.keyboardInlineButtonRow(.init(buttons: [btn])))
                }
            }
            var footer: [Api.KeyboardInlineButton] = []
            if self.secureForm != nil {
                footer.append(.keyboardInlineButton(.init(
                    flags: 1 << 10,
                    style: .keyboardButtonStyle(.init(flags: 1 << 0, icon: nil)),
                    text: zh ? "填写" : "Fill In",
                    type: .inlineButtonTypeCallback(.init(flags: 0, data: Buffer(data: Data("opw:\(self.id):form".utf8))))
                )))
            }
            if self.multi {
                footer.append(.keyboardInlineButton(.init(
                    flags: 1 << 10,
                    style: .keyboardButtonStyle(.init(flags: 1 << 0, icon: nil)),
                    text: zh ? "提交" : "Submit",
                    type: .inlineButtonTypeCallback(.init(flags: 0, data: Buffer(data: Data("opw:\(self.id):submit".utf8))))
                )))
            }
            footer.append(.keyboardInlineButton(.init(
                flags: 1 << 10,
                style: .keyboardButtonStyle(.init(flags: 1 << 1, icon: nil)),
                text: zh ? "跳过 / 拒绝" : "Decline",
                type: .inlineButtonTypeCallback(.init(flags: 0, data: Buffer(data: Data("opw:\(self.id):decline".utf8))))
            )))
            rows.append(.keyboardInlineButtonRow(.init(buttons: footer)))
        }

        let md = lines.joined(separator: "\n")
        let selectedKey = self.selectedOptions.sorted().map(String.init).joined(separator: ",")
        return (md, md + "\u{1}open:\(selectedKey)", .replyInlineMarkup(.init(flags: 0, rows: rows)))
    }
}

extension TelegramServer {
    /// "Show more" under a tool call's result: `opr:<turn>:<row>:<block>`.
    private func handleShowMoreCallback(request: TelegramRequest, payload: String, reply: @escaping Reply) {
        let answer = { (message: String?) in
            reply(.value(TelegramResponse.data(Api.messages.BotCallbackAnswer.botCallbackAnswer(.init(flags: message == nil ? 0 : bits(0), message: message, url: nil, cacheTime: 0)))))
        }
        let place = payload.split(separator: ":").dropFirst().compactMap { Int($0) }
        guard place.count == 3, let chat = self.world.chat(self.world.named(request["peer"]), message: request.int32("msg_id")) else {
            answer("Expired")
            return
        }
        self.world.showMore(chat, turn: place[0], row: place[1], block: place[2]) { [weak self] refusal in
            if refusal == nil {
                self?.sync(chat)
            }
            answer(refusal)
        }
    }

    func registerWaits() {
        let world = self.world

        self.on("messages.getBotCallbackAnswer") { [weak self] request, reply in
            guard let rawData = request["data"] as? Data,
                  let payload = String(data: rawData, encoding: .utf8) else {
                reply(.value(TelegramResponse.data(Api.messages.BotCallbackAnswer.botCallbackAnswer(.init(flags: 0, message: nil, url: nil, cacheTime: 0)))))
                return
            }
            if payload.hasPrefix("opt:") {
                self?.handleThinkingTranslationCallback(request: request, payload: payload, reply: reply)
                return
            }
            if payload.hasPrefix("opr:") {
                self?.handleShowMoreCallback(request: request, payload: payload, reply: reply)
                return
            }
            guard payload.hasPrefix("opw:") else {
                reply(.value(TelegramResponse.data(Api.messages.BotCallbackAnswer.botCallbackAnswer(.init(flags: 0, message: nil, url: nil, cacheTime: 0)))))
                return
            }
            let parts = payload.split(separator: ":", maxSplits: 3, omittingEmptySubsequences: false).map(String.init)
            guard parts.count >= 3 else {
                reply(.value(TelegramResponse.data(Api.messages.BotCallbackAnswer.botCallbackAnswer(.init(flags: 0, message: nil, url: nil, cacheTime: 0)))))
                return
            }
            let waitId = parts[1]
            let action = parts[2]
            let arg = parts.count > 3 ? parts[3] : ""
            guard let (chat, wait) = world.wait(id: waitId) else {
                reply(.value(TelegramResponse.data(Api.messages.BotCallbackAnswer.botCallbackAnswer(.init(flags: bits(0), message: "Expired", url: nil, cacheTime: 0)))))
                return
            }
            guard wait.acceptsAnswer else {
                // A button of a keyboard Telegram has not taken away yet.
                reply(.value(TelegramResponse.data(Api.messages.BotCallbackAnswer.botCallbackAnswer(.init(flags: 0, message: nil, url: nil, cacheTime: 0)))))
                return
            }
            let zh = Locale.preferredLanguages.first?.hasPrefix("zh") == true
            // The message shows the result once the computer reports it; only
            // demo mode has one at once.
            let replyWithResult = {
                self?.sync(chat)
                let result = wait.resolvedSummary
                reply(.value(TelegramResponse.data(Api.messages.BotCallbackAnswer.botCallbackAnswer(.init(flags: result == nil ? 0 : bits(0), message: result, url: nil, cacheTime: 0)))))
            }
            switch action {
            case "tog":
                if let index = Int(arg) {
                    if wait.selectedOptions.contains(index) {
                        wait.selectedOptions.remove(index)
                    } else {
                        wait.selectedOptions.insert(index)
                    }
                    self?.sync(chat)
                }
                reply(.value(TelegramResponse.data(Api.messages.BotCallbackAnswer.botCallbackAnswer(.init(flags: 0, message: nil, url: nil, cacheTime: 0)))))
            case "approve":
                let scope = arg.isEmpty ? "once" : arg
                world.answerWait(wait, in: chat, answer: ["answer": "approve", "scope": scope], summary: zh ? "已允许（\(scope == "once" ? "一次" : scope == "session" ? "本对话" : "始终")）" : "Approved (\(scope))")
                replyWithResult()
            case "opt":
                guard let index = Int(arg), index >= 0, index < wait.options.count else {
                    reply(.value(TelegramResponse.data(Api.messages.BotCallbackAnswer.botCallbackAnswer(.init(flags: 0, message: nil, url: nil, cacheTime: 0)))))
                    return
                }
                let chosen = wait.options[index]
                world.answerWait(wait, in: chat, answer: chosen, summary: chosen)
                replyWithResult()
            case "submit":
                let chosen = wait.selectedOptions.sorted().compactMap { $0 >= 0 && $0 < wait.options.count ? wait.options[$0] : nil }
                guard !chosen.isEmpty else {
                    reply(.value(TelegramResponse.data(Api.messages.BotCallbackAnswer.botCallbackAnswer(.init(flags: bits(0), message: zh ? "请至少选择一项" : "Select at least one option", url: nil, cacheTime: 0)))))
                    return
                }
                let summary = chosen.joined(separator: ", ")
                world.answerWait(wait, in: chat, answer: chosen, summary: summary)
                replyWithResult()
            case "form":
                if let form = wait.secureForm {
                    DispatchQueue.main.async {
                        SecureFormAlert.show(form) { values in
                            world.queue.async {
                                world.fillWait(wait, in: chat, values: values, summary: zh ? "已填入，未保存" : "Filled in; not saved")
                                self?.sync(chat)
                            }
                        }
                    }
                }
                reply(.value(TelegramResponse.data(Api.messages.BotCallbackAnswer.botCallbackAnswer(.init(flags: 0, message: nil, url: nil, cacheTime: 0)))))
            case "decline":
                world.declineWait(wait, in: chat, summary: zh ? "已拒绝" : "Declined")
                replyWithResult()
            default:
                reply(.value(TelegramResponse.data(Api.messages.BotCallbackAnswer.botCallbackAnswer(.init(flags: 0, message: nil, url: nil, cacheTime: 0)))))
            }
        }
    }
}
