import Foundation

/// The permission modes of a chat, in the order and by the names the Web
/// composer gives them (`use-permission-mode.ts`): what runs the chat decides
/// which there are and what each is called.
enum TelegramPermissionModes {
    struct Mode: Equatable {
        let id: String
        let name: String
    }

    private typealias Names = [(id: String, en: String, zh: String)]

    private static let own: Names = [
        ("bypass", "Bypass permissions", "Bypass permissions"), ("auto", "Auto", "Auto"), ("ask", "Manual", "Manual"), ("plan", "Plan", "Plan"),
        ("acceptEdits", "Accept edits", "Accept edits"),
    ]
    private static let codex: Names = [
        ("bypass", "Full access", "完全访问"), ("auto", "Auto", "自动"), ("acceptEdits", "Ask for approval", "需要审批"), ("ask", "Read only", "只读"),
    ]
    private static let claudeCode: Names = [
        ("bypass", "Bypass permissions", "跳过授权"), ("auto", "Auto", "自动"), ("acceptEdits", "Accept edits", "自动接受编辑"), ("ask", "Ask", "询问"), ("plan", "Plan", "Plan"),
    ]
    private static let antigravity: Names = [
        ("bypass", "As set in Antigravity", "按 Antigravity 的设置"), ("plan", "Plan", "Plan"),
    ]
    private static let cursor: Names = [
        ("bypass", "Full access", "完全访问"), ("ask", "Allowed commands only", "只运行已允许的命令"),
    ]
    private static let askOrRun: Names = [
        ("bypass", "Full access", "完全访问"), ("ask", "Ask", "询问"),
    ]
    private static let askOrRunHarnesses: Set<String> = ["deepseek-harness", "gemini-cli", "hermes", "grok", "opencode", "pi", "goose", "copilot"]

    private static func names(_ harness: String) -> Names {
        switch harness {
        case "", TelegramHarnessOption.none: return self.own
        case "claude-code": return self.claudeCode
        case "antigravity": return self.antigravity
        case "cursor": return self.cursor
        default: return self.askOrRunHarnesses.contains(harness) || harness.hasPrefix("acp-") ? self.askOrRun : self.codex
        }
    }

    /// The mode of the harness that a stored one runs as; empty while none is read.
    static func shown(_ stored: String, harness: String) -> String {
        let mode: String
        switch stored.lowercased() {
        case "": return ""
        case "ask", "default": mode = "ask"
        case "acceptedits", "accept_edits": mode = "acceptEdits"
        case "bypass", "full_access": mode = "bypass"
        default: mode = stored
        }
        let names = self.names(harness)
        if ["ask", "acceptEdits", "plan", "auto", "bypass"].contains(mode), !names.contains(where: { $0.id == mode }) {
            return harness == "antigravity" ? "bypass" : "ask"
        }
        return mode
    }

    /// What can be chosen. OpenProgram's Accept edits is there only while it is current.
    static func offered(current stored: String, harness: String, zh: Bool) -> [Mode] {
        let names = self.names(harness)
        let current = self.shown(stored, harness: harness)
        let isOwn = harness.isEmpty || harness == TelegramHarnessOption.none
        return names.filter { !isOwn || $0.id != "acceptEdits" || current == "acceptEdits" }.map { Mode(id: $0.id, name: zh ? $0.zh : $0.en) }
    }

    /// A mode this app does not know goes by what it is called in the settings.
    static func name(of stored: String, harness: String, zh: Bool) -> String {
        let mode = self.shown(stored, harness: harness)
        return self.names(harness).first(where: { $0.id == mode }).map { zh ? $0.zh : $0.en } ?? mode
    }
}
