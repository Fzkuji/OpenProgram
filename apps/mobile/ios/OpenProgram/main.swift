import Foundation
import MTProtoRustEngine
import TelegramCore
import UIKit

// Telegram's main.m starts its `Application` and `AppDelegate`; so does this.
// Before that, the two things Telegram's app gets from a datacenter and this
// one gets from the paired computer: the account (the phone itself, no
// sign-in) and the engine that answers Telegram's API in this process.
if let container = FileManager.default.containerURL(forSecurityApplicationGroupIdentifier: "group.\(Bundle.main.bundleIdentifier!)") {
    let rootPath = rootPathForBasePath(container.path)
    TelegramIdentity.renew(rootPath: rootPath)
    TelegramAccountSeed.ensure(rootPath: rootPath)
}
RustNetworkEngineFactory.makeEngine = { _ in
    OpenProgramNetworkEngine(server: TelegramServer.shared)
}
TelegramServer.shared.start()
OpenProgramHooksSetup.install()
MainActor.assumeIsolated {
    PairingCover.shared.start()
}
TelegramRich.start()

_ = UIApplicationMain(CommandLine.argc, CommandLine.unsafeArgv, "Application", "AppDelegate")
