// Stands in for Telegram's AccountContext, which the copied interface code
// reaches but this app has none of (TelegramKit/Package.swift): the
// signed-in account and its caches. No copied view the app shows is handed
// one.
import Foundation

public protocol AccountContext: AnyObject {
    var animationCache: AnyObject { get }
    var animationRenderer: AnyObject { get }
}
