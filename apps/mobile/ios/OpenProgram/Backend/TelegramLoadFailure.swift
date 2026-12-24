import Foundation
import TelegramApi

/// A chat whose messages could not be read says so in the place of them: a
/// message with the reason and a button that reads it again. Telegram would
/// otherwise show a chat that loads, and ask again and again without a word.
struct TelegramLoadFailure: Equatable {
    /// What the button sends.
    static let again = "opl"

    let text: String

    private static var zh: Bool {
        return AppLanguage.isChinese
    }

    /// `code` is the computer's own; nil: it did not answer.
    init(code: String?, by computer: String) {
        let zh = Self.zh
        let why: String
        switch code {
        case nil:
            why = zh ? "\(computer) 没有回应。" : "\(computer) did not answer."
        case "session_not_found":
            why = zh ? "\(computer) 上已没有这个对话。" : "\(computer) does not have this chat any more."
        case "forbidden":
            why = zh ? "\(computer) 不允许这台手机读取它。" : "\(computer) does not allow this phone to read it."
        case let code?:
            why = zh ? "\(computer) 没能读取它（\(code)）。" : "\(computer) could not read it (\(code))."
        }
        self.init(why)
    }

    /// `absence` says why the computer cannot be asked.
    init(absence: String) {
        self.init(absence + (Self.zh ? "。" : "."))
    }

    private init(_ why: String) {
        self.text = (Self.zh ? "无法加载此对话。" : "This chat could not be loaded. ") + why
    }

    var button: Api.ReplyMarkup {
        let again = Api.KeyboardInlineButton.keyboardInlineButton(.init(flags: 0, style: nil, text: Self.zh ? "重试" : "Try Again",
                                                                       type: .inlineButtonTypeCallback(.init(flags: 0, data: Buffer(data: Data(Self.again.utf8))))))
        return .replyInlineMarkup(.init(flags: 0, rows: [.keyboardInlineButtonRow(.init(buttons: [again]))]))
    }
}
