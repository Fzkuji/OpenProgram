import Foundation

// Stands in for Google's reCAPTCHA Enterprise library (a binary Telegram links,
// third-party/recaptcha), which Telegram's app delegate asks for a token when
// a datacenter wants one before a sign-up. This app never signs up with
// Telegram, so no client is ever made: what the delegate names is declared
// here, as the library declares it, and reports that there is none.

public final class RecaptchaAction: NSObject {
    public static let login = RecaptchaAction()
    public static let signup = RecaptchaAction()

    public static func custom(_ action: String) -> RecaptchaAction {
        return RecaptchaAction()
    }
}

public final class RecaptchaClient: NSObject {
    public func execute(withAction action: RecaptchaAction, withTimeout timeout: Double = 10000.0, completion: @escaping (String?, Error?) -> Void) {
        completion(nil, CocoaError(.featureUnsupported))
    }
}

public final class Recaptcha: NSObject {
    public static func fetchClient(withSiteKey siteKey: String, completion: @escaping @Sendable (RecaptchaClient?, Error?) -> Void) {
        completion(nil, CocoaError(.featureUnsupported))
    }
}
