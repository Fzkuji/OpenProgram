import UIKit

/// The protected form of a page or a command on the computer, as the system's
/// own alert with text fields. The values go to `fill` and are kept nowhere.
@MainActor
enum SecureFormAlert {
    /// `fill` gets the values by field name.
    static func show(_ form: Wire.SecureForm, fill: @escaping ([String: String]) -> Void) {
        let zh = Locale.preferredLanguages.first?.hasPrefix("zh") == true
        guard let presenter = Self.topController() else {
            return
        }
        let command = form.target == "command"
        var lines: [String] = []
        if command {
            lines.append(form.command ?? "")
            lines.append(form.asks ?? "")
        } else {
            lines.append(form.address ?? "")
            if let around = form.embeddedIn {
                lines.append(zh ? "嵌入在此页面的框架中：\(around)" : "In a frame of: \(around)")
            }
        }
        if let reason = form.reason {
            lines.append(zh ? "agent 给出的原因：\(reason)" : "The agent's reason: \(reason)")
        }
        if form.local == true {
            lines.append(zh ? "这个页面由电脑上的程序提供，不是网站。你输入的内容会交给该程序，即使它是 agent 启动的。" : "A program on the computer serves this page, not a website. It gets what you enter, also if the agent started it.")
        }
        if form.insecure == true {
            lines.append(zh ? "这个页面没有加密（http），同一网络中的其他人可能读到你输入的内容。" : "This page is not encrypted (http). Others on the network can read what you enter.")
        }
        lines.append(zh ? "内容只会填入这里，agent 和本对话都不会得到它，也不会保存。" : "It goes only there. The agent and this conversation do not get it, and it is not saved.")
        let site = form.site ?? ""
        let title: String
        if command {
            title = zh ? "命令的受保护表单" : "Protected Form for a Command"
        } else {
            title = zh ? "\(site) 的受保护表单" : "Protected Form for \(site)"
        }
        let alert = UIAlertController(title: title, message: lines.filter { !$0.isEmpty }.joined(separator: "\n\n"), preferredStyle: .alert)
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
                if field.kind != "text" {
                    // Offers a code that came in a message, and no password to store.
                    input.textContentType = .oneTimeCode
                }
            }
        }
        alert.addAction(UIAlertAction(title: zh ? "取消" : "Cancel", style: .cancel))
        alert.addAction(UIAlertAction(title: zh ? "填入" : "Fill In", style: .default) { [weak alert] _ in
            var values: [String: String] = [:]
            for (field, input) in zip(fields, alert?.textFields ?? []) {
                values[field.name ?? ""] = input.text ?? ""
            }
            fill(values)
        })
        presenter.present(alert, animated: true)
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
