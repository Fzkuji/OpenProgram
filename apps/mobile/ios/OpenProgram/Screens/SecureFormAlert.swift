import UIKit

/// The protected form of a page or a command on the computer, as the system's
/// own alert with text fields. The values go to `fill` and are kept nowhere.
@MainActor
enum SecureFormAlert {
    /// `fill` gets the values by field name. `isPlainConnection`: the phone reaches the computer over http.
    /// Warnings come in an alert before the fields: over the keyboard there is no room for both. `warned`: they
    /// were read.
    static func show(_ form: Wire.SecureForm, isPlainConnection: Bool, warned: Bool = false, fill: @escaping ([String: String]) -> Void) {
        let zh = AppLanguage.isChinese
        guard let presenter = Self.topController() else {
            return
        }
        let command = form.target == "command"
        let site = form.site ?? ""
        let title: String
        if command {
            title = zh ? "命令的受保护表单" : "Protected Form for a Command"
        } else {
            title = zh ? "\(site) 的受保护表单" : "Protected Form for \(site)"
        }
        var lines = command ? [form.command ?? "", form.asks ?? ""] : [form.address ?? ""]
        let reason = form.reason.map { zh ? "Agent 给出的原因：\($0)" : "The agent's reason: \($0)" } ?? ""
        let warnings = Self.warnings(of: form, isPlainConnection: isPlainConnection, zh: zh)
        if !warned, !warnings.isEmpty {
            let alert = UIAlertController(title: title, message: Self.text(lines + [reason] + warnings), preferredStyle: .alert)
            alert.addAction(UIAlertAction(title: zh ? "取消" : "Cancel", style: .cancel))
            let next = UIAlertAction(title: zh ? "继续" : "Continue", style: .default) { _ in
                Self.show(form, isPlainConnection: isPlainConnection, warned: true, fill: fill)
            }
            alert.addAction(next)
            alert.preferredAction = next
            presenter.present(alert, animated: true)
            return
        }
        if warnings.isEmpty {
            lines.append(reason)
        }
        lines.append(zh ? "内容只会填入这里，Agent 和本对话都不会得到它，也不会保存。" : "It goes only there. The agent and this conversation do not get it, and it is not saved.")
        let alert = UIAlertController(title: title, message: Self.text(lines), preferredStyle: .alert)
        let fields = form.fields ?? []
        for field in fields {
            alert.addTextField { input in
                input.placeholder = Self.label(of: field, zh: zh)
                input.isSecureTextEntry = field.kind != "text"
                input.autocapitalizationType = .none
                input.autocorrectionType = .no
                input.spellCheckingType = .no
                if field.kind == "pin" {
                    input.keyboardType = .numberPad
                }
                // Offers a code that came in a message, and no password to store: with one field that is not a
                // code, the system takes the form for a sign-in and asks whether to save it.
                input.textContentType = .oneTimeCode
            }
        }
        alert.addAction(UIAlertAction(title: zh ? "取消" : "Cancel", style: .cancel))
        let done = UIAlertAction(title: zh ? "填入" : "Fill In", style: .default) { [weak alert] _ in
            var values: [String: String] = [:]
            for (field, input) in zip(fields, alert?.textFields ?? []) {
                values[field.name ?? ""] = input.text ?? ""
            }
            fill(values)
        }
        alert.addAction(done)
        alert.preferredAction = done
        presenter.present(alert, animated: true)
    }

    /// What the person has to know before they type anything.
    private static func warnings(of form: Wire.SecureForm, isPlainConnection: Bool, zh: Bool) -> [String] {
        var warnings: [String] = []
        if let around = form.embeddedIn {
            warnings.append(zh ? "嵌入在此页面的框架中：\(around)" : "In a frame of: \(around)")
        }
        if form.local == true {
            warnings.append(zh ? "这个页面由电脑上的程序提供，不是网站。你输入的内容会交给该程序，即使它是 Agent 启动的。" : "A program on the computer serves this page, not a website. It gets what you enter, also if the agent started it.")
        }
        if form.insecure == true {
            warnings.append(zh ? "这个页面没有加密（http），同一网络中的其他人可能读到你输入的内容。" : "This page is not encrypted (http). Others on the network can read what you enter.")
        }
        if isPlainConnection {
            warnings.append(zh ? "手机到这台电脑的连接没有加密（http），同一网络中的其他人可能读到你输入的内容。请改为在电脑上填写，或通过“任何地方”连接。" : "The phone's own connection to the computer is not encrypted (http). Others on this network can read what you enter. Fill it in on the computer or connect over Anywhere instead.")
        }
        return warnings
    }

    private static func text(_ lines: [String]) -> String {
        return lines.filter { !$0.isEmpty }.joined(separator: "\n\n")
    }

    private static func label(of field: Wire.SecureFormField, zh: Bool) -> String {
        if let label = field.label, !label.isEmpty {
            return label
        }
        switch field.kind {
        case "pin":
            return "PIN"
        case "code":
            return zh ? "一次性验证码" : "One-Time Code"
        case "text":
            return zh ? "文字" : "Text"
        default:
            return zh ? "密码" : "Password"
        }
    }

    private static func topController() -> UIViewController? {
        let windows = UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }.flatMap { $0.windows }
        var controller = (windows.first(where: { $0.isKeyWindow }) ?? windows.first)?.rootViewController
        while let presented = controller?.presentedViewController {
            controller = presented
        }
        return controller
    }
}
