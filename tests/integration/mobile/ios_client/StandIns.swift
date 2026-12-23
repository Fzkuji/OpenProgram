import Combine
import Foundation
import TelegramApi

/// How many seconds pass for the app in one second (CLOCK_SPEED): a test of a wait of
/// half a minute takes a tenth of it. The app's own files call the two below, which
/// Swift prefers to those of the system because they take exactly what is given.
let clockSpeed = ProcessInfo.processInfo.environment["CLOCK_SPEED"].flatMap(Double.init) ?? 1

extension DispatchQueue {
    func asyncAfter(deadline: DispatchTime, execute work: @escaping () -> Void) {
        let now = DispatchTime.now()
        let left = deadline > now ? Double(deadline.uptimeNanoseconds - now.uptimeNanoseconds) / 1e9 : 0
        self.asyncAfter(deadline: now + left / clockSpeed, qos: .unspecified, flags: [], execute: work)
    }
}

extension URLRequest {
    init(url: URL, timeoutInterval: TimeInterval) {
        self.init(url: url, cachePolicy: .useProtocolCachePolicy, timeoutInterval: timeoutInterval / clockSpeed)
    }
}

// What TelegramWorld and ComputerConnection use of the app's other files, kept
// to what a send needs. TelegramMarkers is not here: the test takes the app's.

struct Computer: Equatable, Sendable {
    static let demoID = "demo"
    let id: String
    var name: String
    var addresses: [String]
}

final class ComputerStore: ObservableObject {
    static let shared = ComputerStore()
    static let session = URLSession(configuration: .ephemeral)
    @Published var address: String?
    @Published var currentID: String?
    var computers: [Computer] = []

    func credential(for id: String) -> String? { return nil }
    func connect() {}
    static func ordered(_ addresses: [String]) -> [String] { return addresses }
    /// Every address here is of this machine: by its name it stands for a remote one.
    static func isLocal(_ origin: String) -> Bool { return !origin.contains("localhost") }
}

enum TelegramServerLog {
    static func write(_ line: String) {
        FileHandle.standardError.write(Data((line + "\n").utf8))
    }
}

func bits(_ numbers: Int32...) -> Int32 {
    return numbers.reduce(0) { $0 | (Int32(1) << $1) }
}

struct TelegramFileFacts {
    var size: Int64
    var type: String
}

struct TelegramUpload {
    var name: String
    var data: Data
    var facts: TelegramFileFacts
}

final class TelegramFiles {
    var known: [String: TelegramFileFacts] = [:]

    func expect(_ facts: TelegramFileFacts, session: String) {}
    func settle(_ facts: TelegramFileFacts, session: String) {}
    func know(_ path: String, _ facts: TelegramFileFacts) { self.known[path] = facts }
    func askAgain() {}
    func learn(_ files: [TelegramFile], session: String, connection: ComputerConnection, completion: @escaping () -> Void) { completion() }
}

final class TelegramThinkingTranslationStore {
    func resetModes() {}
}

enum TelegramRich {
    static func whenAvailable(on queue: DispatchQueue, _ block: @escaping () -> Void) { block() }
}

extension TelegramWorld {
    enum Side {
        case forum
        case agent

        var told: ReferenceWritableKeyPath<Chat, [Int32: String]> {
            return self == .forum ? \Chat.told : \Chat.toldDirect
        }
    }

    var users: [Api.User] { return [] }

    func place(_ chat: Chat, _ side: Side) -> Int32? { return 0 }
    func last(of chat: Chat, _ side: Side = .forum) -> Int32 { return 0 }
    func top(of chat: Chat, _ side: Side) -> Int32 { return 0 }

    func number(_ chat: Chat, _ side: Side, _ spot: TelegramIdentity.Spot, at second: Int32, after: Int32, last: Bool = false) -> Int32 {
        return after + 1
    }

    func loadDemoData(for computer: Computer) {}
    func demoStop(_ chat: Chat) {}
    func demoAnswerWait(_ wait: TelegramWaitItem, in chat: Chat, summary: String) {}
    func demoSend(_ chat: Chat, _ side: Side, text: String, files: [TelegramUpload], ids: [Int32], date: Int32, completion: @escaping ((ids: [Int32], date: Int32)?) -> Void) {}
}
