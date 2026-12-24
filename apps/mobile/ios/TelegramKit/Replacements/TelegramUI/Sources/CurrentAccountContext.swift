import UIKit
import Display
import AccountContext

// OpenProgram's file, beside Telegram's (TelegramKit/Replacements/TelegramUI).
// The app answers Telegram's API in this process, and Telegram's own Markdown
// converter, which that code uses for an agent's reply, takes the account's
// context. The app delegate keeps it to this module.

/// What the app does before Telegram's app delegate does anything.
public var openProgramLaunch: (() -> Void)?

/// The context of the account on screen; nil before its screens are made.
/// Main thread.
public func currentAccountContext() -> AccountContext? {
    guard let delegate = UIApplication.shared.delegate as? AppDelegate, let root = delegate.mainWindow?.viewController as? TelegramRootController else {
        return nil
    }
    return root.chatListController?.context
}

/// The root Telegram navigation controller on screen; main thread.
public func currentNavigationController() -> NavigationController? {
    guard let delegate = UIApplication.shared.delegate as? AppDelegate, let root = delegate.mainWindow?.viewController as? TelegramRootController else {
        return nil
    }
    return root
}
