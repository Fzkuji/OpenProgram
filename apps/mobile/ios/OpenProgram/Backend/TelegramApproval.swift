import Foundation

/// What a tool wants to do, as a person reads it before allowing it: the
/// computer's question, and below it everything the tool is given. A field this
/// app has no name for is shown under its own.
struct TelegramApproval {
    struct Field {
        /// Empty for what the title names already, as a command.
        let label: String
        let value: String
        /// A text of its own, shown as code: a command, a file's content.
        let isBlock: Bool
        /// Why the tool asks, which the computer's words can hold too.
        let isReason: Bool
    }

    let title: String
    let fields: [Field]

    /// `question` is empty from a computer that does not word an approval.
    init(tool: String?, args: Any?, question: String) {
        let zh = AppLanguage.isChinese
        let input = TelegramToolWords.inputDict(from: args)
        let title = question.isEmpty ? Self.title(of: tool ?? "", args: args, input: input, zh: zh) : question
        self.title = title

        guard let input else {
            var text = ""
            Self.write(args, as: "", indent: "", to: &text, zh: zh)
            self.fields = text.isEmpty ? [] : [Field(label: "", value: text, isBlock: true, isReason: false)]
            return
        }
        var inline: [Field] = []
        var blocks: [Field] = []
        for key in input.keys.sorted(by: { (Self.place($0), $0) < (Self.place($1), $1) }) {
            let value = input[key]
            if key == "sandbox_permissions", value as? String == "require_escalated", question.isEmpty || tool?.hasSuffix(":sandbox-escalation") == true {
                // The title says it.
                continue
            }
            if key == "_sandbox_escalation", let escalation = value as? [String: Any] {
                // Which path or rule stopped it; its reason is a field of the call.
                for (part, label) in [("path", zh ? "被拦路径" : "Blocked path"), ("rule", zh ? "命中规则" : "Matched rule"), ("justification", Self.label("justification", zh: zh))] {
                    if let text = escalation[part] as? String, !text.isEmpty, part != "justification" || input[part] as? String != text {
                        inline.append(Field(label: label, value: text, isBlock: false, isReason: part == "justification"))
                    }
                }
                continue
            }
            guard let value, !(value is NSNull) else {
                continue
            }
            let label = Self.label(key, zh: zh)
            if let scalar = Self.scalar(value, zh: zh) {
                let isCode = Self.codes.contains(key.lowercased())
                if isCode || scalar.contains(where: \.isNewline) {
                    blocks.append(Field(label: Self.commands.contains(key.lowercased()) ? "" : label, value: scalar.isEmpty ? (zh ? "（空）" : "(empty)") : scalar, isBlock: true, isReason: false))
                } else if !title.hasSuffix(" " + scalar) {
                    inline.append(Field(label: label, value: scalar.isEmpty ? (zh ? "（空）" : "(empty)") : scalar, isBlock: false, isReason: ["justification", "reason"].contains(key)))
                }
                continue
            }
            var text = ""
            Self.write(value, as: "", indent: "", to: &text, zh: zh)
            blocks.append(Field(label: label, value: text.isEmpty ? (zh ? "（空）" : "(empty)") : text, isBlock: true, isReason: false))
        }
        self.fields = inline + blocks
    }

    /// The title of an approval without a question, in the words the steps of a reply have.
    private static func title(of tool: String, args: Any?, input: [String: Any]?, zh: Bool) -> String {
        let words = tool.components(separatedBy: ":")
        let name = words[0]
        let isOutside = words.last == "sandbox-escalation" || input?["_sandbox_escalation"] != nil || input?["sandbox_permissions"] as? String == "require_escalated"
        var title: String
        if name.isEmpty {
            title = zh ? "工具调用" : "Tool Action"
        } else if name == "permissions" {
            title = zh ? "额外权限" : "More Access"
        } else if case let (kind, verb) = TelegramToolWords.classify(name), kind == .shell {
            title = zh ? (isOutside ? "在沙箱外" : "") + "\(verb)命令" : "\(verb) a command" + (isOutside ? " outside the sandbox" : "")
        } else {
            let (kind, verb) = TelegramToolWords.classify(name)
            let files = kind == .edit ? self.files(of: input) : []
            if let first = files.first {
                let file = (first as NSString).lastPathComponent
                title = files.count == 1 ? "\(verb) \(file)" : zh ? "\(verb) \(file) 等 \(files.count) 个文件" : "\(verb) \(file) +\(files.count - 1)"
            } else {
                title = TelegramToolWords.action(for: ["tool": name, "input": args ?? ""])
            }
            if isOutside {
                title += zh ? "（在沙箱外）" : " outside the sandbox"
            }
        }
        return title
    }

    /// The files a patch names, or none.
    private static func files(of input: [String: Any]?) -> [String] {
        guard let patch = (input?["input"] ?? input?["patch"]) as? String else {
            return []
        }
        return patch.components(separatedBy: "\n").compactMap { line in
            ["*** Update File: ", "*** Add File: ", "*** Delete File: "].first(where: line.hasPrefix).map { String(line.dropFirst($0.count)) }
        }
    }

    private static func scalar(_ value: Any, zh: Bool) -> String? {
        if let text = value as? String {
            return text
        }
        guard let number = value as? NSNumber else {
            return nil
        }
        return CFGetTypeID(number) == CFBooleanGetTypeID() ? (number.boolValue ? (zh ? "是" : "Yes") : (zh ? "否" : "No")) : number.stringValue
    }

    /// A list or an object: a line for each of its values, set in below its name.
    private static func write(_ value: Any?, as name: String, indent: String, to text: inout String, zh: Bool) {
        guard let value, !(value is NSNull) else {
            return
        }
        func line(_ words: String) {
            text += (text.isEmpty ? "" : "\n") + indent + words
        }
        let named = name.isEmpty ? "" : name + (zh ? "：" : ": ")
        if let scalar = self.scalar(value, zh: zh) {
            guard !named.isEmpty, scalar.contains(where: \.isNewline) else {
                line(named + scalar)
                return
            }
            line(name + (zh ? "：" : ":"))
            text += "\n" + scalar
            return
        }
        var inner = indent
        if !name.isEmpty {
            line(name + (zh ? "：" : ":"))
            inner += "  "
        }
        if let list = value as? [Any] {
            for (index, item) in list.enumerated() {
                if self.scalar(item, zh: zh) == nil {
                    self.write(item, as: "\(index + 1)", indent: inner, to: &text, zh: zh)
                } else {
                    var item: Any = item
                    if let words = item as? String {
                        item = "• " + words
                    }
                    self.write(item, as: "", indent: inner, to: &text, zh: zh)
                }
            }
        } else if let object = value as? [String: Any] {
            for key in object.keys.sorted(by: { (self.place($0), $0) < (self.place($1), $1) }) {
                self.write(object[key], as: self.label(key, zh: zh), indent: inner, to: &text, zh: zh)
            }
        } else {
            line(named + "\(value)")
        }
    }

    private static let commands: Set<String> = ["command", "cmd", "commandline"]
    /// Shown as code also when they are one line.
    private static let codes: Set<String> = commands.union(["old_string", "new_string", "content", "file_text", "input", "patch", "diff", "code", "script", "chars"])

    /// The fields the common tools have, in the order they are read.
    private static let names: [(key: String, zh: String, en: String)] = [
        ("file_path", "路径", "Path"), ("path", "路径", "Path"), ("targetfile", "路径", "Path"), ("notebook_path", "路径", "Path"), ("paths", "路径", "Paths"),
        ("url", "网址", "Address"), ("query", "搜索", "Query"), ("pattern", "查找", "Pattern"), ("glob", "文件", "Files"), ("symbol", "代码位置", "Symbol"),
        ("workdir", "目录", "Folder"), ("cwd", "目录", "Folder"),
        ("name", "名称", "Name"), ("title", "标题", "Title"), ("summary", "说明", "Summary"), ("description", "说明", "Description"),
        ("justification", "理由", "Reason"), ("reason", "理由", "Reason"), ("sandbox_permissions", "沙箱", "Sandbox"),
        ("action", "操作", "Action"), ("target", "目标", "Target"), ("app", "应用", "App"), ("agent", "Agent", "Agent"), ("subagent_type", "Agent", "Agent"), ("model", "模型", "Model"),
        ("replace_all", "全部替换", "Replace all"), ("timeout", "超时", "Timeout"), ("timeout_ms", "超时（毫秒）", "Timeout (ms)"), ("yield_time_ms", "等待（毫秒）", "Wait (ms)"),
        ("tty", "终端", "Terminal"), ("run_in_background", "后台运行", "In background"), ("background", "后台运行", "In background"),
        ("session_id", "对话", "Session"), ("language", "语言", "Language"), ("limit", "数量上限", "Limit"), ("offset", "起点", "Offset"),
        ("network", "网络", "Network"), ("enabled", "开启", "On"), ("file_system", "文件", "Files"), ("filesystem", "文件", "Files"), ("read", "读取", "Read"), ("write", "写入", "Write"),
        ("command", "命令", "Command"), ("cmd", "命令", "Command"), ("commandline", "命令", "Command"),
        ("old_string", "修改前", "Before"), ("new_string", "修改后", "After"), ("edits", "修改", "Changes"),
        ("content", "内容", "Content"), ("file_text", "内容", "Content"), ("text", "文字", "Text"), ("prompt", "任务", "Task"),
        ("input", "改动", "Changes"), ("patch", "改动", "Changes"), ("diff", "改动", "Changes"), ("code", "代码", "Code"), ("script", "脚本", "Script"), ("chars", "输入", "Input"),
    ]
    private static let places = Dictionary(names.enumerated().map { ($0.element.key, $0.offset) }, uniquingKeysWith: { first, _ in first })

    private static func place(_ key: String) -> Int {
        return self.places[key.lowercased()] ?? self.names.count
    }

    private static func label(_ key: String, zh: Bool) -> String {
        if let place = self.places[key.lowercased()] {
            return zh ? self.names[place].zh : self.names[place].en
        }
        let words = key.replacingOccurrences(of: "_", with: " ")
        return words.prefix(1).uppercased() + words.dropFirst()
    }
}
