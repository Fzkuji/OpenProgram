import Foundation
import TelegramApi
import TelegramApiObjC

/// One call of Telegram's API as the app makes it: the function's name in
/// Telegram's schema (`messages.getDialogs`) and its arguments by their schema
/// names. Telegram's code only ever writes these calls; reading one back is
/// what a server does, so it is done here, from the schema table the API layer
/// carries (`TLApiFunctionAt`).
struct TelegramRequest {
    let name: String
    /// By `key(_:)` of the schema's name, so `offset_id` and `offsetId` are one.
    let arguments: [String: Any]

    /// A schema name without its case and separators: the table and the
    /// schema file write the same name differently.
    static func key(_ name: String) -> String {
        return name.lowercased().filter { $0 != "_" && $0 != "." }
    }

    subscript(_ name: String) -> Any? {
        return self.arguments[TelegramRequest.key(name)]
    }

    func int32(_ name: String) -> Int32 {
        return (self[name] as? Int32) ?? 0
    }

    func int64(_ name: String) -> Int64 {
        return (self[name] as? Int64) ?? 0
    }

    func string(_ name: String) -> String {
        return (self[name] as? String) ?? ""
    }

    func flag(_ bit: Int32, in name: String = "flags") -> Bool {
        return self.int32(name) & (1 << bit) != 0
    }

    /// A call another call carries (`invokeWithoutUpdates`, `invokeAfterMsg`…).
    var inner: TelegramRequest? {
        return self["query"] as? TelegramRequest
    }
}

private let vectorConstructor: Int32 = 481674261

private let functionsById: [Int32: UnsafePointer<TLFunctionInfo>] = {
    var result: [Int32: UnsafePointer<TLFunctionInfo>] = [:]
    for index in 0 ..< TLApiFunctionCount {
        let info = TLApiFunctionAt(index)
        result[Int32(bitPattern: info.pointee.constructor.constructorId)] = info
    }
    return result
}()

extension TelegramRequest {
    init?(payload: Data) {
        let reader = BufferReader(Buffer(data: payload))
        guard let request = TelegramRequest.read(reader) else {
            return nil
        }
        self = request
    }

    private static func read(_ reader: BufferReader) -> TelegramRequest? {
        guard let id = reader.readInt32(), let info = functionsById[id] else {
            return nil
        }
        let constructor = info.pointee.constructor
        var arguments: [String: Any] = [:]
        var values: [Any?] = []
        for index in 0 ..< Int(constructor.fieldCount) {
            guard let field = constructor.fields?[index] else {
                return nil
            }
            if field.flagsFieldIndex >= 0 {
                let flags = (values[Int(field.flagsFieldIndex)] as? Int32) ?? 0
                if flags & (1 << Int32(field.flagBit)) == 0 {
                    values.append(nil)
                    continue
                }
            }
            let name = String(cString: field.name)
            let value: Any?
            if name == "query" {
                // The call this one carries takes the rest of the payload.
                value = TelegramRequest.read(reader)
            } else {
                value = TelegramRequest.read(reader, field: field)
            }
            guard let value else {
                return nil
            }
            values.append(value)
            arguments[TelegramRequest.key(name)] = value
        }
        return TelegramRequest(name: String(cString: constructor.name), arguments: arguments)
    }

    private static func read(_ reader: BufferReader, field: TLFieldInfo) -> Any? {
        switch field.kind {
        case .vector:
            if field.isBoxedVector != 0 {
                guard reader.readInt32() == vectorConstructor else {
                    return nil
                }
            }
            guard let count = reader.readInt32(), count >= 0 else {
                return nil
            }
            var items: [Any] = []
            for _ in 0 ..< count {
                guard let item = TelegramRequest.read(reader, kind: field.elementKind, field: field) else {
                    return nil
                }
                items.append(item)
            }
            return items
        default:
            return TelegramRequest.read(reader, kind: field.kind, field: field)
        }
    }

    private static func read(_ reader: BufferReader, kind: TLFieldKind, field: TLFieldInfo) -> Any? {
        switch kind {
        case .int32:
            return reader.readInt32()
        case .int64:
            return reader.readInt64()
        case .double:
            return reader.readDouble()
        case .int256:
            return reader.readBuffer(32)?.makeData()
        case .string:
            return parseBytes(reader).flatMap { String(data: $0.makeData(), encoding: .utf8) }
        case .bytes:
            return parseBytes(reader)?.makeData()
        case .object:
            if field.isBareObject != 0 {
                let id = Int32(bitPattern: TLApiConstructorAt(UInt32(field.constructorIndex)).pointee.constructorId)
                return Api.parse(reader, signature: id)
            }
            guard let id = reader.readInt32() else {
                return nil
            }
            return Api.parse(reader, signature: id)
        case .vector:
            return nil
        @unknown default:
            return nil
        }
    }
}

/// A value of Telegram's API written the way a server sends it.
enum TelegramResponse {
    static func data(_ value: TLObjectBacked) -> Data {
        let buffer = Buffer()
        value.serialize(buffer, true)
        return buffer.makeData()
    }

    static func data(_ values: [TLObjectBacked]) -> Data {
        let buffer = Buffer()
        buffer.appendInt32(vectorConstructor)
        buffer.appendInt32(Int32(values.count))
        for value in values {
            value.serialize(buffer, true)
        }
        return buffer.makeData()
    }

    static func data(_ values: [Int32]) -> Data {
        let buffer = Buffer()
        buffer.appendInt32(vectorConstructor)
        buffer.appendInt32(Int32(values.count))
        for value in values {
            buffer.appendInt32(value)
        }
        return buffer.makeData()
    }

    static func data(_ values: [Int64]) -> Data {
        let buffer = Buffer()
        buffer.appendInt32(vectorConstructor)
        buffer.appendInt32(Int32(values.count))
        for value in values {
            buffer.appendInt64(value)
        }
        return buffer.makeData()
    }
}
