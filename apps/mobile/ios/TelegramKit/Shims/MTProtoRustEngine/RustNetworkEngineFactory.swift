import Foundation
import MtProtoKit
import TelegramCore

/// Telegram's app delegate gives every account's network
/// `RustNetworkEngineFactory()`: the factory of its engine other than
/// MtProtoKit, its Rust MTProto client. This app has no Telegram server to
/// reach, so the engine made here is the one that answers Telegram's API from
/// OpenProgram. The app installs it in `makeEngine` before it starts.
public final class RustNetworkEngineFactory: NetworkEngineFactory {
    public static var makeEngine: ((MTContext) -> NetworkEngine?)?

    public init() {
    }

    public func makeEngine(context: MTContext, isAppExtension: Bool) -> NetworkEngine? {
        return RustNetworkEngineFactory.makeEngine?(context)
    }
}
