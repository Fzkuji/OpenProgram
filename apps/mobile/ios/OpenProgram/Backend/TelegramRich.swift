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
    private static var passages: [String: [Api.PageBlock]] = [:]

    /// What is formatted now is as it will be later.
    static var isAvailable: Bool {
        return self.context != nil
    }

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
            OpenProgramHooksSetup.follow(context)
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
    /// line, where CommonMark joins the lines of a paragraph. An address
    /// written out stays a link: no server finds it in the text afterwards.
    private static func read(_ markdown: String, context: AccountContext) -> ChatInputContent? {
        return inputRichTextAttributeFromText(context: context, text: markdown, lineBreaks: .keep).map { chatInputContent(fromInstantPage: $0.instantPage) }
    }

    private static func content(_ markdown: String, context: AccountContext) -> ChatInputContent? {
        return self.read(markdown, context: context).map { pastedMarkdownContentResolvingBlankLines($0, entityExpressibleOptions: []) }
    }

    /// Markdown as the blocks of a rich message, whatever it holds. A reply
    /// that goes on is formatted at each step: the passages before it are kept.
    private static func blocks(_ markdown: String, context: AccountContext) -> [Api.PageBlock] {
        self.lock.lock()
        let held = self.passages[markdown]
        self.lock.unlock()
        if let held {
            return held
        }
        let made = self.made(markdown, context: context)
        self.lock.lock()
        if self.passages.count > 200 {
            self.passages = [:]
        }
        self.passages[markdown] = made
        self.lock.unlock()
        return made
    }

    /// The phone is short of memory: what can be made again goes.
    static func free() {
        self.lock.lock()
        self.passages = [:]
        self.lock.unlock()
    }

    private static func made(_ markdown: String, context: AccountContext) -> [Api.PageBlock] {
        guard let content = self.content(markdown, context: context), let rich: Api.RichMessage = self.parse(serializedRichMessage(instantPage: instantPage(from: content), isPartial: false)), case let .richMessage(data) = rich else {
            return [.pageBlockParagraph(.init(text: .textPlain(.init(text: markdown))))]
        }
        return data.blocks
    }

    private static var isChinese: Bool {
        return AppLanguage.isChinese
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
                    return TelegramToolWords.truncate(clean, limit: 38)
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
                  let dict = TelegramToolWords.inputDict(from: block["input"]) else {
                continue
            }
            if name == "update_focus", let focus = dict["focus"] as? String {
                let line = TelegramToolWords.firstNonEmptyLine(focus)
                if !line.isEmpty {
                    latestFocus = TelegramToolWords.truncate(line, limit: 36)
                }
            } else if name == "update_steps", let steps = dict["steps"] as? [[String: Any]], !steps.isEmpty {
                latestSteps = steps.compactMap { item in
                    guard let title = item["title"] as? String, !title.isEmpty else {
                        return nil
                    }
                    let status = (item["status"] as? String) ?? "pending"
                    return (TelegramToolWords.truncate(title, limit: 32), status)
                }
            }
        }
        return (latestFocus, latestSteps)
    }

    /// The steps of a plan as Telegram's checklist, checked when done.
    private static func checklist(_ steps: [(title: String, status: String)]) -> Api.PageBlock {
        let zh = self.isChinese
        return .pageBlockList(.init(items: steps.map { step in
            let state: String
            switch step.status {
            case "in_progress": state = zh ? " · 进行中" : " · in progress"
            case "failed": state = zh ? " · 失败" : " · failed"
            case "skipped": state = zh ? " · 已跳过" : " · skipped"
            default: state = ""
            }
            return .pageListItemText(.init(flags: 1 << 0 | (step.status == "done" ? 1 << 1 : 0), text: .textPlain(.init(text: step.title + state))))
        }))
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
            return (TelegramToolWords.truncate(line, limit: 34), false)
        }
        if let focus {
            return (TelegramToolWords.truncate(focus, limit: 34), false)
        }
        if !steps.isEmpty {
            let doneCount = steps.filter { $0.status == "done" }.count
            let line = zh ? "已完成 \(doneCount)/\(steps.count) 步" : "Completed \(doneCount)/\(steps.count) \(steps.count == 1 ? "step" : "steps")"
            return (TelegramToolWords.truncate(line, limit: 34), true)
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
            return (TelegramToolWords.truncate(parts.joined(separator: " · "), limit: 34), false)
        }
        if toolCount > 0 {
            let line = zh ? "已执行 \(toolCount) 步" : (toolCount == 1 ? "Completed 1 step" : "Completed \(toolCount) steps")
            return (TelegramToolWords.truncate(line, limit: 34), true)
        }
        if let thinkingSnippet {
            return (TelegramToolWords.truncate(thinkingSnippet, limit: 34), false)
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

    /// Telegram's button under a text in another language: to read it in the
    /// app's, and then the original again. Nil for a thought one can read.
    private static func makeTranslateButton(turn: Int, rowIndex: Int, groupIndex: Int, thought: String, isTranslated: Bool, zh: Bool) -> Api.PageBlock? {
        let title: String
        let language: ThinkingLang
        if isTranslated {
            title = zh ? "显示原文" : "Show Original"
            language = .original
        } else if let other = self.translation(of: thought) {
            title = zh ? "翻译" : "Translate"
            language = other
        } else {
            return nil
        }
        return self.button(title, "opt:\(turn):\(rowIndex):\(groupIndex):\(language.rawValue)")
    }

    private static func makeShowMoreButton(turn: Int, rowIndex: Int, place: Int, part: TelegramToolResult.Part, zh: Bool) -> Api.PageBlock {
        return self.button(zh ? "显示更多" : "Show more", "opr:\(turn):\(rowIndex):\(place):\(part.rawValue)")
    }

    /// Telegram's button as wide as the text, in the style it has by itself.
    private static func button(_ title: String, _ payload: String) -> Api.PageBlock {
        return .pageBlockButtonRow(.init(flags: 0, buttons: [.pageButton(.init(
            flags: 0,
            text: .textPlain(.init(text: title)),
            type: .inlineButtonTypeCallback(.init(flags: 0, data: Buffer(data: Data(payload.utf8)))),
            style: nil
        ))]))
    }

    private static func statusBlock(for group: [[String: Any]], running: Bool, groupIndex: Int = 0, thinkingContext: ThinkingContext? = nil) -> Api.PageBlock? {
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
                    let (kind, _) = TelegramToolWords.classify(name)
                    if let arg = TelegramToolWords.shortArg(for: block) {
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
        let errors: String? = errorCount == 0 ? nil : zh ? "\(errorCount) 步报错" : "\(errorCount) error\(errorCount > 1 ? "s" : "")"

        if running {
            let activeTool = toolBlocks.last(where: { ($0["running"] as? Bool) == true }) ?? toolBlocks.last
            let inProgressStep = latestSteps.first(where: { $0.status == "in_progress" })
            let headline: String
            if let latestFocus {
                headline = latestFocus
            } else if let inProgressStep {
                headline = inProgressStep.title
            } else if let activeTool {
                headline = TelegramToolWords.action(for: activeTool)
            } else if let thinkingSnippet {
                headline = thinkingSnippet
            } else {
                headline = zh ? "思考中…" : "Thinking…"
            }
            var subline: String?
            if !latestSteps.isEmpty {
                let doneCount = latestSteps.filter { $0.status == "done" }.count
                if let inProgressStep, inProgressStep.title != headline {
                    subline = "\(inProgressStep.title) · \(doneCount)/\(latestSteps.count)"
                } else if let activeTool {
                    subline = "\(TelegramToolWords.action(for: activeTool)) · \(doneCount)/\(latestSteps.count)"
                } else {
                    subline = zh ? "进度 \(doneCount)/\(latestSteps.count)" : "Progress \(doneCount)/\(latestSteps.count)"
                }
            } else if latestFocus != nil, let activeTool {
                let action = TelegramToolWords.action(for: activeTool)
                if toolBlocks.count > 1 {
                    subline = zh ? "\(action) · 第 \(toolBlocks.count) 步" : "\(action) · step \(toolBlocks.count)"
                } else {
                    subline = action
                }
            } else if toolBlocks.count > 1 {
                subline = zh ? "第 \(toolBlocks.count) 步" : "Step \(toolBlocks.count)"
            }

            return .pageBlockThinking(.init(text: .textPlain(.init(text: [headline, subline, errors].compactMap { $0 }.joined(separator: " · ")))))
        }

        // Done: one line that unfolds.
        // A call without a result in a reply that does not go on waits for the person.
        let waiting = toolBlocks.last { ($0["running"] as? Bool) == true }.map {
            (text: TelegramToolWords.truncate(TelegramToolWords.action(for: $0), limit: 34) + (zh ? " · 等待中" : " · waiting"), includesStepCount: true)
        }
        let summaryResult = waiting ?? self.completedSummaryLine(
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
            inside.append(self.checklist(latestSteps))
        }
        if !thinkingTexts.isEmpty {
            let display = thinkingContext?.overrides[groupIndex]
            let activeMode = display?.mode ?? .original
            if let ctx = thinkingContext, let button = self.makeTranslateButton(turn: ctx.turn, rowIndex: ctx.rowIndex, groupIndex: groupIndex, thought: thinkingTexts.joined(separator: "\n\n"), isTranslated: activeMode != .original, zh: zh) {
                inside.append(button)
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
        var call: [Api.PageBlock] = []
        func showMore(_ part: TelegramToolResult.Part, of block: [String: Any]) {
            if let ctx = thinkingContext, let place = block["place"] as? Int {
                call.append(self.makeShowMoreButton(turn: ctx.turn, rowIndex: ctx.rowIndex, place: place, part: part, zh: zh))
            }
        }
        func showInput(_ input: String, language: String, of block: [String: Any]) {
            let shown = TelegramToolResult.shown(block, .input)
            call.append(.pageBlockPreformatted(.init(text: .textPlain(.init(text: TelegramToolWords.truncate(input, limit: shown))), language: language)))
            if input.count > shown {
                showMore(.input, of: block)
            }
        }
        for block in toolBlocks {
            call = []
            let failed = (block["is_error"] as? Bool) == true ? (zh ? " · 报错" : " · error") : ""
            let title = TelegramToolWords.action(for: block) + failed

            if let dict = TelegramToolWords.inputDict(from: block["input"]),
               let cmd = (dict["command"] as? String) ?? (dict["CommandLine"] as? String) ?? (dict["cmd"] as? String),
               !cmd.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                showInput(cmd, language: "bash", of: block)
            } else {
                var rawInput = TelegramToolResult.text(of: block["input"]).trimmingCharacters(in: .whitespacesAndNewlines)
                // A model may write each Chinese character as its number.
                if rawInput.contains("\\u"), let dict = TelegramToolWords.inputDict(from: block["input"]) {
                    rawInput = TelegramToolResult.text(of: dict)
                }
                if !rawInput.isEmpty && rawInput != "{}" {
                    showInput(rawInput, language: "json", of: block)
                }
            }

            let result = TelegramToolResult.text(of: block["result"]).trimmingCharacters(in: .whitespacesAndNewlines)
            var rawResult = TelegramToolWords.truncate(result, limit: TelegramToolResult.shown(block))
            // The server sends only the start of an older result in a long turn.
            if TelegramToolResult.isPartial(block), !rawResult.isEmpty, !rawResult.hasSuffix("…") {
                rawResult += "…"
            }
            if !rawResult.isEmpty {
                call.append(.pageBlockPreformatted(.init(text: .textPlain(.init(text: rawResult)), language: "")))
                if TelegramToolResult.isPartial(block) || result.count > TelegramToolResult.shown(block) {
                    showMore(.result, of: block)
                }
            }
            if let context = self.context {
                call += self.conversation(of: block, context: context)
            }
            if call.isEmpty {
                inside.append(.pageBlockParagraph(.init(text: .textPlain(.init(text: title)))))
            } else {
                inside.append(.pageBlockDetails(.init(flags: TelegramToolResult.isOpened(block) ? 1 << 0 : 0, blocks: call, title: .textPlain(.init(text: title)))))
            }
        }

        var toggleTitle = summaryResult.text
        if !inside.isEmpty {
            if toolBlocks.count > 0 && !summaryResult.includesStepCount {
                let countSuffix = zh ? " · \(toolBlocks.count) 步" : (toolBlocks.count == 1 ? " · 1 step" : " · \(toolBlocks.count) steps")
                toggleTitle += countSuffix
            }
        }
        toggleTitle = [toggleTitle, errors].compactMap { $0 }.joined(separator: " · ")
        if !inside.isEmpty {
            let display = thinkingContext?.overrides[groupIndex]
            let activeMode = display?.mode ?? .original
            let keepOpen = (display?.keepExpanded == true) || activeMode != .original || toolBlocks.contains(where: TelegramToolResult.isOpened)
            let detailsFlags: Int32 = keepOpen ? (1 << 0) : 0
            return .pageBlockDetails(.init(flags: detailsFlags, blocks: inside, title: .textPlain(.init(text: toggleTitle))))
        }
        return .pageBlockParagraph(.init(text: .textPlain(.init(text: toggleTitle))))
    }

    /// What the sub-agent of a call was told and what it says, in the order it
    /// came, under the button that opens and closes it. No button: the call began none.
    private static func conversation(of block: [String: Any], context: AccountContext) -> [Api.PageBlock] {
        guard let key = (block["agent"] as? [String: String])?["key"] else {
            return []
        }
        let zh = self.isChinese
        guard let said = block["conversation"] as? [[String: Any]] else {
            return [self.button(zh ? "显示对话" : "Show Conversation", "ops:\(key)")]
        }
        return [self.button(zh ? "隐藏对话" : "Hide Conversation", "ops:\(key)")] + said.flatMap { said -> [Api.PageBlock] in
            if let prompt = said["prompt"] as? String {
                return [.pageBlockBlockquote(.init(flags: 0, text: .textPlain(.init(text: prompt)), caption: .textEmpty))]
            }
            return self.page(said["text"] as? String ?? "", blocks: said["blocks"] as? [[String: Any]] ?? [], running: said["running"] as? Bool == true, context: context)
        }
    }

    /// Why a reply failed: the sentence as it is, and the raw error in a line that unfolds.
    private static func failure(_ block: [String: Any]) -> [Api.PageBlock] {
        func plain(_ text: String) -> Api.RichText {
            return .textPlain(.init(text: text))
        }
        var made: [Api.PageBlock] = [.pageBlockParagraph(.init(text: plain((block["text"] as? String) ?? "")))]
        let detail = TelegramToolWords.truncate((block["detail"] as? String) ?? "", limit: TelegramToolResult.step)
        if !detail.isEmpty {
            made.append(.pageBlockDetails(.init(flags: 0, blocks: [.pageBlockPreformatted(.init(text: plain(detail), language: ""))], title: plain(self.isChinese ? "错误详情" : "Error details"))))
        }
        return made
    }

    /// A reply with its thinking and its tool calls, in the order they came:
    /// what stands together is Telegram's line of thinking while it goes on,
    /// and one line that unfolds once it is done.
    static func format(_ markdown: String, blocks: [[String: Any]], running: Bool = false, thinkingContext: ThinkingContext? = nil) -> Formatted {
        guard blocks.contains(where: { ["thinking", "tool", "failure"].contains(($0["type"] as? String) ?? "") }), let context = self.context else {
            return self.format(markdown)
        }
        let page = self.page(markdown, blocks: blocks, running: running, thinkingContext: thinkingContext, context: context)
        return Formatted(text: "", entities: [], rich: .richMessage(.init(flags: 0, blocks: page, photos: [], documents: [])))
    }

    private static func page(_ markdown: String, blocks: [[String: Any]], running: Bool, thinkingContext: ThinkingContext? = nil, context: AccountContext) -> [Api.PageBlock] {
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
            let isActive = activeAtEnd && pendingHasLastNonText
            if let status = self.statusBlock(for: pendingGroup, running: isActive, groupIndex: groupIndex, thinkingContext: thinkingContext) {
                page.append(status)
            }
            if isActive {
                // The line of thinking does not unfold: the agents at work stand under it.
                for block in pendingGroup where block["agent"] != nil {
                    page.append(.pageBlockDetails(.init(flags: TelegramToolResult.isOpened(block) ? 1 << 0 : 0, blocks: self.conversation(of: block, context: context),
                                                        title: .textPlain(.init(text: TelegramToolWords.action(for: block))))))
                }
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
            case "failure":
                flushGroup()
                hasText = true
                page += self.failure(block)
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
        return page
    }

    static func format(_ markdown: String) -> Formatted {
        guard let context = self.context else {
            return Formatted(text: markdown, entities: [], rich: nil)
        }
        return self.content(markdown, context: context).flatMap { self.format($0) } ?? Formatted(text: markdown, entities: [], rich: nil)
    }

    /// As the composer sends what it holds (`ChatInterfaceState`): a text with
    /// entities when they say it all, a rich message when not. Nil: a plain text.
    private static func format(_ content: ChatInputContent) -> Formatted? {
        guard pastedMarkdownContentIsRicherThanPlain(content) else {
            return nil
        }
        if content.isEntityExpressible() {
            let source = expandedInputStateAttributedString(attributedString(from: content))
            return Formatted(text: source.string, entities: self.entities(generateChatInputTextEntities(source)), rich: nil)
        }
        let rich: Api.RichMessage? = self.parse(serializedRichMessage(instantPage: instantPage(from: content), isPartial: false))
        return rich.map { Formatted(text: "", entities: [], rich: $0) }
    }

    private static func entities(_ entities: [MessageTextEntity]) -> [Api.MessageEntity] {
        return serializedMessageEntities(entities).compactMap { self.parse($0) }
    }

    /// A reply that is being written, with the format its message will have.
    /// `Draft` keeps its finished beginning from one part to the next.
    final class Draft {
        fileprivate var finished = ""
        fileprivate var content = ChatInputContent()

        func format(_ markdown: String) -> Formatted {
            let plain = Formatted(text: markdown, entities: [], rich: nil)
            guard let context = TelegramRich.context else {
                return plain
            }
            let finished = String(decoding: markdown.utf8.prefix(TelegramPassage.finished(markdown)), as: UTF8.self)
            if finished != self.finished {
                // The next passage begins with nothing finished, which reads as nil.
                guard let content = finished.isEmpty ? ChatInputContent() : TelegramRich.read(finished, context: context) else {
                    return plain
                }
                self.finished = finished
                self.content = content
            }
            var content = self.content
            if let rest = TelegramRich.read(String(decoding: markdown.utf8.dropFirst(finished.utf8.count), as: UTF8.self), context: context) {
                if !content.blocks.isEmpty {
                    // The blank line the beginning ended with.
                    content.blocks.append(.paragraph(ChatInputParagraph()))
                }
                content.blocks += rest.blocks
            }
            return TelegramRich.format(pastedMarkdownContentResolvingBlankLines(content, entityExpressibleOptions: [])) ?? plain
        }
    }

    /// The parts of a wait's message as a page, or as text until Telegram's converter can be used.
    static func format(_ parts: [TelegramWaitItem.Content.Part]) -> Formatted {
        guard let context = self.context else {
            return Formatted(text: parts.map(\.words).joined(separator: "\n\n"), entities: [], rich: nil)
        }
        let blocks = parts.flatMap { part -> [Api.PageBlock] in
            let words = Api.RichText.textPlain(.init(text: part.words))
            switch part {
            case .title:
                return [.pageBlockParagraph(.init(text: .textBold(.init(text: words))))]
            case .text:
                return [.pageBlockParagraph(.init(text: words))]
            case let .markdown(markdown):
                return self.blocks(markdown, context: context)
            case .code:
                return [.pageBlockPreformatted(.init(text: words, language: ""))]
            case .hint:
                return [.pageBlockParagraph(.init(text: .textItalic(.init(text: words))))]
            }
        }
        return Formatted(text: "", entities: [], rich: .richMessage(.init(flags: 0, blocks: blocks, photos: [], documents: [])))
    }

    /// What the person wrote, as it is, with its quotes, and the addresses in
    /// it as links. A name like `main.py` is not one.
    static func written(_ markdown: String) -> Formatted {
        let (text, quotes) = TelegramQuotes.read(markdown)
        var entities = quotes.map { MessageTextEntity(range: $0.lowerBound ..< $0.upperBound, type: .BlockQuote(isCollapsed: false)) }
        if text.contains("://") || text.contains("www.") {
            let words = text as NSString
            entities += generateTextEntities(text, enabledTypes: .allUrl).filter { entity in
                let link = words.substring(with: NSRange(entity.range))
                return link.contains("://") || link.hasPrefix("www.")
            }
        }
        return Formatted(text: text, entities: entities.isEmpty ? [] : self.entities(entities), rich: nil)
    }
}
