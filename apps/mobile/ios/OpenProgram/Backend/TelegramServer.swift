import Foundation
import TelegramApi
import TelegramCore

/// The part of a Telegram datacenter this app needs: it answers the calls
/// Telegram's code makes (`messages.getDialogs`, `messages.sendMessage`…) and
/// pushes updates, from what the paired computers hold. Telegram's screens
/// then show OpenProgram's projects, chats and messages without knowing it.
///
/// Everything runs on `queue`. A call with no answer registered gets the error
/// a datacenter gives for a method it does not have.
final class TelegramServer {
    static let shared = TelegramServer()

    typealias Reply = (TelegramAnswer) -> Void
    typealias Handler = (TelegramRequest, @escaping Reply) -> Void

    let queue = DispatchQueue(label: "ai.openprogram.telegram.server")
    /// The computers this server answers from.
    let catalogue = TelegramCatalogue()
    private var handlers: [String: Handler] = [:]
    /// What each main session pushes updates to. A session keeps its sinks
    /// as MTProto keeps its message services: the one Telegram hands over is
    /// a wrapper nothing else holds.
    private var sinks: [ObjectIdentifier: [NetworkEngineUpdateSink]] = [:]
    /// Telegram has read the chat list in this run.
    var chatListRead = false
    /// How far Telegram says it has read each row. It is not told a lower
    /// number, as when the newest message went: it would correct that without end.
    var readRows: [TelegramCatalogue.Row: Int32] = [:]

    private final class WeakFollower {
        weak var value: NetworkEngineSessionDelegate?

        init(_ value: NetworkEngineSessionDelegate) {
            self.value = value
        }
    }

    private var followers: [WeakFollower] = []
    private var reachable = false

    private var connectionState: NetworkEngineConnectionState {
        return NetworkEngineConnectionState(isNetworkAvailable: true, isConnected: self.reachable, isUpdatingConnectionContext: false, isPerformingServiceTasks: false, proxyAddress: nil, proxyHasConnectionIssues: false)
    }

    /// Telegram's connection status ("Connecting…" over the chat list) is the
    /// computer's: the session's delegate is told when it answers and when it
    /// stops answering.
    func follow(_ delegate: NetworkEngineSessionDelegate) {
        self.queue.async {
            self.followers.removeAll(where: { $0.value == nil })
            self.followers.append(WeakFollower(delegate))
            delegate.networkSessionConnectionStateChanged(self.connectionState)
        }
    }

    private init() {
        self.registerAccount()
        self.registerChats()
        self.registerMessages()
        self.registerLive()
        self.registerWaiting()
        self.registerArrangement()
        self.registerSearch()
        self.registerMedia()
        self.registerWaits()
        self.registerLanguages()
        self.registerComputers()
        self.registerBrowserSettings()
        self.registerAbsent()
        self.catalogue.changed = { [weak self] updates in
            self?.push(updates)
        }
        self.catalogue.reachable = { [weak self] open in
            guard let self else {
                return
            }
            self.reachable = open
            let state = self.connectionState
            for follower in self.followers {
                follower.value?.networkSessionConnectionStateChanged(state)
            }
        }
    }

    /// Starts reading the paired computers. Called once the app is running.
    func start() {
        self.queue.async {
            self.catalogue.start(queue: self.queue)
        }
    }

    func on(_ name: String, _ handler: @escaping Handler) {
        self.handlers[TelegramRequest.key(name)] = handler
    }

    /// An answer that needs nothing but the call.
    func on(_ name: String, _ value: @escaping (TelegramRequest) -> TelegramAnswer) {
        self.on(name) { request, reply in
            reply(value(request))
        }
    }

    func answer(payload: Data, completion: @escaping Reply) {
        self.queue.async {
            guard var request = TelegramRequest(payload: payload) else {
                TelegramServerLog.write("unreadable call, \(payload.count) bytes")
                completion(.error(400, "INPUT_METHOD_INVALID"))
                return
            }
            while let inner = request.inner {
                request = inner
            }
            guard let handler = self.handlers[TelegramRequest.key(request.name)] else {
                TelegramServerLog.write("no answer for \(request.name)")
                completion(.notImplemented)
                return
            }
            TelegramServerLog.write("call \(request.name)")
            handler(request, completion)
        }
    }

    /// Telegram does not want the answer any more: the person deleted the
    /// message a call sends.
    func withdraw(payload: Data) {
        self.queue.async {
            guard var request = TelegramRequest(payload: payload) else {
                return
            }
            while let inner = request.inner {
                request = inner
            }
            var messages: [Int64] = []
            let name = TelegramRequest.key(request.name)
            if name == TelegramRequest.key("messages.sendMessage") || name == TelegramRequest.key("messages.sendMedia") {
                messages = [request.int64("random_id")]
            } else if name == TelegramRequest.key("messages.sendMultiMedia") {
                messages = ((request["multi_media"] as? [Any]) ?? []).compactMap { item in
                    if let item = item as? Api.InputSingleMedia, case let .inputSingleMedia(data) = item {
                        return data.randomId
                    }
                    return nil
                }
            }
            for message in messages {
                self.catalogue.worlds.forEach { $0.withdraw(message) }
            }
        }
    }

    func addUpdateSink(_ sink: NetworkEngineUpdateSink, of session: ObjectIdentifier) {
        self.queue.async {
            self.sinks[session, default: []].append(sink)
        }
    }

    /// A session that stopped is pushed nothing more.
    func removeUpdateSinks(of session: ObjectIdentifier) {
        self.queue.async {
            self.sinks[session] = nil
        }
    }

    /// Pushes one update of a forum, at the next point of its sequence;
    /// `edited` is the message it is in place of, if it is one.
    func push(channel: Int64, edited: Int32? = nil, users: [Api.User] = [], chats: [Api.Chat] = [], _ make: (Int32) -> Api.Update) {
        let pts = self.catalogue.nextPts(channel: channel)
        let update = make(pts)
        self.catalogue.record(update, channel: channel, pts: pts, edited: edited)
        self.push(.updates(.init(updates: [update], users: users, chats: chats, date: Int32(Date().timeIntervalSince1970), seq: 0)))
    }

    /// Updates as a datacenter pushes them on the account's main session, in
    /// the box Telegram's parser hands a session's messages over in.
    func push(_ updates: Api.Updates) {
        let message = BoxedMessage(updates)
        for sink in self.sinks.values.joined() {
            sink.networkSessionDidReceive(message: message)
        }
    }
}

/// The server's log, read when a screen shows something Telegram's would not.
enum TelegramServerLog {
    private static let handle: FileHandle? = {
        guard let folder = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask).first else {
            return nil
        }
        let url = folder.appendingPathComponent("telegram-server.log")
        FileManager.default.createFile(atPath: url.path, contents: nil)
        return try? FileHandle(forWritingTo: url)
    }()

    static func write(_ line: String) {
        #if DEBUG
        if let data = (line + "\n").data(using: .utf8) {
            self.handle?.write(data)
        }
        #endif
    }
}
