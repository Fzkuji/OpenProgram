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
    var createdAt: Int32
    var selectedOptions = Set<Int>()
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
        self.allowCustom = (dict["allow_custom"] as? Bool) ?? true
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
        return self.resolvedSummary == nil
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
            let header = zh ? "**智能体提问**" : "**Agent Question**"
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
            if self.isOpen && self.allowCustom {
                lines.append(zh ? "_可直接回复自定义内容_" : "_Send a message to type a custom reply_")
            }
        }

        if let summary = self.resolvedSummary {
            lines.append("\n✓ \(summary)")
            let md = lines.joined(separator: "\n")
            return (md, md + "\u{1}resolved", nil)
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
            let zh = Locale.preferredLanguages.first?.hasPrefix("zh") == true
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
                self?.sync(chat)
                let approveMsg = wait.resolvedSummary
                reply(.value(TelegramResponse.data(Api.messages.BotCallbackAnswer.botCallbackAnswer(.init(flags: approveMsg == nil ? 0 : bits(0), message: approveMsg, url: nil, cacheTime: 0)))))
            case "opt":
                guard let index = Int(arg), index >= 0, index < wait.options.count else {
                    reply(.value(TelegramResponse.data(Api.messages.BotCallbackAnswer.botCallbackAnswer(.init(flags: 0, message: nil, url: nil, cacheTime: 0)))))
                    return
                }
                let chosen = wait.options[index]
                world.answerWait(wait, in: chat, answer: chosen, summary: chosen)
                self?.sync(chat)
                reply(.value(TelegramResponse.data(Api.messages.BotCallbackAnswer.botCallbackAnswer(.init(flags: bits(0), message: chosen, url: nil, cacheTime: 0)))))
            case "submit":
                let chosen = wait.selectedOptions.sorted().compactMap { $0 >= 0 && $0 < wait.options.count ? wait.options[$0] : nil }
                guard !chosen.isEmpty else {
                    reply(.value(TelegramResponse.data(Api.messages.BotCallbackAnswer.botCallbackAnswer(.init(flags: bits(0), message: zh ? "请至少选择一项" : "Select at least one option", url: nil, cacheTime: 0)))))
                    return
                }
                let summary = chosen.joined(separator: ", ")
                world.answerWait(wait, in: chat, answer: chosen, summary: summary)
                self?.sync(chat)
                reply(.value(TelegramResponse.data(Api.messages.BotCallbackAnswer.botCallbackAnswer(.init(flags: bits(0), message: summary, url: nil, cacheTime: 0)))))
            case "decline":
                world.declineWait(wait, in: chat, summary: zh ? "已拒绝" : "Declined")
                self?.sync(chat)
                let declineMsg = wait.resolvedSummary
                reply(.value(TelegramResponse.data(Api.messages.BotCallbackAnswer.botCallbackAnswer(.init(flags: declineMsg == nil ? 0 : bits(0), message: declineMsg, url: nil, cacheTime: 0)))))
            default:
                reply(.value(TelegramResponse.data(Api.messages.BotCallbackAnswer.botCallbackAnswer(.init(flags: 0, message: nil, url: nil, cacheTime: 0)))))
            }
        }
    }
}
