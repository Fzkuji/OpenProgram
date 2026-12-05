import Foundation
import Postbox
internal import TelegramApi

// OpenProgram's file, beside Telegram's (TelegramKit/Replacements/TelegramCore).
// The app answers Telegram's API in this process, in a datacenter's place. A
// datacenter sends two values this module otherwise only writes as input to
// one, with functions it keeps to itself: they are written here, serialized,
// for the answering code to put into the messages it sends.

/// A page as the `RichMessage` a datacenter sends with a message.
public func serializedRichMessage(instantPage: InstantPage, isPartial: Bool) -> Data {
    var flags: Int32 = 0
    if instantPage.rtl {
        flags |= 1 << 0
    }
    if isPartial {
        flags |= 1 << 1
    }
    let message = Api.RichMessage.richMessage(Api.RichMessage.Cons_richMessage(flags: flags, blocks: instantPage.blocks.compactMap { $0.apiInputBlock() }, photos: [], documents: []))
    let buffer = Buffer()
    message.serialize(buffer, true)
    return buffer.makeData()
}

/// A message's entities as a datacenter sends them, each serialized.
public func serializedMessageEntities(_ entities: [MessageTextEntity]) -> [Data] {
    return apiEntitiesFromMessageTextEntities(entities, associatedPeers: SimpleDictionary()).map { entity in
        let buffer = Buffer()
        entity.serialize(buffer, true)
        return buffer.makeData()
    }
}
