import AccountContext
import Foundation
import TelegramCore

// OpenProgram's file, beside Telegram's (TelegramKit/Replacements/QrCodeUI).

/// The link a computer's pairing code holds, as the app knows it
/// (Backend/PairingLink.swift): the scanner of Settings > Devices takes it,
/// and a tapped one is asked about and not opened as a web page.
public enum OpenProgramPairingLink {
    /// Why a scanned link did not pair; `retry` is the button of another try,
    /// where one may do.
    public struct Problem {
        public let text: String
        public let retry: String?

        public init(text: String, retry: String?) {
            self.text = text
            self.retry = retry
        }
    }

    public static var isOne: ((String) -> Bool)?
    /// Asks the person, and pairs if they say so.
    public static var open: ((AccountContext, String) -> Void)?
    public static var problem: ((String, ApproveAuthTransferTokenError) -> Problem)?
}
