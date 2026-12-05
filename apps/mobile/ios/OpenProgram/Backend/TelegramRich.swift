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
        return String(trimmed.prefix(limit)) + "…"
    }

    private static func plain(_ value: Any?, limit: Int = 4000) -> String {
        var text = ""
        if let value = value as? String {
            text = value
        } else if let value, !(value is NSNull), let data = try? JSONSerialization.data(withJSONObject: value, options: [.prettyPrinted, .sortedKeys, .fragmentsAllowed]), let string = String(data: data, encoding: .utf8) {
            text = string
        }
        return text.count > limit ? String(text.prefix(limit)) + "…" : text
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

    private static func shortArg(for block: [String: Any]) -> String? {
        guard let dict = self.inputDict(from: block["input"]) else {
            return nil
        }
        for key in ["command", "CommandLine", "cmd"] {
            if let value = dict[key] as? String {
                let first = self.firstNonEmptyLine(value)
                if !first.isEmpty {
                    return self.truncate(first, limit: 28)
                }
            }
        }
        for key in ["file_path", "path", "Path", "TargetFile"] {
            if let value = dict[key] as? String {
                let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
                if !trimmed.isEmpty {
                    let base = (trimmed as NSString).lastPathComponent
                    if !base.isEmpty {
                        return self.truncate(base, limit: 28)
                    }
                }
            }
        }
        for key in ["query", "Query", "pattern", "Pattern"] {
            if let value = dict[key] as? String {
                let first = self.firstNonEmptyLine(value)
                if !first.isEmpty {
                    return self.truncate(first, limit: 24)
                }
            }
        }
        for key in ["url", "Url"] {
            if let value = dict[key] as? String {
                let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
                if !trimmed.isEmpty {
                    if let host = URL(string: trimmed)?.host, !host.isEmpty {
                        return self.truncate(host, limit: 28)
                    }
                    return self.truncate(trimmed, limit: 28)
                }
            }
        }
        return nil
    }

    private static func quietStatusText(from quietBlocks: [[String: Any]]) -> String? {
        for block in quietBlocks.reversed() {
            let name = (block["tool"] as? String) ?? ""
            guard let dict = self.inputDict(from: block["input"]) else {
                continue
            }
            if name == "update_focus", let focus = dict["focus"] as? String {
                let line = self.firstNonEmptyLine(focus)
                if !line.isEmpty {
                    return self.truncate(line, limit: 48)
                }
            }
            if name == "update_steps", let steps = dict["steps"] as? [[String: Any]], !steps.isEmpty {
                if let active = steps.first(where: { ($0["status"] as? String) == "in_progress" }),
                   let title = active["title"] as? String, !title.isEmpty {
                    return self.truncate(title, limit: 48)
                }
                let doneCount = steps.filter { ($0["status"] as? String) == "done" }.count
                return self.isChinese ? "步骤进度：\(doneCount)/\(steps.count)" : "Steps: \(doneCount)/\(steps.count)"
            }
        }
        return nil
    }

    private static func groupTitle(thinkingCount: Int, tools: [[String: Any]]) -> String {
        let zh = self.isChinese
        let title: String
        if tools.isEmpty {
            title = zh ? "已思考" : "Thought"
        } else if tools.count == 1 {
            let tool = tools[0]
            let name = (tool["tool"] as? String).flatMap({ $0.isEmpty ? nil : $0 }) ?? "tool"
            let arg = self.shortArg(for: tool)
            if thinkingCount > 0 {
                let prefix = zh ? "思考" : "Thought"
                if let arg {
                    title = "\(prefix) · \(name) · \(arg)"
                } else {
                    title = "\(prefix) · \(name)"
                }
            } else {
                if let arg {
                    title = "\(name) · \(arg)"
                } else {
                    title = name
                }
            }
        } else {
            var order: [String] = []
            var counts: [String: Int] = [:]
            for tool in tools {
                let name = (tool["tool"] as? String).flatMap({ $0.isEmpty ? nil : $0 }) ?? "tool"
                if counts[name] == nil {
                    order.append(name)
                }
                counts[name, default: 0] += 1
            }
            let sep = zh ? "、" : ", "
            let shownNames = order.prefix(3).map { name -> String in
                let c = counts[name] ?? 1
                return c > 1 ? "\(name) ×\(c)" : name
            }
            let summaryNames = shownNames.joined(separator: sep) + (order.count > 3 ? (zh ? " 等" : ", …") : "")
            if thinkingCount > 0 {
                title = zh ? "已思考 · \(tools.count) 项操作（\(summaryNames)）" : "Thought · \(tools.count) steps (\(summaryNames))"
            } else {
                title = zh ? "\(tools.count) 项操作（\(summaryNames)）" : "\(tools.count) steps (\(summaryNames))"
            }
        }
        return self.truncate(title, limit: 56)
    }

    private static func detailsBlock(for group: [[String: Any]]) -> Api.PageBlock? {
        var thinkingTexts: [String] = []
        var toolBlocks: [[String: Any]] = []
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
                }
            default:
                break
            }
        }
        guard !thinkingTexts.isEmpty || !toolBlocks.isEmpty else {
            return nil
        }

        var inside: [Api.PageBlock] = []
        for text in thinkingTexts {
            inside.append(.pageBlockParagraph(.init(text: .textItalic(.init(text: .textPlain(.init(text: text)))))))
        }
        for block in toolBlocks {
            let name = (block["tool"] as? String).flatMap({ $0.isEmpty ? nil : $0 }) ?? "tool"
            let header: String
            if let arg = self.shortArg(for: block) {
                header = "\(name) · \(arg)"
            } else {
                header = name
            }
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

            let rawResult = self.plain(block["result"], limit: 1500).trimmingCharacters(in: .whitespacesAndNewlines)
            if !rawResult.isEmpty {
                inside.append(.pageBlockPreformatted(.init(text: .textPlain(.init(text: rawResult)), language: "")))
            }
        }

        let title = self.groupTitle(thinkingCount: thinkingTexts.count, tools: toolBlocks)
        return .pageBlockDetails(.init(flags: 0, blocks: inside, title: .textPlain(.init(text: title))))
    }

    /// What marks a reply's thinking and tool calls in the text Telegram is
    /// compared by, so a change of theirs is a change of the message.
    static func digest(_ blocks: [[String: Any]]) -> String {
        var result = ""
        var hasVisibleNonText = false
        for block in blocks {
            switch block["type"] as? String {
            case "thinking":
                let count = (block["text"] as? String)?.count ?? 0
                if count > 0 {
                    hasVisibleNonText = true
                    result += "\u{1}t\(count)"
                }
            case "tool":
                let name = (block["tool"] as? String) ?? ""
                if !self.quietTools.contains(name) {
                    hasVisibleNonText = true
                    result += "\u{1}f\(name)\(self.plain(block["input"]).count):\(self.plain(block["result"]).count)"
                }
            default:
                break
            }
        }
        if !hasVisibleNonText {
            let quiet = blocks.filter { ($0["type"] as? String) == "tool" && self.quietTools.contains(($0["tool"] as? String) ?? "") }
            if let status = self.quietStatusText(from: quiet) {
                result += "\u{1}q\(status)"
            }
        }
        return result
    }

    /// A reply with its thinking and its tool calls, in the order they came:
    /// consecutive thinking and tool blocks are collapsed into a single details
    /// row with a concise summary instead of one line per command.
    static func format(_ markdown: String, blocks: [[String: Any]], running: Bool = false) -> Formatted {
        guard blocks.contains(where: { ["thinking", "tool"].contains(($0["type"] as? String) ?? "") }), let context = self.context else {
            return self.format(markdown)
        }
        var page: [Api.PageBlock] = []
        var hasText = false
        var pendingGroup: [[String: Any]] = []
        var quietOnly: [[String: Any]] = []

        func flushGroup() {
            guard !pendingGroup.isEmpty else {
                return
            }
            if let details = self.detailsBlock(for: pendingGroup) {
                page.append(details)
            } else {
                quietOnly.append(contentsOf: pendingGroup)
            }
            pendingGroup.removeAll(keepingCapacity: true)
        }

        for block in blocks {
            switch block["type"] as? String {
            case "text":
                if let text = block["text"] as? String, !text.isEmpty {
                    flushGroup()
                    hasText = true
                    page += self.blocks(text, context: context)
                }
            case "thinking", "tool":
                pendingGroup.append(block)
            default:
                break
            }
        }
        flushGroup()

        if !hasText && !markdown.isEmpty {
            page += self.blocks(markdown, context: context)
        } else if page.isEmpty, !quietOnly.isEmpty, let status = self.quietStatusText(from: quietOnly) {
            if running {
                page.append(.pageBlockThinking(.init(text: .textPlain(.init(text: status)))))
            } else {
                page.append(.pageBlockParagraph(.init(text: .textItalic(.init(text: .textPlain(.init(text: status)))))))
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
