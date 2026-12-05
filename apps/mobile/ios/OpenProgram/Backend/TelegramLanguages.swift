import Foundation
import TelegramApi

/// The languages the app is read in. Telegram ships English in its bundle and
/// downloads any other from its servers as a language pack. This app carries
/// Telegram's Simplified Chinese beside the English
/// (scripts/vendor-telegram-resources.sh) and answers that download from it,
/// so Settings > Language lists both and changes between them as Telegram's
/// does. A phone read in Chinese starts in it (`TelegramAccountSeed`).
enum TelegramLanguages {
    /// Telegram's code for its Simplified Chinese.
    static let chinese = "zh-hans-raw"
    static let chineseName = "简体中文"
    /// The language whose plural rules it counts by.
    static let chinesePlurals = "zh"

    /// Telegram's Chinese strings by its keys, a plural's forms under the
    /// suffixes its English file has them under (`_1`, `_any`).
    static let chineseStrings: [String: String] = {
        guard let url = Bundle.main.url(forResource: "Localizable.zh-Hans", withExtension: "strings"), let strings = NSDictionary(contentsOf: url) as? [String: String] else {
            return [:]
        }
        return strings
    }()

    /// The number of this app's Chinese strings as a language pack's
    /// version: the same from launch to launch, another when a string
    /// changes, so an updated app's strings replace the stored ones.
    static let chineseVersion: Int32 = {
        var hash: UInt32 = 2166136261
        for (key, value) in chineseStrings.sorted(by: { $0.key < $1.key }) {
            for byte in (key + "\u{0}" + value + "\u{0}").utf8 {
                hash = (hash ^ UInt32(byte)) &* 16777619
            }
        }
        return Int32(hash & 0x3fffffff) + 1
    }()

    /// Whether the phone itself is read in Simplified Chinese.
    static var phoneReadsChinese: Bool {
        guard let first = Locale.preferredLanguages.first else {
            return false
        }
        let language = Locale(identifier: first).language
        return language.languageCode?.identifier == "zh" && language.script?.identifier != "Hant"
    }
}

extension TelegramServer {
    func registerLanguages() {
        func language(_ code: String) -> Api.LangPackLanguage? {
            switch code {
            case "en":
                return .langPackLanguage(.init(flags: bits(0), name: "English", nativeName: "English", langCode: "en", baseLangCode: nil, pluralCode: "en", stringsCount: 0, translatedCount: 0, translationsUrl: ""))
            case TelegramLanguages.chinese:
                let count = Int32(TelegramLanguages.chineseStrings.count)
                return .langPackLanguage(.init(flags: bits(0), name: "Chinese (Simplified)", nativeName: TelegramLanguages.chineseName, langCode: TelegramLanguages.chinese, baseLangCode: nil, pluralCode: TelegramLanguages.chinesePlurals, stringsCount: count, translatedCount: count, translationsUrl: ""))
            default:
                return nil
            }
        }
        func version(_ code: String) -> Int32 {
            return code == TelegramLanguages.chinese ? TelegramLanguages.chineseVersion : 1
        }
        func strings(_ code: String, keys: [String]? = nil) -> [Api.LangPackString] {
            guard code == TelegramLanguages.chinese else {
                return []
            }
            let all = TelegramLanguages.chineseStrings
            if let keys {
                return keys.compactMap { key in
                    all[key].map { .langPackString(.init(key: key, value: $0)) }
                }
            }
            return all.map { .langPackString(.init(key: $0.key, value: $0.value)) }
        }

        self.on("langpack.getLanguages") { _ in
            .value(TelegramResponse.data(["en", TelegramLanguages.chinese].compactMap { language($0) as TLObjectBacked? }))
        }
        self.on("langpack.getLanguage") { request in
            guard let found = language(request.string("lang_code")) else {
                return .error(400, "LANG_CODE_NOT_SUPPORTED")
            }
            return .value(TelegramResponse.data(found))
        }
        self.on("langpack.getLangPack") { request in
            let code = request.string("lang_code")
            return .value(TelegramResponse.data(Api.LangPackDifference.langPackDifference(.init(langCode: code, fromVersion: 0, version: version(code), strings: strings(code)))))
        }
        // The strings change with the app, not between its launches: a
        // store written by an earlier build is given this build's.
        self.on("langpack.getDifference") { request in
            let code = request.string("lang_code")
            let from = request.int32("from_version")
            return .value(TelegramResponse.data(Api.LangPackDifference.langPackDifference(.init(langCode: code, fromVersion: from, version: version(code), strings: from == version(code) ? [] : strings(code)))))
        }
        self.on("langpack.getStrings") { request in
            .value(TelegramResponse.data(strings(request.string("lang_code"), keys: (request["keys"] as? [String]) ?? []).map { $0 as TLObjectBacked }))
        }
    }
}
