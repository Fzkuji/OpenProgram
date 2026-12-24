import CryptoKit
import Foundation
import NaturalLanguage
import TelegramApi

extension TelegramRich {
    enum ThinkingLang: String {
        case original = "orig"
        case zh = "zh"
        case en = "en"
    }

    /// The app's language, for a thought that is written in another one.
    static func translation(of thought: String) -> ThinkingLang? {
        var han = 0
        var latin = 0
        for scalar in thought.unicodeScalars.prefix(4000) {
            switch scalar.value {
            case 0x4e00 ... 0x9fff: han += 1
            case 0x41 ... 0x5a, 0x61 ... 0x7a: latin += 1
            default: break
            }
        }
        // A character says about as much as a few letters, and Chinese about
        // a program has names of files and commands in it.
        let isChinese = han * 4 > latin
        if AppLanguage.isChinese {
            return isChinese || han + latin == 0 ? nil : .zh
        }
        if han > 0, isChinese {
            return .en
        }
        let recognizer = NLLanguageRecognizer()
        recognizer.processString(String(thought.prefix(1000)))
        guard let (language, share) = recognizer.languageHypotheses(withMaximum: 1).first else {
            return nil
        }
        return language != .english && language != .undetermined && share > 0.8 ? .en : nil
    }

    struct ThinkingDisplay: Hashable {
        let mode: ThinkingLang
        let translatedText: String?
        let keepExpanded: Bool
    }

    struct ThinkingContext: Equatable {
        let turn: Int
        let rowIndex: Int
        let overrides: [Int: ThinkingDisplay]
    }
}

/// Which thoughts are read translated, and a bounded cache of their translations.
final class TelegramThinkingTranslationStore {
    private static let maxCacheEntries = 128

    private var states: [String: (mode: TelegramRich.ThinkingLang, keepExpanded: Bool)] = [:]
    /// The replies the person chose a language in.
    private var rows: Set<String> = []
    private var cache: [String: String] = [:]
    private var cacheOrder: [String] = []

    func cachedTranslation(for source: String, lang: TelegramRich.ThinkingLang) -> String? {
        guard lang == .zh || lang == .en else {
            return nil
        }
        return self.cache[Self.cacheKey(source: source, lang: lang)]
    }

    func storeTranslation(_ translated: String, for source: String, lang: TelegramRich.ThinkingLang) {
        guard lang == .zh || lang == .en else {
            return
        }
        let key = Self.cacheKey(source: source, lang: lang)
        if self.cache[key] == nil {
            self.cacheOrder.append(key)
        }
        self.cache[key] = translated
        while self.cacheOrder.count > Self.maxCacheEntries {
            let evicted = self.cacheOrder.removeFirst()
            self.cache.removeValue(forKey: evicted)
        }
    }

    func state(chatId: String, turn: Int, rowIndex: Int, groupIndex: Int) -> (mode: TelegramRich.ThinkingLang, keepExpanded: Bool)? {
        return self.states[Self.stateKey(chatId: chatId, turn: turn, rowIndex: rowIndex, groupIndex: groupIndex)]
    }

    func hasState(chatId: String, turn: Int, rowIndex: Int) -> Bool {
        return !self.rows.isEmpty && self.rows.contains("\(chatId)|\(turn)|\(rowIndex)")
    }

    func setState(chatId: String, turn: Int, rowIndex: Int, groupIndex: Int, mode: TelegramRich.ThinkingLang, keepExpanded: Bool) {
        self.rows.insert("\(chatId)|\(turn)|\(rowIndex)")
        let key = Self.stateKey(chatId: chatId, turn: turn, rowIndex: rowIndex, groupIndex: groupIndex)
        self.states[key] = (mode: mode, keepExpanded: keepExpanded)
    }

    private static func stateKey(chatId: String, turn: Int, rowIndex: Int, groupIndex: Int) -> String {
        return "\(chatId)|\(turn)|\(rowIndex)|\(groupIndex)"
    }

    private static func cacheKey(source: String, lang: TelegramRich.ThinkingLang) -> String {
        return "\(lang.rawValue)|\(Self.sha256Hex(source))"
    }

    private static func sha256Hex(_ text: String) -> String {
        let digest = SHA256.hash(data: Data(text.utf8))
        return digest.map { String(format: "%02x", $0) }.joined()
    }
}

extension TelegramWorld {
    func thinkingOverrides(for chat: Chat, turn: Int, rowIndex: Int, blocks: [[String: Any]]) -> [Int: TelegramRich.ThinkingDisplay] {
        guard self.thinkingTranslations.hasState(chatId: chat.id, turn: turn, rowIndex: rowIndex) else {
            return [:]
        }
        let sources = TelegramRich.thinkingSourcesByGroup(in: blocks)
        var result: [Int: TelegramRich.ThinkingDisplay] = [:]
        for (groupIndex, source) in sources {
            guard let state = self.thinkingTranslations.state(chatId: chat.id, turn: turn, rowIndex: rowIndex, groupIndex: groupIndex) else {
                continue
            }
            let translated: String? = state.mode == .original
                ? nil
                : self.thinkingTranslations.cachedTranslation(for: source, lang: state.mode)
            let effectiveMode: TelegramRich.ThinkingLang = (state.mode != .original && translated == nil) ? .original : state.mode
            result[groupIndex] = TelegramRich.ThinkingDisplay(
                mode: effectiveMode,
                translatedText: translated,
                keepExpanded: state.keepExpanded
            )
        }
        return result
    }

    func demoTranslateThinking(_ source: String, to target: TelegramRich.ThinkingLang) -> String {
        if target == .zh {
            if source.contains("Inspecting rate limiter lock semantics in auth.py") {
                return "检查 auth.py 中的限流中间件与 Redis/内存存储锁逻辑..."
            }
            return "[演示中文翻译]\n\(source)"
        }
        if target == .en {
            if source.contains("检查 auth.py 中的限流中间件") {
                return "Inspecting rate limiter lock semantics in auth.py..."
            }
            return "[Demo English Translation]\n\(source)"
        }
        return source
    }
}

extension TelegramServer {
    func handleThinkingTranslationCallback(request: TelegramRequest, payload: String, reply: @escaping Reply) {
        func sendAnswer(_ message: String? = nil) {
            reply(self.pressed(message))
        }

        let parts = payload.split(separator: ":", omittingEmptySubsequences: false).map(String.init)
        guard parts.count == 5,
              parts[0] == "opt",
              let turn = Int(parts[1]),
              let rowIndex = Int(parts[2]),
              let groupIndex = Int(parts[3]),
              let mode = TelegramRich.ThinkingLang(rawValue: parts[4]) else {
            sendAnswer()
            return
        }

        let named = self.catalogue.named(request["peer"])
        let msgId = request.int32("msg_id")
        guard let chat = self.catalogue.chat(named, message: msgId),
              let rows = chat.turns[turn],
              rowIndex >= 0,
              rowIndex < rows.count else {
            sendAnswer(TelegramWaitItem.expired)
            return
        }

        let row = rows[rowIndex]
        guard let source = TelegramRich.thinkingSource(in: row.blocks, groupIndex: groupIndex),
              !source.isEmpty else {
            sendAnswer()
            return
        }

        if mode == .original {
            chat.world.thinkingTranslations.setState(
                chatId: chat.id,
                turn: turn,
                rowIndex: rowIndex,
                groupIndex: groupIndex,
                mode: .original,
                keepExpanded: true
            )
            self.sync(chat)
            sendAnswer()
            return
        }

        if chat.world.thinkingTranslations.cachedTranslation(for: source, lang: mode) != nil {
            chat.world.thinkingTranslations.setState(
                chatId: chat.id,
                turn: turn,
                rowIndex: rowIndex,
                groupIndex: groupIndex,
                mode: mode,
                keepExpanded: true
            )
            self.sync(chat)
            sendAnswer()
            return
        }

        if chat.world.isDemo {
            let translated = chat.world.demoTranslateThinking(source, to: mode)
            chat.world.thinkingTranslations.storeTranslation(translated, for: source, lang: mode)
            chat.world.thinkingTranslations.setState(
                chatId: chat.id,
                turn: turn,
                rowIndex: rowIndex,
                groupIndex: groupIndex,
                mode: mode,
                keepExpanded: true
            )
            self.sync(chat)
            sendAnswer()
            return
        }

        chat.world.connection.http(
            "/api/chat/translate-thinking",
            body: ["text": source, "target_lang": mode.rawValue],
            timeout: 45
        ) { [weak self] response in
            guard let self else {
                sendAnswer()
                return
            }
            if let dict = response as? [String: Any],
               let rawTranslated = dict["translated"] as? String {
                let translated = rawTranslated.trimmingCharacters(in: .whitespacesAndNewlines)
                if !translated.isEmpty {
                    chat.world.thinkingTranslations.storeTranslation(translated, for: source, lang: mode)
                    chat.world.thinkingTranslations.setState(
                        chatId: chat.id,
                        turn: turn,
                        rowIndex: rowIndex,
                        groupIndex: groupIndex,
                        mode: mode,
                        keepExpanded: true
                    )
                    self.sync(chat)
                    sendAnswer()
                    return
                }
            }

            let dict = response as? [String: Any]
            let code = dict?["code"] as? String
            let errMsg = (dict?["error"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            let zh = AppLanguage.isChinese
            let userMessage: String
            if code == "no_background_model" {
                userMessage = zh ? "未配置后台翻译模型" : "No background model configured"
            } else if code == "text_too_long" {
                userMessage = zh ? "思考内容过长，无法翻译" : "Thinking text is too long to translate"
            } else if let errMsg, !errMsg.isEmpty {
                userMessage = errMsg
            } else {
                userMessage = zh ? "翻译失败，请稍后重试" : "Translation failed"
            }
            sendAnswer(userMessage)
        }
    }
}
