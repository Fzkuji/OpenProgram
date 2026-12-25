import Foundation

/// An open or recently resolved approval or question of the computer: what it
/// asks, what was answered so far, and what its message says (`content`).
/// `TelegramWaits.swift` makes Telegram's message of that.
final class TelegramWaitItem {
    /// One thing the wait asks for: its question, one of several, or a field of a form.
    struct Step {
        /// The type a form's field has at the computer, which refuses any other.
        enum Kind: String {
            case string, integer, number, boolean
        }

        struct Choice {
            let title: String
            var detail = ""
            /// What the answer holds when it is chosen.
            let value: Any
        }

        /// The field's name in a form's answer.
        var field: String?
        let title: String
        var note = ""
        var choices: [Choice] = []
        var multi = false
        /// An answer can be typed.
        var allowCustom = true
        /// Whether it may be left out of a form's answer.
        var optional = false
        var kind = Kind.string
        var minimum: Double?
        var maximum: Double?
    }

    /// The answer to one step; without a value the field is left out.
    struct Given {
        let value: Any?
        let title: String
    }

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
    /// What the tool is given, as the lines its message shows.
    let asked: [TelegramApproval.Field]
    private let approvalTitle: String
    var riskLevel: String?
    var reason: String?
    var writeRoot: String?
    var askedBy: String?
    let steps: [Step]
    /// The page or command that asks for a password, a PIN or a code, and its fields.
    let secureForm: Wire.SecureForm?
    /// The answers given, by step. All of them went out with the last one, whose
    /// question is asked again when the computer does not accept them.
    private(set) var given: [Given] = []
    /// Characters of an approval's arguments its message shows, and how many more each time.
    private(set) var argsShown = 16000
    static let argsStep = 16000
    var requiredCapabilities: [String]
    var targetApp: String?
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
        self.prompt = AppLanguage.read(dict, "prompt") ?? ""
        self.detail = (dict["detail"] as? String) ?? ""
        self.tool = dict["tool"] as? String
        // A computer words an approval in both languages; one up to 1.16.1 gives its cards an English line alone.
        let approval = TelegramApproval(tool: self.tool, args: dict["args"], question: dict["prompt_zh"] is String ? self.prompt : "")
        self.approvalTitle = approval.title
        self.asked = approval.fields
        self.riskLevel = dict["risk_level"] as? String
        self.reason = AppLanguage.read(dict, "reason")
        self.writeRoot = dict["write_root"] as? String
        self.askedBy = dict["asked_by"] as? String
        self.steps = Self.steps(of: dict, kind: (dict["kind"] as? String) ?? "question")
        self.secureForm = (dict["secure_form"] as? [String: Any]).map { Wire.SecureForm(json: $0) }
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

    private static func steps(of dict: [String: Any], kind: String) -> [Step] {
        switch kind {
        case "approval", "system_access", "human_takeover":
            return []
        case "secure_input":
            // What is typed into the chat goes to the agent, so no step of it answers a protected form.
            return []
        case "ask_many":
            return ((dict["questions"] as? [[String: Any]]) ?? []).map { self.step(of: $0) }
        case "form":
            // An object of JSON has no order here: the required fields come first, then by name.
            let schema = (dict["schema"] as? [String: [String: Any]]) ?? [:]
            func isRequired(_ name: String) -> Bool {
                return schema[name]?["required"] as? Bool == true
            }
            return schema.keys.sorted { (isRequired($0) ? 0 : 1, $0) < (isRequired($1) ? 0 : 1, $1) }.map { self.step(field: $0, of: schema[$0]!) }
        default:
            var step = self.step(of: dict)
            if kind == "confirm" {
                // The computer accepts only its own words for yes and no.
                step.allowCustom = false
            }
            return [step]
        }
    }

    private static func step(of question: [String: Any]) -> Step {
        let details = question["option_descriptions"] as? [String: String] ?? [:]
        let choices = ((question["options"] as? [String]) ?? []).map { Step.Choice(title: $0, detail: details[$0] ?? "", value: $0) }
        // The prompt repeats the descriptions of the options after the question, which has a title of its own then.
        let title = (question["question_title"] as? String) ?? (question["prompt"] as? String) ?? ""
        return Step(title: title, choices: choices, multi: (question["multi"] as? Bool) ?? false, allowCustom: (question["allow_custom"] as? Bool) ?? true)
    }

    private static func step(field name: String, of schema: [String: Any]) -> Step {
        let zh = self.isChinese
        let kind = (schema["type"] as? String).flatMap(Step.Kind.init(rawValue:)) ?? .string
        var step = Step(field: name, title: (schema["title"] as? String) ?? name, note: (schema["description"] as? String) ?? "", kind: kind)
        step.optional = schema["required"] as? Bool != true
        step.minimum = (schema["minimum"] as? NSNumber)?.doubleValue
        step.maximum = (schema["maximum"] as? NSNumber)?.doubleValue
        let preset = schema["default"].flatMap { $0 is NSNull ? nil : $0 }
        func isPreset(_ value: Any) -> Bool {
            return (preset as? NSObject).map { $0.isEqual(value) } ?? false
        }
        func choice(_ value: Any, _ title: String) -> Step.Choice {
            return Step.Choice(title: isPreset(value) ? (zh ? "\(title)（默认）" : "\(title) (default)") : title, value: value)
        }
        if let values = schema["enum"] as? [Any] {
            step.choices = values.map { choice($0, "\($0)") }
            step.allowCustom = false
        } else if kind == .boolean {
            step.choices = [choice(true, zh ? "是" : "Yes"), choice(false, zh ? "否" : "No")]
            step.allowCustom = false
        } else if let preset, "\(preset)" != "" {
            step.choices = [choice(preset, "\(preset)")]
        }
        return step
    }

    var isOpen: Bool {
        return self.resolvedSummary == nil && !self.closed
    }

    /// Open, with no answer on its way.
    var acceptsAnswer: Bool {
        return self.isOpen && self.sendingCommand == nil
    }

    /// The place of the step that is asked now.
    var current: Int {
        return min(self.given.count, max(self.steps.count - 1, 0))
    }

    /// The step an answer is for now, while the wait takes one.
    var step: Step? {
        return self.acceptsAnswer && !self.steps.isEmpty ? self.steps[self.current] : nil
    }

    /// Takes what a button says, or its boxes and what was typed: an answer of
    /// several values where the step takes several.
    func give(_ choices: [Step.Choice], typed: String? = nil) -> (answer: Any, summary: String)? {
        guard let step = self.step else {
            return nil
        }
        let values = choices.map(\.value) + (typed.map { [$0] } ?? [])
        let title = (choices.map(\.title) + (typed.map { [$0] } ?? [])).joined(separator: Self.isChinese ? "、" : ", ")
        return self.give(Given(value: step.multi ? values : values.first, title: title))
    }

    /// Takes a typed answer to the step. One it cannot be is refused at once, with why.
    func type(_ text: String) -> (answer: Any, summary: String)? {
        guard let step = self.step, step.allowCustom else {
            return nil
        }
        let zh = Self.isChinese
        switch step.kind {
        case .string, .boolean:
            let picked = step.multi ? self.selectedOptions.sorted().map { step.choices[$0] } : []
            return self.give(picked, typed: text)
        case .integer, .number:
            let whole = Int(text)
            guard let number = whole.map(Double.init) ?? (step.kind == .number ? Double(text) : nil), number.isFinite else {
                self.refusal = step.kind == .integer
                    ? (zh ? "“\(text)”不是整数。" : "“\(text)” is not a whole number.")
                    : (zh ? "“\(text)”不是数字。" : "“\(text)” is not a number.")
                return nil
            }
            if let minimum = step.minimum, number < minimum {
                self.refusal = zh ? "不能小于 \(Self.words(minimum))。" : "It must be at least \(Self.words(minimum))."
                return nil
            }
            if let maximum = step.maximum, number > maximum {
                self.refusal = zh ? "不能大于 \(Self.words(maximum))。" : "It must be at most \(Self.words(maximum))."
                return nil
            }
            return self.give(Given(value: whole.map { $0 as Any } ?? number, title: text))
        }
    }

    private static func words(_ number: Double) -> String {
        return Int(exactly: number).map(String.init) ?? String(number)
    }

    /// Leaves a field out that may be left out.
    func skip() -> (answer: Any, summary: String)? {
        guard self.step?.optional == true else {
            return nil
        }
        return self.give(Given(value: nil, title: Self.isChinese ? "未填写" : "left out"))
    }

    /// Asks the step before again.
    func back() {
        guard self.step != nil, self.current > 0 else {
            return
        }
        self.given = Array(self.given.prefix(self.current - 1))
        self.selectedOptions = []
        self.refusal = nil
    }

    /// Notes the answer to the step; after the last one, gives the answer the computer takes.
    private func give(_ answer: Given) -> (answer: Any, summary: String)? {
        self.given = Array(self.given.prefix(self.current)) + [answer]
        self.selectedOptions = []
        self.refusal = nil
        guard self.given.count == self.steps.count else {
            return nil
        }
        let summary = self.steps.count == 1 ? answer.title : (Self.isChinese ? "\(self.given.count) 项回答" : "\(self.given.count) answers")
        switch self.kind {
        case "ask_many":
            return (self.given.compactMap(\.value), summary)
        case "form":
            var fields: [String: Any] = [:]
            for (step, answer) in zip(self.steps, self.given) {
                if let name = step.field, let value = answer.value {
                    fields[name] = value
                }
            }
            return (fields, summary)
        default:
            return answer.value.map { ($0, summary) }
        }
    }

    /// Shows the next part of an approval's arguments.
    func showMore() {
        self.argsShown += Self.argsStep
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
        case "invalid_wait_answer":
            reason = zh ? "电脑不接受这个答案" : "the computer does not take this answer"
        case "secure_input_incomplete":
            reason = zh ? "请填写每一项" : "every field needs a value"
        case "secure_input_too_long":
            reason = zh ? "有一项超过了允许的长度" : "one entry is longer than its field takes"
        case "secure_input_not_text":
            reason = zh ? "每一项只能是一行文字" : "an entry is one line of text"
        case "secure_input_busy":
            reason = zh ? "Agent 正在操作这个页面，请稍后再试" : "the agent is using this page right now, try again in a moment"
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

    /// Said when a button is pressed whose request or reply the phone does not hold any more.
    static var expired: String {
        return self.isChinese ? "已失效，请重新打开对话。" : "No longer available. Open the chat again."
    }

    static var isChinese: Bool {
        return AppLanguage.isChinese
    }

    static func scopeTitle(_ scope: String, zh: Bool) -> String {
        switch scope {
        case "once":
            return zh ? "允许一次" : "Allow Once"
        case "session":
            return zh ? "允许此对话" : "Allow for Chat"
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

    private static func riskTitle(_ risk: String, zh: Bool) -> String {
        switch risk {
        case "low":
            return zh ? "风险：低" : "Risk: low"
        case "medium":
            return zh ? "风险：中" : "Risk: medium"
        case "high":
            return zh ? "风险：高" : "Risk: high"
        default:
            return zh ? "风险：\(risk)" : "Risk: \(risk)"
        }
    }

    /// What the wait's message says, and the buttons under it.
    struct Content {
        enum Part {
            case title(String)
            /// Shown as it is, whatever it holds.
            case text(String)
            /// The words of an agent, which are Markdown.
            case markdown(String)
            case code(String)
            case hint(String)

            var words: String {
                switch self {
                case let .title(words), let .text(words), let .markdown(words), let .code(words), let .hint(words):
                    return words
                }
            }
        }

        struct Button {
            let title: String
            let payload: String
        }

        var parts: [Part] = []
        var rows: [[Button]] = []

        /// What the message is compared by.
        var digest: String {
            return (self.parts.map(\.words) + self.rows.joined().map { "\u{1}" + $0.title }).joined(separator: "\n")
        }
    }

    var content: Content {
        let zh = Self.isChinese
        var content = Content()
        switch self.kind {
        case "approval":
            self.describeApproval(in: &content, zh: zh)
        case "system_access":
            self.describeSystemAccess(in: &content, zh: zh)
        default:
            self.describeQuestion(in: &content, zh: zh)
        }
        if let summary = self.resolvedSummary {
            content.parts.append(.text("✓ \(summary)"))
            return content
        }
        if let refusal = self.refusal {
            content.parts.append(.text("✗ \(refusal)"))
        }
        guard self.acceptsAnswer else {
            content.parts.append(.hint(self.closed ? (zh ? "此请求已结束。" : "This request has ended.") : (zh ? "正在发送…" : "Sending…")))
            return content
        }
        switch self.kind {
        case "system_access":
            content.parts.append(.hint(zh ? "请在已配对的电脑上打开 OpenProgram 完成授权，授权后会自动继续。" : "Grant this permission in OpenProgram on your computer; the task will resume automatically."))
        case "human_takeover":
            content.parts.append(.hint(zh ? "请在电脑上的 OpenProgram 中操作，完成后在那里交还。" : "Take over in OpenProgram on your computer, and hand back there."))
        case "approval":
            self.offerApproval(in: &content, zh: zh)
        default:
            self.offerAnswers(in: &content, zh: zh)
        }
        return content
    }

    private func describeSystemAccess(in content: inout Content, zh: Bool) {
        let list = self.requiredCapabilities.map { Self.capabilityTitle($0, zh: zh) }.joined(separator: zh ? "、" : ", ")
        content.parts.append(.title(zh ? "需要电脑系统权限" : "Computer System Access Required"))
        if !list.isEmpty {
            if let targetApp = self.targetApp {
                content.parts.append(.text(zh ? "操作 \(targetApp) 需要电脑上的：\(list)" : "Needs \(list) on the execution computer to use \(targetApp)"))
            } else {
                content.parts.append(.text(zh ? "需要电脑上的权限：\(list)" : "Needs \(list) on the execution computer"))
            }
        } else if !self.prompt.isEmpty {
            content.parts.append(.text(self.prompt))
        }
        if !self.detail.isEmpty {
            content.parts.append(.text(self.detail))
        }
    }

    /// What is allowed is shown as it is: read as Markdown, a command could
    /// hide a part of itself.
    private func describeApproval(in content: inout Content, zh: Bool) {
        content.parts.append(.title(self.approvalTitle))
        if let askedBy = self.askedBy, !askedBy.isEmpty {
            content.parts.append(.text(zh ? "来自：\(askedBy)" : "From: \(askedBy)"))
        }
        if let risk = self.riskLevel, !risk.isEmpty {
            content.parts.append(.text(Self.riskTitle(risk, zh: zh)))
        }
        let said = self.approvalWords
        content.parts += said.map { .text($0) }
        if let writeRoot = self.writeRoot, !writeRoot.isEmpty {
            content.parts.append(.text(zh ? "写入目录：\(writeRoot)" : "Write directory: \(writeRoot)"))
        }
        var left = self.argsShown
        for field in self.unsaid {
            guard left > 0 else {
                break
            }
            let value = field.value.count > left ? field.value.prefix(left) + "…" : field.value
            left -= field.value.count
            guard field.isBlock else {
                content.parts.append(.text(field.label + (zh ? "：" : ": ") + value))
                continue
            }
            if !field.label.isEmpty {
                content.parts.append(.text(field.label + (zh ? "：" : ":")))
            }
            content.parts.append(.code(value))
        }
    }

    /// Why it is asked, each once. The computer's detail can hold the reason
    /// again, and ends with the tool and its arguments, which the message
    /// shows in full by themselves.
    private var approvalWords: [String] {
        var lines = self.detail.components(separatedBy: "\n")
        let names = [self.tool, self.tool?.components(separatedBy: ":").first]
        if let start = lines.firstIndex(where: { names.contains($0) }), start + 1 == lines.count || lines[start + 1].hasPrefix("{"), start + 1 == lines.count || !self.asked.isEmpty {
            lines.removeSubrange(start...)
        }
        if let writeRoot = self.writeRoot, !writeRoot.isEmpty {
            lines.removeAll { $0 == "Write access to \(writeRoot)" }
        }
        let detail = lines.joined(separator: "\n").trimmingCharacters(in: .whitespacesAndNewlines)
        let reason = (self.reason ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        return [detail.contains(reason) ? "" : reason, detail].filter { !$0.isEmpty }
    }

    /// The lines of what is asked for, without a reason that is said already.
    private var unsaid: [TelegramApproval.Field] {
        let said = self.approvalWords
        return self.asked.filter { field in
            // The computer's reason can hold that of the call among others.
            let words = field.value.trimmingCharacters(in: .whitespacesAndNewlines)
            return !field.isReason || !said.contains(where: { $0.contains(words) })
        }
    }

    private func offerApproval(in content: inout Content, zh: Bool) {
        let hidden = self.unsaid.reduce(0) { $0 + $1.value.count } - self.argsShown
        if hidden > 0 {
            content.parts.append(.hint(zh ? "还有 \(hidden) 个字符没有显示。" : "\(hidden) more characters are not shown."))
            content.rows.append([Content.Button(title: zh ? "显示更多" : "Show more", payload: "opw:\(self.id):more")])
        }
        for scope in self.allowedScopes.isEmpty ? ["once"] : self.allowedScopes {
            content.rows.append([Content.Button(title: Self.scopeTitle(scope, zh: zh), payload: "opw:\(self.id):approve:\(scope)")])
        }
        content.rows.append([Content.Button(title: zh ? "拒绝" : "Decline", payload: "opw:\(self.id):decline")])
    }

    private func questionTitle(zh: Bool) -> String {
        if self.kind == "human_takeover" {
            return zh ? "需要你接手" : "Your Turn on the Computer"
        }
        guard let form = self.secureForm else {
            return zh ? "Agent 提问" : "Agent Question"
        }
        guard let site = form.site, !site.isEmpty else {
            return zh ? "命令需要受保护的输入" : "A Command Asks for Protected Input"
        }
        return zh ? "\(site) 需要受保护的输入" : "\(site) Asks for Protected Input"
    }

    private func describeQuestion(in content: inout Content, zh: Bool) {
        content.parts.append(.title(self.questionTitle(zh: zh)))
        if let askedBy = self.askedBy, !askedBy.isEmpty {
            content.parts.append(.text(zh ? "来自：\(askedBy)" : "From: \(askedBy)"))
        }
        // One question has its words from the prompt.
        if !self.prompt.isEmpty, self.steps.count != 1 || self.steps[0].title != self.prompt {
            content.parts.append(.markdown(self.prompt))
        }
        if !self.detail.isEmpty {
            content.parts.append(.markdown(self.detail))
        }
        if let place = self.secureForm?.address ?? self.secureForm?.command, !place.isEmpty {
            content.parts.append(.code(place))
        }
        // Several are asked one after another; those before keep their answers in sight.
        if self.steps.count > 1 {
            for (step, answer) in zip(self.steps, self.given.prefix(self.acceptsAnswer ? self.current : self.given.count)) {
                content.parts.append(.text("✓ \(step.title)\(step.title.last?.isPunctuation == true ? "" : ":") \(answer.title)"))
            }
        }
        guard self.steps.count == 1 || self.acceptsAnswer, self.steps.indices.contains(self.current) else {
            return
        }
        let step = self.steps[self.current]
        if self.steps.count > 1 {
            content.parts.append(.hint(zh ? "第 \(self.current + 1) 题，共 \(self.steps.count) 题" : "Question \(self.current + 1) of \(self.steps.count)"))
        }
        content.parts.append(.markdown(step.title))
        if !step.note.isEmpty {
            content.parts.append(.text(step.note))
        }
        for choice in step.choices where !choice.detail.isEmpty {
            content.parts.append(.text("• \(choice.title)\(zh ? "：" : ": ")\(choice.detail)"))
        }
    }

    private func offerAnswers(in content: inout Content, zh: Bool) {
        let name = "opw:\(self.id)"
        let decline = Content.Button(title: zh ? "拒绝回答" : "Decline", payload: "\(name):decline")
        if self.secureForm != nil {
            content.parts.append(.hint(zh ? "请用下面的按钮填写。发到聊天里的文字会交给 Agent。" : "Use the button below. Text sent to the chat goes to the agent."))
            content.rows.append([Content.Button(title: zh ? "填写" : "Fill In", payload: "\(name):form")])
            content.rows.append([decline])
            return
        }
        guard let step = self.step else {
            // Nothing was asked that can be answered here.
            content.parts.append(.hint(zh ? "请在电脑上回答。" : "Answer it on your computer."))
            return
        }
        if step.allowCustom {
            content.parts.append(.hint(step.choices.isEmpty ? (zh ? "发送一条消息作为回答" : "Send a message to answer") : (zh ? "可直接回复自定义内容" : "Send a message to type a custom reply")))
        }
        for (index, choice) in step.choices.enumerated() {
            let isPicked = self.selectedOptions.contains(index)
            content.rows.append([step.multi
                ? Content.Button(title: (isPicked ? "✓ " : "○ ") + choice.title, payload: "\(name):tog:\(index)")
                : Content.Button(title: choice.title, payload: "\(name):opt:\(index)")])
        }
        var last: [Content.Button] = []
        if self.current > 0 {
            last.append(Content.Button(title: zh ? "上一题" : "Back", payload: "\(name):back"))
        }
        if step.optional {
            last.append(Content.Button(title: zh ? "不填" : "Leave Out", payload: "\(name):skip"))
        }
        if step.multi, !step.choices.isEmpty {
            last.append(Content.Button(title: self.current == self.steps.count - 1 ? (zh ? "提交" : "Submit") : (zh ? "下一题" : "Next"), payload: "\(name):submit"))
        }
        if !last.isEmpty {
            content.rows.append(last)
        }
        content.rows.append([decline])
    }
}
