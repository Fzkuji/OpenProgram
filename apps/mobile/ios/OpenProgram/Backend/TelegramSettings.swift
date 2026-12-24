import Foundation

/// One setting of a computer, as its `get_settings` gives it
/// (`openprogram/state/settings.py`), in the language of the app.
struct ComputerSetting: Equatable {
    enum Kind {
        case toggle
        case choice
        case number
        case text
        case json
        /// Shown only, as whether a provider is configured.
        case status
    }

    struct Choice: Equatable {
        let value: String
        let label: String
    }

    let key: String
    let group: String
    let label: String
    let help: String
    let kind: Kind
    var value: String
    var isOn: Bool
    let choices: [Choice]
    /// Such a one says only whether it has a value.
    let isSecret: Bool
    let waitsForStart: Bool
    let allowsNegative: Bool

    init?(_ item: [String: Any]) {
        guard let key = item["key"] as? String else {
            return nil
        }
        func text(_ name: String) -> String? {
            let chinese = AppLanguage.isChinese ? item[name + "_zh"] as? String : nil
            return [chinese, item[name] as? String].compactMap { $0 }.first(where: { !$0.isEmpty })
        }
        self.key = key
        self.group = text("group") ?? ""
        self.label = text("label") ?? key
        self.help = text("help") ?? ""
        let labels = item["choice_labels"] as? [String: [String: String]] ?? [:]
        self.choices = (item["choices"] as? [String] ?? []).map { value in
            Choice(value: value, label: labels[value]?[AppLanguage.isChinese ? "zh" : "en"] ?? value)
        }
        switch item["widget"] as? String {
        case "toggle":
            self.kind = .toggle
        case "status":
            self.kind = .status
        case "number":
            self.kind = .number
        case "json":
            self.kind = .json
        case "enum":
            self.kind = .choice
        default:
            self.kind = .text
        }
        self.isSecret = item["set"] != nil
        self.isOn = (item["set"] ?? item["value"]) as? Bool ?? false
        self.value = Self.text(item["value"])
        self.waitsForStart = item["apply"] as? String == "next_start"
        self.allowsNegative = (item["minimum"] as? Int).map { $0 < 0 } ?? (item["widget"] as? String != "number")
    }

    private static func text(_ value: Any?) -> String {
        if let value = value as? String {
            return value
        }
        return (value as? NSNumber)?.stringValue ?? ""
    }

    /// The same setting with what the person chose, or with what the
    /// computer says it keeps.
    func with(_ value: Any) -> ComputerSetting {
        var result = self
        result.isOn = value as? Bool ?? !Self.text(value).isEmpty
        if !self.isSecret {
            result.value = Self.text(value)
        }
        return result
    }

    /// What its row shows at the right.
    var shown: String {
        if self.isSecret {
            return self.isOn ? "••••••" : ""
        }
        switch self.kind {
        case .toggle:
            return ""
        case .status:
            return AppLanguage.isChinese ? (self.isOn ? "已配置" : "未配置") : (self.isOn ? "Configured" : "Not configured")
        case .choice:
            return self.choices.first(where: { $0.value == self.value })?.label ?? self.value
        case .number, .text:
            return self.value
        case .json:
            return ["null", "[]", "{}"].contains(self.value) ? "" : "…"
        }
    }

    /// The help, and that a change waits for the computer's next start.
    var explanation: String {
        let start = AppLanguage.isChinese ? "下次启动后生效" : "Takes effect on next start"
        return [self.help, self.waitsForStart ? start : ""].filter { !$0.isEmpty }.joined(separator: "\n")
    }

    /// What the person is asked before a change of where the computer is
    /// reached, which can take it from this phone; nil for other settings.
    func question(_ name: String) -> String? {
        switch self.key {
        case "ui.web_port", "web.host":
            return AppLanguage.isChinese ? "手机通过这个地址连接 \(name)。\(name) 下次启动后，手机可能连不上它，需要重新配对。" : "The phone reaches \(name) at this address. After \(name) starts next, the phone may no longer reach it until it is paired again."
        case "web.anywhere":
            if self.isOn {
                return AppLanguage.isChinese ? "\(name) 下次启动后，不在同一网络时手机将连不上它。" : "After \(name) starts next, the phone no longer reaches it from another network."
            }
            return AppLanguage.isChinese ? "\(name) 下次启动后，会有一个互联网上任何人都能打开的地址。使用它仍需配对。" : "After \(name) starts next, it has an address that anybody on the internet can open. Using it still takes pairing."
        default:
            return nil
        }
    }
}

/// What came of changing a setting.
enum ComputerSettingChange {
    /// With what the computer keeps now, and a note about it.
    case saved(Any, note: String?)
    case refused(String)
    /// The computer went away or said nothing: whether it was saved is not
    /// known.
    case unanswered
}

extension TelegramWorld {
    /// The computer's settings; nil when it does not answer.
    func settings(_ completion: @escaping ([ComputerSetting]?) -> Void) {
        guard !self.isDemo else {
            completion(self.demoSettingsRows().compactMap(ComputerSetting.init))
            return
        }
        self.requestByType(["action": "get_settings"], expecting: "settings") { data in
            completion((data as? [[String: Any]])?.compactMap(ComputerSetting.init))
        }
    }

    func change(_ setting: ComputerSetting, to value: Any, completion: @escaping (ComputerSettingChange) -> Void) {
        guard !self.isDemo else {
            completion(.saved(value, note: nil))
            return
        }
        let isAnswer = { (data: Any) in (data as? [String: Any])?["key"] as? String == setting.key }
        self.requestByType(["action": "set_setting", "key": setting.key, "value": value], expecting: "setting_result", where: isAnswer) { data in
            guard let answer = data as? [String: Any] else {
                completion(.unanswered)
                return
            }
            if let error = answer["error"] {
                completion(.refused(error as? String ?? ""))
                return
            }
            completion(.saved(answer["value"] ?? value, note: answer["note"] as? String))
        }
    }
}
