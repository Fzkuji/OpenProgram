import AccountContext
import BrowserUI
import Foundation
import TelegramApi
import TelegramCore
import TelegramUI
import TextFormat

/// An agent's reply is Markdown. Telegram's own converter (BrowserUI's
/// `inputRichTextAttributeFromText`, read the way its composer reads a reply
/// pasted from an assistant) makes of it what a datacenter sends: a text with
/// entities when bold, code and links say it all, a `RichMessage` when it has
/// headings, lists, tables or code blocks, and that one with no text beside
/// it, as the composer sends it.
enum TelegramRich {
    struct Formatted {
        let text: String
        let entities: [Api.MessageEntity]
        let rich: Api.RichMessage?
    }

    private static let lock = NSLock()
    private static var held: AccountContext?
    private static var waiting: [() -> Void] = []
    private static var cache: [String: Formatted] = [:]

    private static var context: AccountContext? {
        self.lock.lock()
        defer {
            self.lock.unlock()
        }
        return self.held
    }

    /// Looks for Telegram's context until its screens are made.
    static func start() {
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.05) {
            guard let context = currentAccountContext() else {
                self.start()
                return
            }
            self.lock.lock()
            self.held = context
            let waiting = self.waiting
            self.waiting = []
            self.lock.unlock()
            for block in waiting {
                block()
            }
        }
    }

    /// Runs once the converter can be used; after a few seconds, without it.
    static func whenAvailable(on queue: DispatchQueue, _ block: @escaping () -> Void) {
        self.lock.lock()
        if self.held != nil {
            self.lock.unlock()
            block()
            return
        }
        var ran = false
        let once = {
            queue.async {
                if !ran {
                    ran = true
                    block()
                }
            }
        }
        self.waiting.append(once)
        self.lock.unlock()
        queue.asyncAfter(deadline: .now() + 5.0, execute: once)
    }

    private static func parse<T>(_ data: Data) -> T? {
        let reader = BufferReader(Buffer(data: data))
        guard let id = reader.readInt32() else {
            return nil
        }
        return Api.parse(reader, signature: id) as? T
    }

    /// A reply's Markdown read as Telegram reads a reply pasted into its
    /// composer (BrowserUI's `chatInputContentFromPastedMarkdown`, without
    /// its gate): a line break stays a line break and a blank line a blank
    /// line, where CommonMark joins the lines of a paragraph.
    private static func content(_ markdown: String, context: AccountContext) -> ChatInputContent? {
        guard let attribute = inputRichTextAttributeFromText(context: context, text: markdown, lineBreaks: .keep) else {
            return nil
        }
        let parsed = chatInputContentStrippingSelfReferentialLinks(chatInputContent(fromInstantPage: attribute.instantPage))
        return pastedMarkdownContentResolvingBlankLines(parsed, entityExpressibleOptions: [])
    }

    /// Markdown as the blocks of a rich message, whatever it holds.
    private static func blocks(_ markdown: String, context: AccountContext) -> [Api.PageBlock] {
        guard let content = self.content(markdown, context: context), let rich: Api.RichMessage = self.parse(serializedRichMessage(instantPage: instantPage(from: content), isPartial: false)), case let .richMessage(data) = rich else {
            return [.pageBlockParagraph(.init(text: .textPlain(.init(text: markdown))))]
        }
        return data.blocks
    }

    private static let quietTools: Set<String> = ["update_focus", "update_steps"]

    private static var isChinese: Bool {
        return Locale.preferredLanguages.first?.hasPrefix("zh") == true
    }

    private static func truncate(_ text: String, limit: Int) -> String {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard trimmed.count > limit else {
            return trimmed
        }
        let punctuation = CharacterSet(charactersIn: "….,、:; \t\n\r")
        var prefix = String(trimmed.prefix(max(1, limit - 1)))
        while let last = prefix.unicodeScalars.last, punctuation.contains(last) {
            prefix.removeLast()
        }
        return (prefix.isEmpty ? String(trimmed.prefix(limit)) : prefix) + "…"
    }

    private static func plain(_ value: Any?, limit: Int = 4000) -> String {
        var text = ""
        if let value = value as? String {
            text = value
        } else if let value, !(value is NSNull), let data = try? JSONSerialization.data(withJSONObject: value, options: [.prettyPrinted, .sortedKeys, .fragmentsAllowed]), let string = String(data: data, encoding: .utf8) {
            text = string
        }
        return self.truncate(text, limit: limit)
    }

    private static func inputDict(from value: Any?) -> [String: Any]? {
        if let dict = value as? [String: Any] {
            return dict
        }
        if let raw = value as? String {
            let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
            if trimmed.hasPrefix("{"), let data = trimmed.data(using: .utf8),
               let parsed = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
                return parsed
            }
        }
        return nil
    }

    private static func firstNonEmptyLine(_ text: String) -> String {
        for line in text.components(separatedBy: .newlines) {
            let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty {
                return trimmed
            }
        }
        return ""
    }

    private static func cleanCommandLine(_ command: String) -> String {
        let lines = command
            .components(separatedBy: .newlines)
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty && !$0.hasPrefix("#") }
        for line in lines {
            // Skip simple shell variable assignments like `WT="..."`
            if let eq = line.firstIndex(of: "="), !line[..<eq].contains(" "), !line.contains("&&"), !line.contains(";") {
                continue
            }
            return line
        }
        return lines.first ?? command
    }

    private static func shortArg(for block: [String: Any]) -> String? {
        guard let dict = self.inputDict(from: block["input"]) else {
            return nil
        }
        for key in ["file_path", "path", "Path", "TargetFile"] {
            if let value = dict[key] as? String {
                let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
                if !trimmed.isEmpty {
                    let base = (trimmed as NSString).lastPathComponent
                    if !base.isEmpty {
                        return self.truncate(base, limit: 20)
                    }
                }
            }
        }
        for key in ["command", "CommandLine", "cmd"] {
            if let value = dict[key] as? String {
                let first = self.cleanCommandLine(value)
                if !first.isEmpty {
                    return self.truncate(first, limit: 18)
                }
            }
        }
        for key in ["role", "Role", "description"] {
            if let value = dict[key] as? String {
                let first = self.firstNonEmptyLine(value)
                if !first.isEmpty {
                    return self.truncate(first, limit: 20)
                }
            }
        }
        for key in ["query", "Query", "pattern", "Pattern"] {
            if let value = dict[key] as? String {
                let first = self.firstNonEmptyLine(value)
                if !first.isEmpty {
                    return self.truncate(first, limit: 18)
                }
            }
        }
        for key in ["url", "Url"] {
            if let value = dict[key] as? String {
                let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
                if !trimmed.isEmpty {
                    if let host = URL(string: trimmed)?.host, !host.isEmpty {
                        return self.truncate(host, limit: 20)
                    }
                    return self.truncate(trimmed, limit: 20)
                }
            }
        }
        return nil
    }

    private enum ToolKind {
        case read
        case edit
        case shell
        case search
        case web
        case subagent
        case plan
        case other
    }

    private static func classifyTool(_ name: String) -> (kind: ToolKind, verb: String) {
        let lower = name.lowercased()
        let zh = self.isChinese
        if ["read", "read_file", "view_file", "view_file_outline", "view_code_item", "read_notebook"].contains(lower) {
            return (.read, zh ? "读取" : "Reading")
        }
        if ["edit", "edit_file", "write", "write_file", "replace_file_content", "multi_replace_file_content", "notebookedit"].contains(lower) {
            return (.edit, zh ? "修改" : "Editing")
        }
        if ["bash", "run_command", "shell", "terminal", "command_status"].contains(lower) {
            return (.shell, zh ? "运行" : "Running")
        }
        if ["grep", "grep_search", "find", "find_by_name", "glob", "search", "list_dir"].contains(lower) {
            return (.search, zh ? "检索" : "Searching")
        }
        if ["search_web", "web_search", "read_url_content", "fetch", "webfetch"].contains(lower) {
            return (.web, zh ? "搜索网页" : "Web search")
        }
        if ["invoke_subagent", "subagent", "agent", "task"].contains(lower) {
            return (.subagent, zh ? "委派子任务" : "Subagent")
        }
        if ["exit_plan_mode", "enter_plan_mode"].contains(lower) {
            return (.plan, zh ? "整理方案" : "Planning")
        }
        let cleaned = name.replacingOccurrences(of: "_", with: " ")
        return (.other, cleaned.isEmpty ? "tool" : cleaned)
    }

    private static func actionLine(for block: [String: Any]) -> String {
        let rawName = (block["tool"] as? String).flatMap({ $0.isEmpty ? nil : $0 }) ?? "tool"
        let (_, verb) = self.classifyTool(rawName)
        if let arg = self.shortArg(for: block) {
            return "\(verb) \(arg)"
        }
        return verb
    }

    private static func cleanThinkingSnippet(_ texts: [String]) -> String? {
        for raw in texts.reversed() {
            for line in raw.components(separatedBy: .newlines) {
                var clean = line.trimmingCharacters(in: .whitespacesAndNewlines)
                while clean.hasPrefix("#") || clean.hasPrefix("-") || clean.hasPrefix("*") || clean.hasPrefix(">") {
                    clean.removeFirst()
                    clean = clean.trimmingCharacters(in: .whitespaces)
                }
                clean = clean.replacingOccurrences(of: "**", with: "").replacingOccurrences(of: "`", with: "")
                if !clean.isEmpty {
                    return self.truncate(clean, limit: 38)
                }
            }
        }
        return nil
    }

    private static func quietState(from group: [[String: Any]]) -> (focus: String?, steps: [(title: String, status: String)]) {
        var latestFocus: String?
        var latestSteps: [(title: String, status: String)] = []
        for block in group {
            guard (block["type"] as? String) == "tool",
                  let name = block["tool"] as? String,
                  self.quietTools.contains(name),
                  let dict = self.inputDict(from: block["input"]) else {
                continue
            }
            if name == "update_focus", let focus = dict["focus"] as? String {
                let line = self.firstNonEmptyLine(focus)
                if !line.isEmpty {
                    latestFocus = self.truncate(line, limit: 36)
                }
            } else if name == "update_steps", let steps = dict["steps"] as? [[String: Any]], !steps.isEmpty {
                latestSteps = steps.compactMap { item in
                    guard let title = item["title"] as? String, !title.isEmpty else {
                        return nil
                    }
                    let status = (item["status"] as? String) ?? "pending"
                    return (self.truncate(title, limit: 32), status)
                }
            }
        }
        return (latestFocus, latestSteps)
    }

    private static func stepPrefix(_ status: String) -> String {
        switch status {
        case "done": return "✓ "
        case "in_progress": return "▸ "
        case "failed": return "✗ "
        case "skipped": return "– "
        default: return "○ "
        }
    }

    private static func makeStepParagraph(title: String, status: String) -> Api.PageBlock {
        let prefix = self.stepPrefix(status)
        if status == "in_progress" {
            return .pageBlockParagraph(.init(text: .textBold(.init(text: .textPlain(.init(text: prefix + title))))))
        }
        return .pageBlockParagraph(.init(text: .textPlain(.init(text: prefix + title))))
    }

    private static func appendUnique(_ item: String, to list: inout [String]) {
        if !list.contains(item) {
            list.append(item)
        }
    }

    private static func completedSummaryLine(
        zh: Bool,
        focus: String?,
        steps: [(title: String, status: String)],
        editedFiles: [String],
        readFiles: [String],
        commandCount: Int,
        searchCount: Int,
        toolCount: Int,
        thinkingSnippet: String?
    ) -> (text: String, includesStepCount: Bool) {
        if !editedFiles.isEmpty {
            let line: String
            if editedFiles.count == 1 {
                line = zh ? "修改 \(editedFiles[0])" : "Edited \(editedFiles[0])"
            } else {
                line = zh ? "修改 \(editedFiles[0]) 等 \(editedFiles.count) 个文件" : "Edited \(editedFiles[0]) +\(editedFiles.count - 1)"
            }
            return (self.truncate(line, limit: 34), false)
        }
        if let focus {
            return (self.truncate(focus, limit: 34), false)
        }
        if !steps.isEmpty {
            let doneCount = steps.filter { $0.status == "done" }.count
            let line = zh ? "已完成 \(doneCount)/\(steps.count) 步" : "Completed \(doneCount)/\(steps.count) \(steps.count == 1 ? "step" : "steps")"
            return (self.truncate(line, limit: 34), true)
        }
        var parts: [String] = []
        if !readFiles.isEmpty {
            if readFiles.count == 1 {
                parts.append(zh ? "查阅 \(readFiles[0])" : "Read \(readFiles[0])")
            } else {
                parts.append(zh ? "查阅 \(readFiles.count) 个文件" : "Read \(readFiles.count) files")
            }
        }
        if commandCount > 0 && parts.isEmpty {
            parts.append(zh ? "运行 \(commandCount) 次命令" : "Ran \(commandCount) cmd\(commandCount > 1 ? "s" : "")")
        }
        if searchCount > 0 && parts.isEmpty {
            parts.append(zh ? "检索 \(searchCount) 次" : "\(searchCount) search\(searchCount > 1 ? "es" : "")")
        }
        if !parts.isEmpty {
            return (self.truncate(parts.joined(separator: " · "), limit: 34), false)
        }
        if toolCount > 0 {
            let line = zh ? "已执行 \(toolCount) 步" : (toolCount == 1 ? "Completed 1 step" : "Completed \(toolCount) steps")
            return (self.truncate(line, limit: 34), true)
        }
        if let thinkingSnippet {
            return (self.truncate(thinkingSnippet, limit: 34), false)
        }
        return (zh ? "已完成思考" : "Thought", false)
    }

    static func thinkingSourcesByGroup(in blocks: [[String: Any]]) -> [Int: String] {
        var result: [Int: String] = [:]
        var pendingGroup: [[String: Any]] = []
        var groupIndex = 0

        func flush() {
            guard !pendingGroup.isEmpty else {
                return
            }
            let texts = pendingGroup.compactMap { block -> String? in
                guard (block["type"] as? String) == "thinking",
                      let text = block["text"] as? String,
                      !text.isEmpty else {
                    return nil
                }
                return text
            }
            if !texts.isEmpty {
                result[groupIndex] = texts.joined(separator: "\n\n")
            }
            groupIndex += 1
            pendingGroup.removeAll(keepingCapacity: true)
        }

        for block in blocks {
            switch block["type"] as? String {
            case "text":
                if let text = block["text"] as? String, !text.isEmpty {
                    flush()
                }
            case "thinking", "tool":
                pendingGroup.append(block)
            default:
                break
            }
        }
        flush()
        return result
    }

    static func thinkingSource(in blocks: [[String: Any]], groupIndex: Int) -> String? {
        return self.thinkingSourcesByGroup(in: blocks)[groupIndex]
    }

    private static func makeThinkingTranslateBar(
        turn: Int,
        rowIndex: Int,
        groupIndex: Int,
        active: ThinkingLang,
        zh: Bool
    ) -> Api.PageBlock {
        let options: [(lang: ThinkingLang, label: String)] = [
            (.original, zh ? "原文" : "Original"),
            (.zh, "中文"),
            (.en, "EN"),
        ]
        let buttons: [Api.RichText] = options.map { option in
            let isActive = option.lang == active
            let payload = "opt:\(turn):\(rowIndex):\(groupIndex):\(option.lang.rawValue)"
            let style: Api.RichButtonStyle? = isActive ? .richButtonStyle(.init(flags: 1 << 0)) : nil
            return .textButton(.init(
                flags: isActive ? (1 << 0) : 0,
                text: .textPlain(.init(text: option.label)),
                type: .inlineButtonTypeCallback(.init(flags: 0, data: Buffer(data: Data(payload.utf8)))),
                style: style
            ))
        }
        return .pageBlockParagraph(.init(text: .textConcat(.init(texts: buttons))))
    }

    private static func makeShowMoreButton(turn: Int, rowIndex: Int, place: Int, zh: Bool) -> Api.PageBlock {
        return .pageBlockParagraph(.init(text: .textButton(.init(
            flags: 0,
            text: .textPlain(.init(text: zh ? "显示更多" : "Show more")),
            type: .inlineButtonTypeCallback(.init(flags: 0, data: Buffer(data: Data("opr:\(turn):\(rowIndex):\(place)".utf8)))),
            style: nil
        ))))
    }

    private static func statusCardBlock(for group: [[String: Any]], running: Bool, groupIndex: Int = 0, thinkingContext: ThinkingContext? = nil) -> Api.PageBlock? {
        let zh = self.isChinese
        var thinkingTexts: [String] = []
        var toolBlocks: [[String: Any]] = []
        var editedFiles: [String] = []
        var readFiles: [String] = []
        var commandCount = 0
        var searchCount = 0
        var errorCount = 0

        for block in group {
            switch block["type"] as? String {
            case "thinking":
                if let text = block["text"] as? String, !text.isEmpty {
                    thinkingTexts.append(text)
                }
            case "tool":
                let name = (block["tool"] as? String) ?? ""
                if !self.quietTools.contains(name) {
                    toolBlocks.append(block)
                    let (kind, _) = self.classifyTool(name)
                    if let arg = self.shortArg(for: block) {
                        switch kind {
                        case .edit: self.appendUnique(arg, to: &editedFiles)
                        case .read: self.appendUnique(arg, to: &readFiles)
                        default: break
                        }
                    }
                    switch kind {
                    case .shell: commandCount += 1
                    case .search, .web: searchCount += 1
                    default: break
                    }
                    if (block["is_error"] as? Bool) == true {
                        errorCount += 1
                    }
                }
            default:
                break
            }
        }

        let (latestFocus, latestSteps) = self.quietState(from: group)
        guard !thinkingTexts.isEmpty || !toolBlocks.isEmpty || latestFocus != nil || !latestSteps.isEmpty else {
            return nil
        }

        let thinkingSnippet = self.cleanThinkingSnippet(thinkingTexts)
        var cardBlocks: [Api.PageBlock] = []

        if running {
            let activeTool = toolBlocks.last(where: { ($0["running"] as? Bool) == true }) ?? toolBlocks.last
            let inProgressStep = latestSteps.first(where: { $0.status == "in_progress" })
            let headline: String
            if let latestFocus {
                headline = latestFocus
            } else if let inProgressStep {
                headline = inProgressStep.title
            } else if let activeTool {
                headline = self.actionLine(for: activeTool)
            } else if let thinkingSnippet {
                headline = thinkingSnippet
            } else {
                headline = zh ? "思考中…" : "Thinking…"
            }
            cardBlocks.append(.pageBlockThinking(.init(text: .textBold(.init(text: .textPlain(.init(text: headline)))))))

            var subline: String?
            if !latestSteps.isEmpty {
                let doneCount = latestSteps.filter { $0.status == "done" }.count
                if let inProgressStep, inProgressStep.title != headline {
                    subline = "\(inProgressStep.title) · \(doneCount)/\(latestSteps.count)"
                } else if let activeTool {
                    subline = "\(self.actionLine(for: activeTool)) · \(doneCount)/\(latestSteps.count)"
                } else {
                    subline = zh ? "进度 \(doneCount)/\(latestSteps.count)" : "Progress \(doneCount)/\(latestSteps.count)"
                }
            } else if latestFocus != nil, let activeTool {
                let action = self.actionLine(for: activeTool)
                if toolBlocks.count > 1 {
                    subline = zh ? "\(action) · 第 \(toolBlocks.count) 步" : "\(action) · step \(toolBlocks.count)"
                } else {
                    subline = action
                }
            } else if toolBlocks.count > 1 {
                subline = zh ? "第 \(toolBlocks.count) 步" : "Step \(toolBlocks.count)"
            }

            if let subline {
                cardBlocks.append(.pageBlockParagraph(.init(text: .textPlain(.init(text: subline)))))
            }

            let caption: Api.RichText = errorCount > 0
                ? .textPlain(.init(text: zh ? "\(errorCount) 步报错" : "\(errorCount) error\(errorCount > 1 ? "s" : "")"))
                : .textEmpty
            return .pageBlockBlockquoteBlocks(.init(flags: 0, blocks: cardBlocks, caption: caption))
        }

        // Completed card: single compact expandable row (no duplicate headline or blank gap)
        let summaryResult = self.completedSummaryLine(
            zh: zh,
            focus: latestFocus,
            steps: latestSteps,
            editedFiles: editedFiles,
            readFiles: readFiles,
            commandCount: commandCount,
            searchCount: searchCount,
            toolCount: toolBlocks.count,
            thinkingSnippet: thinkingSnippet
        )

        var inside: [Api.PageBlock] = []
        if !latestSteps.isEmpty {
            for step in latestSteps {
                inside.append(self.makeStepParagraph(title: step.title, status: step.status))
            }
        }
        if !thinkingTexts.isEmpty {
            let display = thinkingContext?.overrides[groupIndex]
            let activeMode = display?.mode ?? .original
            if let ctx = thinkingContext {
                inside.append(self.makeThinkingTranslateBar(
                    turn: ctx.turn,
                    rowIndex: ctx.rowIndex,
                    groupIndex: groupIndex,
                    active: activeMode,
                    zh: zh
                ))
            }
            if activeMode != .original, let translated = display?.translatedText, !translated.isEmpty {
                let rawParagraphs = translated
                    .components(separatedBy: "\n\n")
                    .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
                    .filter { !$0.isEmpty }
                let paragraphs = rawParagraphs.isEmpty ? [translated] : rawParagraphs
                for text in paragraphs {
                    inside.append(.pageBlockParagraph(.init(text: .textItalic(.init(text: .textPlain(.init(text: text)))))))
                }
            } else {
                for text in thinkingTexts {
                    inside.append(.pageBlockParagraph(.init(text: .textItalic(.init(text: .textPlain(.init(text: text)))))))
                }
            }
        }
        for block in toolBlocks {
            let line = self.actionLine(for: block)
            let isErr = (block["is_error"] as? Bool) == true
            let header = (isErr ? "✗ " : "• ") + line
            inside.append(.pageBlockParagraph(.init(text: .textBold(.init(text: .textPlain(.init(text: header)))))))

            if let dict = self.inputDict(from: block["input"]),
               let cmd = (dict["command"] as? String) ?? (dict["CommandLine"] as? String) ?? (dict["cmd"] as? String),
               !cmd.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                inside.append(.pageBlockPreformatted(.init(text: .textPlain(.init(text: self.truncate(cmd, limit: 1200))), language: "bash")))
            } else {
                let rawInput = self.plain(block["input"], limit: 1200).trimmingCharacters(in: .whitespacesAndNewlines)
                if !rawInput.isEmpty && rawInput != "{}" {
                    inside.append(.pageBlockPreformatted(.init(text: .textPlain(.init(text: rawInput)), language: "json")))
                }
            }

            let result = TelegramToolResult.text(of: block["result"]).trimmingCharacters(in: .whitespacesAndNewlines)
            var rawResult = self.truncate(result, limit: TelegramToolResult.shown(block))
            // The server sends only the start of an older result in a long turn.
            if TelegramToolResult.isPartial(block), !rawResult.isEmpty, !rawResult.hasSuffix("…") {
                rawResult += "…"
            }
            if !rawResult.isEmpty {
                inside.append(.pageBlockPreformatted(.init(text: .textPlain(.init(text: rawResult)), language: "")))
                let more = TelegramToolResult.isPartial(block) || result.count > TelegramToolResult.shown(block)
                if more, let ctx = thinkingContext, let place = block["place"] as? Int {
                    inside.append(self.makeShowMoreButton(turn: ctx.turn, rowIndex: ctx.rowIndex, place: place, zh: zh))
                }
            }
        }

        if !inside.isEmpty {
            var toggleTitle = summaryResult.text
            if toolBlocks.count > 0 && !summaryResult.includesStepCount {
                let countSuffix = zh ? " · \(toolBlocks.count) 步" : (toolBlocks.count == 1 ? " · 1 step" : " · \(toolBlocks.count) steps")
                toggleTitle += countSuffix
            }
            let display = thinkingContext?.overrides[groupIndex]
            let activeMode = display?.mode ?? .original
            let keepOpen = (display?.keepExpanded == true) || activeMode != .original || toolBlocks.contains { $0["shown"] != nil }
            let detailsFlags: Int32 = keepOpen ? (1 << 0) : 0
            cardBlocks.append(.pageBlockDetails(.init(flags: detailsFlags, blocks: inside, title: .textPlain(.init(text: toggleTitle)))))
        } else {
            cardBlocks.append(.pageBlockParagraph(.init(text: .textPlain(.init(text: summaryResult.text)))))
        }

        let caption: Api.RichText = errorCount > 0
            ? .textPlain(.init(text: zh ? "\(errorCount) 步报错" : "\(errorCount) error\(errorCount > 1 ? "s" : "")"))
            : .textEmpty
        return .pageBlockBlockquoteBlocks(.init(flags: 0, blocks: cardBlocks, caption: caption))
    }

    /// What marks a reply's thinking and tool calls in the text Telegram is
    /// compared by, so a change of theirs is a change of the message.
    static func digest(_ blocks: [[String: Any]], running: Bool = false, thinkingOverrides: [Int: ThinkingDisplay] = [:]) -> String {
        var result = running ? "\u{1}r1" : "\u{1}r0"
        var hasContent = false
        for block in blocks {
            switch block["type"] as? String {
            case "thinking":
                let count = (block["text"] as? String)?.count ?? 0
                if count > 0 {
                    hasContent = true
                    result += "\u{1}t\(count)"
                }
            case "tool":
                let name = (block["tool"] as? String) ?? ""
                let inputCount = self.plain(block["input"]).count
                let resultCount = self.plain(block["result"]).count
                let isRun = (block["running"] as? Bool) == true ? 1 : 0
                let isErr = (block["is_error"] as? Bool) == true ? 1 : 0
                hasContent = true
                if self.quietTools.contains(name) {
                    result += "\u{1}q\(name)\(inputCount)"
                } else {
                    result += "\u{1}f\(name)\(inputCount):\(resultCount):\(isRun):\(isErr)"
                    if let shown = block["shown"] as? Int {
                        result += ":\(shown)"
                    }
                }
            default:
                break
            }
        }
        if !thinkingOverrides.isEmpty {
            for idx in thinkingOverrides.keys.sorted() {
                if let d = thinkingOverrides[idx] {
                    hasContent = true
                    result += "\u{1}tr\(idx):\(d.mode.rawValue):\(d.translatedText?.count ?? 0):\(d.keepExpanded ? 1 : 0)"
                }
            }
        }
        return hasContent ? result : ""
    }

    /// A reply with its thinking and its tool calls, in the order they came:
    /// consecutive thinking and tool blocks render in a compact status card
    /// showing what is happening right now and a clean summary once finished.
    static func format(_ markdown: String, blocks: [[String: Any]], running: Bool = false, thinkingContext: ThinkingContext? = nil) -> Formatted {
        guard blocks.contains(where: { ["thinking", "tool"].contains(($0["type"] as? String) ?? "") }), let context = self.context else {
            return self.format(markdown)
        }
        var page: [Api.PageBlock] = []
        var hasText = false
        let lastNonTextIndex = blocks.lastIndex(where: {
            let t = ($0["type"] as? String) ?? ""
            return t == "thinking" || t == "tool"
        })
        let lastTextIndex = blocks.lastIndex(where: {
            ($0["type"] as? String) == "text" && !(($0["text"] as? String) ?? "").isEmpty
        })
        let activeAtEnd = running && (lastNonTextIndex ?? -1) > (lastTextIndex ?? -1)

        var pendingGroup: [[String: Any]] = []
        var pendingHasLastNonText = false
        var groupIndex = 0

        func flushGroup() {
            guard !pendingGroup.isEmpty else {
                return
            }
            if let card = self.statusCardBlock(for: pendingGroup, running: activeAtEnd && pendingHasLastNonText, groupIndex: groupIndex, thinkingContext: thinkingContext) {
                page.append(card)
            }
            groupIndex += 1
            pendingGroup.removeAll(keepingCapacity: true)
            pendingHasLastNonText = false
        }

        for (index, block) in blocks.enumerated() {
            switch block["type"] as? String {
            case "text":
                if let text = block["text"] as? String, !text.isEmpty {
                    flushGroup()
                    hasText = true
                    page += self.blocks(text, context: context)
                }
            case "thinking", "tool":
                pendingGroup.append(block.merging(["place": index]) { $1 })
                if index == lastNonTextIndex {
                    pendingHasLastNonText = true
                }
            default:
                break
            }
        }
        flushGroup()

        if !hasText && !markdown.isEmpty {
            page += self.blocks(markdown, context: context)
        } else if page.isEmpty {
            let label = self.isChinese ? (running ? "思考中…" : "✓ 已完成") : (running ? "Working…" : "✓ Completed")
            if running {
                page.append(.pageBlockThinking(.init(text: .textPlain(.init(text: label)))))
            } else {
                page.append(.pageBlockParagraph(.init(text: .textItalic(.init(text: .textPlain(.init(text: label)))))))
            }
        }
        return Formatted(text: "", entities: [], rich: .richMessage(.init(flags: 0, blocks: page, photos: [], documents: [])))
    }

    static func format(_ markdown: String) -> Formatted {
        guard let context = self.context else {
            return Formatted(text: markdown, entities: [], rich: nil)
        }
        self.lock.lock()
        let cached = self.cache[markdown]
        self.lock.unlock()
        if let cached {
            return cached
        }
        // As the composer sends what it holds (`ChatInterfaceState`): a text
        // with entities when they say it all, a rich message when not.
        var result: Formatted?
        if let content = self.content(markdown, context: context), pastedMarkdownContentIsRicherThanPlain(content) {
            if content.isEntityExpressible() {
                let source = expandedInputStateAttributedString(attributedString(from: content))
                let entities: [Api.MessageEntity] = serializedMessageEntities(generateChatInputTextEntities(source)).compactMap { self.parse($0) }
                result = Formatted(text: source.string, entities: entities, rich: nil)
            } else if let rich: Api.RichMessage = self.parse(serializedRichMessage(instantPage: instantPage(from: content), isPartial: false)) {
                result = Formatted(text: "", entities: [], rich: rich)
            }
        }
        if result == nil {
            result = Formatted(text: markdown, entities: [], rich: nil)
        }
        self.lock.lock()
        if self.cache.count > 4000 {
            self.cache = [:]
        }
        self.cache[markdown] = result
        self.lock.unlock()
        return result!
    }
}
