import Foundation

/// What a tool call is called: the same words on a step of a reply and on the
/// question whether it is allowed.
enum TelegramToolWords {
    static func truncate(_ text: String, limit: Int) -> String {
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

    static func inputDict(from value: Any?) -> [String: Any]? {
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

    static func firstNonEmptyLine(_ text: String) -> String {
        for line in text.components(separatedBy: .newlines) {
            let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty {
                return trimmed
            }
        }
        return ""
    }

    static func cleanCommandLine(_ command: String) -> String {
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

    static func shortArg(for block: [String: Any]) -> String? {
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

    enum Kind {
        case read
        case edit
        case shell
        case search
        case web
        case subagent
        case plan
        case other
    }

    static func classify(_ name: String) -> (kind: Kind, verb: String) {
        let lower = name.lowercased()
        let zh = AppLanguage.isChinese
        if ["read", "read_file", "view_file", "view_file_outline", "view_code_item", "read_notebook"].contains(lower) {
            return (.read, zh ? "读取" : "Reading")
        }
        if ["edit", "edit_file", "write", "write_file", "replace_file_content", "multi_replace_file_content", "notebookedit", "notebook_edit", "apply_patch", "multiedit"].contains(lower) {
            return (.edit, zh ? "修改" : "Editing")
        }
        if ["bash", "run_command", "shell", "terminal", "command_status", "exec_command", "powershell"].contains(lower) {
            return (.shell, zh ? "运行" : "Running")
        }
        if ["grep", "grep_search", "find", "find_by_name", "glob", "search", "list_dir", "list"].contains(lower) {
            return (.search, zh ? "检索" : "Searching")
        }
        if ["search_web", "web_search", "read_url_content", "fetch", "webfetch", "web_fetch"].contains(lower) {
            return (.web, zh ? "搜索网页" : "Web search")
        }
        if ["invoke_subagent", "subagent", "agent", "task"].contains(lower) {
            return (.subagent, zh ? "委派子任务" : "Subagent")
        }
        if ["exit_plan_mode", "enter_plan_mode"].contains(lower) {
            return (.plan, zh ? "整理方案" : "Planning")
        }
        if ["ask_user_question", "askuserquestion"].contains(lower) {
            return (.other, zh ? "提问" : "Question")
        }
        let cleaned = name.replacingOccurrences(of: "_", with: " ")
        return (.other, cleaned.isEmpty ? "tool" : cleaned)
    }

    static func action(for block: [String: Any]) -> String {
        let rawName = (block["tool"] as? String).flatMap({ $0.isEmpty ? nil : $0 }) ?? "tool"
        let (_, verb) = self.classify(rawName)
        if let arg = self.shortArg(for: block) {
            return "\(verb) \(arg)"
        }
        return verb
    }
}
