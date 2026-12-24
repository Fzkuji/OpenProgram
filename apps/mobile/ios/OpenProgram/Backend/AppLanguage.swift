import Foundation

/// The language of the app's own texts: the one Settings > Language is set
/// to, which Telegram's texts are in too. Before Telegram said it for the
/// first time it is the phone's (`TelegramAccountSeed` starts Telegram in the
/// same one).
enum AppLanguage {
    private static let key = "language.v1"
    private static let lock = NSLock()
    private static var chosen = UserDefaults.standard.string(forKey: key)

    private static var code: String? {
        self.lock.lock()
        defer { self.lock.unlock() }
        return self.chosen
    }

    static var isChinese: Bool {
        return self.code.map { $0.hasPrefix("zh") } ?? self.phoneReadsChinese
    }

    /// Names one after another, as the language writes a list.
    static func list(_ names: [String]) -> String {
        return names.joined(separator: self.isChinese ? "、" : ", ")
    }

    /// How dates are written.
    static var locale: Locale {
        let preferred = Locale.preferredLanguages.first ?? "en"
        let isChinese = self.isChinese
        return Locale(identifier: preferred.hasPrefix("zh") == isChinese ? preferred : isChinese ? "zh-Hans" : "en")
    }

    /// The language Telegram's texts are in now. True: it is another one than before.
    static func use(_ code: String) -> Bool {
        self.lock.lock()
        defer { self.lock.unlock() }
        guard code != self.chosen else {
            return false
        }
        self.chosen = code
        UserDefaults.standard.set(code, forKey: self.key)
        return true
    }

    /// Whether the phone itself is read in Simplified Chinese.
    static var phoneReadsChinese: Bool {
        guard let first = Locale.preferredLanguages.first else {
            return false
        }
        let language = Locale(identifier: first).language
        return language.languageCode?.identifier == "zh" && language.script?.identifier != "Hant"
    }
}
