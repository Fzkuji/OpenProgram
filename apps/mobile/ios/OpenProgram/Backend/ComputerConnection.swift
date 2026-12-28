import Foundation

/// The phone's connection to one paired computer: OpenProgram's one WebSocket
/// (`{"action": …}` out, `{"type": …, "data": …}` in) and its few HTTP calls,
/// both under the device credential. It is told the ways to the computer
/// (`follow`) and finds the one it answers on; a dropped socket is opened
/// again, and a computer that is asleep is asked for less and less often.
/// Every socket and every HTTP call follows a search (`ComputerReach.find`),
/// in which the computer proves that it is the one before the credential goes
/// there.
final class ComputerConnection: NSObject, URLSessionWebSocketDelegate {
    /// A frame the computer sent: its `type` and `data`.
    var received: ((String, Any, [String: Any]) -> Void)?
    /// The socket opened (true), or it ended or the computer has no address (false).
    var connected: ((Bool) -> Void)?
    /// What the Worker says it can do (`worker_capabilities`), once per
    /// connection and before it answers anything; empty when it says nothing.
    var announced: ((Set<String>) -> Void)?
    /// The computer proved its device key over this connection, and the phone its own. It comes after `announced`.
    var bound: ((String) -> Void)?
    /// What the computer says of the person's devices: `my_devices` and `my_devices_view`.
    var devices: ((String, [String: Any]) -> Void)?
    /// Who the Worker says it is, on the same frame.
    var introduced: ((Wire.ServerIdentity) -> Void)?
    /// The computer itself says that it does not accept the phone any more.
    var refused: ((String) -> Void)?
    /// The computer that gave the credential proved itself, for the first time.
    var proved: ((ComputerRoute) -> Void)?
    /// The computer was tried and there is no connection to it.
    var absent: (() -> Void)?
    /// `isUnproven` changed.
    var doubted: (() -> Void)?
    /// What answers at the computer's addresses is not proved to be it and
    /// does not accept the phone.
    private(set) var isUnproven = false {
        didSet {
            if self.isUnproven != oldValue {
                self.doubted?()
            }
        }
    }
    /// The frames that are read here. The computer sends no others but the
    /// answers to what it is asked.
    var frames: [String] = []
    /// Where the socket goes.
    private(set) var target: ComputerRoute?
    /// Where the computer answered in the last search, for its HTTP calls. Nil
    /// from when the network changed or the socket ended until it answers again.
    private var answering: ComputerRoute?
    /// The HTTP calls that wait for the search.
    private var calls: [(ComputerRoute?) -> Void] = []
    /// The address the computer was connected on last.
    private var last: String?
    /// Every way to the computer, the direct ones first.
    private var routes: [ComputerRoute] = []
    private var seeking: Task<Void, Never>?
    /// The search that counts; those before it are over.
    private var seekNumber = 0
    private var retryNumber = 0
    /// Attempts since the computer said something last.
    private var failures = 0
    /// How long after a connection that worked the first attempt comes, and
    /// the pauses after attempts that failed; the last one goes on.
    struct Retry {
        var first: TimeInterval = 0.5
        var pauses: [TimeInterval] = [5, 10, 20, 40, 60]
    }

    static var retry = Retry()

    private let queue: DispatchQueue
    private lazy var session = URLSession(configuration: ComputerReach.session.configuration, delegate: self, delegateQueue: {
        let operations = OperationQueue()
        operations.underlyingQueue = self.queue
        operations.maxConcurrentOperationCount = 1
        return operations
    }())
    private var socket: URLSessionWebSocketTask?
    private var isOpen = false
    private var hasAnnounced = false
    private var pending: [[String: Any]] = []
    /// Asked for while an attempt was under way: if it fails, the next one does not wait.
    private var isWanted = false
    private var generation = 0
    private var ping: DispatchSourceTimer?
    private var pongWatchdog: DispatchSourceTimer?
    /// How often the connection is tried, how long an answer may take, and
    /// the slowest upload one is waited for behind, in bytes a second.
    struct Heartbeat {
        var interval: TimeInterval = 15
        var limit: TimeInterval = 10
        /// The limit when there is a reason to doubt the socket: the app is in
        /// front again, the network changed, the computer answered at another
        /// address, or something of it is asked for.
        var addressChangeLimit: TimeInterval = 3
        var slowestUpload: Double = 65536
        /// That on the local network, once another address answers and the
        /// local one did not: a large file must not hold a dead socket for minutes.
        var slowestLocalUpload: Double = 1_048_576
    }

    static var heartbeat = Heartbeat()
    /// Set from a ping until its pong. Another behind it would tell no more.
    private var awaitsPong = false
    /// How long the computer may say nothing while a ping is unanswered.
    private var pongLimit: TimeInterval = 0
    private var pongDeadline = DispatchTime.distantFuture
    /// Bytes sent on this socket, as many of them as went before the last
    /// ping, and as many as are known to have arrived: those before a ping
    /// that was answered.
    private var sentBytes = 0
    private var sentBeforePing = 0
    private var arrivedBytes = 0
    private var fragments: [String: String] = [:]
    /// The phone's question for a proof of the computer's key, until it is answered.
    private var deviceNonce: String?

    init(queue: DispatchQueue) {
        self.queue = queue
        super.init()
    }

    /// An open direct socket can outlive an address change. A passage
    /// also needs its path: one credential opens several computers there.
    private func stillListed(_ route: ComputerRoute) -> Bool {
        if route.through != nil {
            return self.routes.contains(route)
        }
        return self.routes.contains { $0.through == nil && $0.token == route.token }
    }

    /// The ways to the computer from now on; none: the phone has no
    /// credential for it. `last` is the address it answered on last.
    func follow(_ routes: [ComputerRoute], last: String?) {
        self.last = self.last ?? last
        let isSame = routes == self.routes
        self.routes = routes
        guard !isSame else {
            return
        }
        if let target = self.target, !self.stillListed(target) {
            self.target = nil
            self.leave()
        }
        self.answering = nil
        guard !routes.isEmpty else {
            self.seeking?.cancel()
            self.seeking = nil
            self.seekNumber += 1
            self.isUnproven = false
            self.settle()
            return
        }
        if self.target == nil {
            self.failures = 0
        }
        self.seek()
    }

    /// The network changed, or the app is in front again: the computer may
    /// answer, on another address than before.
    func wake() {
        self.failures = 0
        self.answering = nil
        if self.isOpen {
            self.test()
        } else {
            // A socket being opened may go to an address of a network that is gone.
            self.leave()
        }
        self.seek()
    }

    /// Something of the computer is asked for, as by opening a chat: an open
    /// socket shows whether it still works, and a pause ends. So does the one
    /// that would come after an attempt under way.
    func wanted() {
        if self.isOpen {
            self.test()
            return
        }
        self.failures = 0
        if self.socket == nil && self.seeking == nil {
            self.seek()
        } else {
            self.isWanted = true
        }
    }

    /// The open socket has a short time to show that it still works.
    private func test() {
        guard let target = self.target else {
            return
        }
        let slowest = ComputerReach.isLocal(target.base) ? Self.heartbeat.slowestLocalUpload : Self.heartbeat.slowestUpload
        self.beat(within: Self.heartbeat.addressChangeLimit, uploadingAt: slowest, generation: self.generation)
    }

    private func seek() {
        guard !self.routes.isEmpty else {
            return
        }
        self.retryNumber += 1
        self.seekNumber += 1
        let number = self.seekNumber
        let routes = self.routes
        let last = self.last
        self.seeking?.cancel()
        self.seeking = Task { [weak self] in
            let found = await ComputerReach.find(routes, last: last, usual: { route in
                self?.queue.async {
                    if number == self?.seekNumber {
                        self?.answered(route)
                    }
                }
            })
            self?.queue.async {
                self?.found(found, by: number)
            }
        }
    }

    private func found(_ found: ComputerReach.Found, by number: Int) {
        guard number == self.seekNumber else {
            return
        }
        self.seeking = nil
        switch found {
        case let .answered(route):
            self.answered(route)
        case let .revoked(passage):
            if let direct = self.routes.first(where: { $0.through == nil }) {
                self.refused?(direct.token)
            }
            if let passage {
                self.answered(passage)
            }
        case .unproven:
            self.isUnproven = true
        case .none:
            self.isUnproven = false
        }
        self.settle()
        self.retryLater()
    }

    private func answered(_ route: ComputerRoute) {
        self.isUnproven = false
        self.answering = route
        if route.proves, !self.routes.contains(where: { $0 == route && $0.proves }) {
            self.proved?(route)
        }
        self.connect(to: route)
        if route.expectedHost != nil && self.isOpen {
            // connect may have kept a better, already verified socket.
            self.answering = self.target
        }
        self.settle()
    }

    /// Hold session HTTP calls too while a passage identifies its destination.
    private var awaitingHost: Bool {
        return self.answering?.expectedHost != nil && self.socket != nil && !self.isOpen
    }

    /// Lets the HTTP calls go that waited for the search.
    private func settle() {
        guard !self.awaitingHost else { return }
        let calls = self.calls
        self.calls = []
        for call in calls {
            call(self.answering)
        }
    }

    /// Gives an HTTP call the address the computer answers on; nil: it answers on none.
    private func reach(_ call: @escaping (ComputerRoute?) -> Void) {
        if self.awaitingHost {
            self.calls.append(call)
            return
        }
        if self.answering != nil || self.routes.isEmpty {
            call(self.answering)
            return
        }
        self.calls.append(call)
        if self.seeking == nil {
            self.seek()
        }
    }

    /// Plans the next attempt once this one is over: no address answered and
    /// no socket is being opened.
    private func retryLater() {
        guard self.socket == nil, self.seeking == nil, !self.routes.isEmpty else {
            return
        }
        if self.isWanted {
            self.isWanted = false
            self.seek()
            return
        }
        self.absent?()
        let pause = Self.retry.pauses[min(self.failures, Self.retry.pauses.count - 1)]
        self.failures += 1
        self.retry(after: pause)
    }

    private func retry(after pause: TimeInterval) {
        self.retryNumber += 1
        let number = self.retryNumber
        self.queue.asyncAfter(deadline: .now() + pause) { [weak self] in
            guard let self, number == self.retryNumber else {
                return
            }
            self.seek()
        }
    }

    /// The computer answers at `target` from now on.
    private func connect(to target: ComputerRoute) {
        if target == self.target && self.socket != nil {
            return
        }
        // Keep an already-open socket to the same computer unless the other
        // way is a better one: the local network, or not through another computer.
        if let current = self.target, self.isOpen,
           self.stillListed(current),
           target.rank >= current.rank {
            // Another address answers now, as after leaving the local network.
            self.test()
            return
        }
        self.target = target
        self.open()
    }

    /// Ends for good: nothing is sent or reported after it.
    func end() {
        self.connected = nil
        self.announced = nil
        self.bound = nil
        self.devices = nil
        self.introduced = nil
        self.refused = nil
        self.proved = nil
        self.doubted = nil
        self.absent = nil
        self.received = nil
        self.routes = []
        self.seeking?.cancel()
        self.seeking = nil
        self.seekNumber += 1
        self.retryNumber += 1
        self.target = nil
        self.answering = nil
        self.settle()
        self.pending = []
        self.generation += 1
        self.isOpen = false
        self.socket = nil
        self.ping?.cancel()
        self.ping = nil
        self.pongWatchdog?.cancel()
        self.pongWatchdog = nil
        self.session.invalidateAndCancel()
    }

    /// Leaves the socket. What was sent on an open one and not answered will not be.
    private func leave() {
        self.generation += 1
        self.retryNumber += 1
        self.socket?.cancel(with: .goingAway, reason: nil)
        self.socket = nil
        self.ping?.cancel()
        self.ping = nil
        self.pongWatchdog?.cancel()
        self.pongWatchdog = nil
        self.fragments = [:]
        self.deviceNonce = nil
        if self.isOpen {
            self.isOpen = false
            self.connected?(false)
        }
    }

    private func open() {
        self.leave()
        guard let target = self.target, var components = URLComponents(string: target.base) else {
            return
        }
        components.scheme = components.scheme == "https" ? "wss" : "ws"
        components.path += "/ws"
        components.queryItems = self.frames.isEmpty ? nil : [URLQueryItem(name: "frames", value: self.frames.joined(separator: ","))]
        guard let wsURL = components.url else {
            return
        }
        let request = ComputerReach.request(wsURL, token: target.token, timeout: ComputerReach.isLocal(target.base) ? 5 : 15)
        let socket = self.session.webSocketTask(with: request)
        socket.maximumMessageSize = 64 << 20
        self.socket = socket
        socket.resume()
        self.receive(from: socket, generation: self.generation)
    }

    private func receive(from socket: URLSessionWebSocketTask, generation: Int) {
        socket.receive { [weak self] result in
            guard let self, generation == self.generation else {
                return
            }
            switch result {
            case let .success(message):
                let isTimed = self.pongWatchdog != nil
                self.pongWatchdog?.cancel()
                self.pongWatchdog = nil
                var data: Data?
                switch message {
                case let .string(text):
                    data = text.data(using: .utf8)
                case let .data(bytes):
                    data = bytes
                @unknown default:
                    break
                }
                if let data {
                    self.deliver(data)
                }
                if isTimed, self.awaitsPong, generation == self.generation {
                    // It can have left before the ping did: the time for the
                    // answer starts again, and does not end.
                    self.armPongWatchdog(after: self.pongLimit, generation: generation)
                }
                self.receive(from: socket, generation: generation)
            case .failure:
                self.dropped(generation: generation)
            }
        }
    }

    private func deliver(_ data: Data) {
        guard let frame = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any], let type = frame["type"] as? String else {
            return
        }
        // The path may have been reassigned since the phone last read
        // the list. No view, pending message or capability reaches a new host.
        if let expected = self.target?.expectedHost, !self.isOpen {
            guard type == "worker_capabilities",
                  let server = frame["server"] as? [String: Any],
                  Wire.ServerIdentity(json: server).host?.id == expected else {
                self.dropped(generation: self.generation)
                return
            }
            self.ready()
        }
        if type == "pong" {
            self.awaitsPong = false
            self.arrivedBytes = self.sentBeforePing
            // A Worker reads frames only after it has announced itself, so a
            // pong with nothing before it is from one that announces nothing.
            self.announce([])
            return
        }
        if type == "worker_capabilities" {
            let server = Wire.ServerIdentity(json: (frame["server"] as? [String: Any]) ?? [:])
            self.announce(Set(server.json["capabilities"] as? [String] ?? []))
            self.introduced?(server)
        }
        if type == "my_devices" || type == "my_devices_view" {
            let data = frame["data"] as? [String: Any] ?? [:]
            if data["sig"] != nil {
                self.bind(data)
            }
            self.devices?(type, data)
            return
        }
        if type == "history_fragment" {
            // A long frame comes in pieces: `text` of each, in order, is the frame.
            guard let piece = frame["data"] as? [String: Any], let id = piece["id"] as? String, let text = piece["text"] as? String else {
                return
            }
            self.fragments[id, default: ""] += text
            if (piece["final"] as? Bool) == true, let whole = self.fragments.removeValue(forKey: id)?.data(using: .utf8) {
                self.deliver(whole)
            }
            return
        }
        self.received?(type, frame["data"] ?? frame, frame)
    }

    private func announce(_ capabilities: Set<String>) {
        guard self.isOpen, !self.hasAnnounced else {
            return
        }
        self.hasAnnounced = true
        self.failures = 0
        self.announced?(capabilities)
        // Through another computer it would be said in that one's name.
        if capabilities.contains("my_devices"), self.target?.through == nil, let me = ThisPhone.introduction {
            var frame: [String: Any] = ["action": "my_devices", "me": me]
            if capabilities.contains("device_keys"), let key = DeviceKey.key {
                let nonce = DeviceKey.nonce()
                self.deviceNonce = nonce
                frame["key"] = key
                frame["nonce"] = nonce
            }
            self.send(frame)
        }
    }

    /// The computer's answer to the phone's key: its own, proved over this pairing. The phone proves its own in turn.
    private func bind(_ answer: [String: Any]) {
        guard let nonce = self.deviceNonce, let key = DeviceKey.key, let target = self.target, let row = DeviceCredential(target.token)?.device,
              let theirs = answer["key"] as? String, let asked = answer["nonce"] as? String, let signature = answer["sig"] as? String else {
            return
        }
        self.deviceNonce = nil
        guard DeviceKey.check(theirs, signature, "bind-server", [key, theirs, nonce, asked, row]),
              let mine = DeviceKey.sign("bind-client", key, theirs, nonce, asked, row) else {
            return
        }
        self.send(["action": "my_devices", "bind": mine])
        self.bound?(theirs)
    }

    private func dropped(generation: Int) {
        guard generation == self.generation else {
            return
        }
        let worked = self.isOpen && self.hasAnnounced
        // Another device may have the address by now.
        let waiting = self.awaitingHost
        self.answering = nil
        self.leave()
        if waiting { self.settle() }
        if worked {
            // The socket ended, not necessarily the computer's answers.
            self.retry(after: Self.retry.first)
        } else {
            self.retryLater()
        }
    }

    /// Asks the computer for a sign of life. Until it answers, whatever it
    /// sends gives it the limit again; silent for that long, the socket is
    /// taken for dead.
    ///
    /// A ping waits behind what is being sent, so a file on its way gets the
    /// time a slow upload needs. The system calls bytes sent that it still
    /// holds: only the answer to a ping tells that those before it arrived.
    private func beat(within limit: TimeInterval, uploadingAt slowest: Double, generation: Int) {
        let wait = limit + Double(self.sentBytes - self.arrivedBytes) / slowest
        if self.pongWatchdog == nil || DispatchTime.now() + wait < self.pongDeadline {
            self.pongLimit = wait
            self.armPongWatchdog(after: wait, generation: generation)
        }
        guard !self.awaitsPong, let socket = self.socket else {
            return
        }
        self.awaitsPong = true
        self.sentBeforePing = self.sentBytes
        socket.send(.string("ping")) { [weak self] error in
            guard let self, let error else { return }
            self.queue.async {
                TelegramServerLog.write("ws heartbeat send failed: \(error.localizedDescription)")
                self.dropped(generation: generation)
            }
        }
    }

    private func armPongWatchdog(after limit: TimeInterval, generation: Int) {
        self.pongWatchdog?.cancel()
        let watchdog = DispatchSource.makeTimerSource(queue: self.queue)
        self.pongDeadline = .now() + limit
        watchdog.schedule(deadline: self.pongDeadline)
        watchdog.setEventHandler { [weak self] in
            guard let self, generation == self.generation else {
                return
            }
            TelegramServerLog.write("ws pong timeout; reconnecting")
            self.dropped(generation: generation)
        }
        watchdog.resume()
        self.pongWatchdog = watchdog
    }

    func urlSession(_ session: URLSession, webSocketTask: URLSessionWebSocketTask, didOpenWithProtocol protocol: String?) {
        guard webSocketTask === self.socket else {
            return
        }
        self.hasAnnounced = false
        self.last = self.target?.base
        self.sentBytes = 0
        self.sentBeforePing = 0
        self.arrivedBytes = 0
        let generation = self.generation
        let ping = DispatchSource.makeTimerSource(queue: self.queue)
        ping.schedule(deadline: .now() + Self.heartbeat.interval, repeating: Self.heartbeat.interval)
        ping.setEventHandler { [weak self] in
            guard let self, generation == self.generation else {
                return
            }
            self.beat(within: Self.heartbeat.limit, uploadingAt: Self.heartbeat.slowestUpload, generation: generation)
        }
        ping.resume()
        self.ping = ping
        // Its answer ends the wait for an announcement (`deliver`). A failure
        // to send it also ends `receive`, which reconnects.
        self.awaitsPong = true
        webSocketTask.send(.string("ping")) { _ in }
        if self.target?.expectedHost == nil {
            self.ready()
        }
    }

    private func ready() {
        self.isOpen = true
        self.isWanted = false
        self.connected?(true)
        self.settle()
        let pending = self.pending
        self.pending = []
        for frame in pending {
            self.send(frame)
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        if task === self.socket {
            self.dropped(generation: self.generation)
        }
    }

    /// Sends one frame; before the socket is open it waits for it.
    func send(_ frame: [String: Any]) {
        TelegramServerLog.write("sent \((frame["action"] as? String) ?? "") \((frame["session_id"] as? String) ?? "")")
        guard self.isOpen, let socket = self.socket, let data = try? JSONSerialization.data(withJSONObject: frame), let text = String(data: data, encoding: .utf8) else {
            self.pending.append(frame)
            return
        }
        self.sentBytes += data.count
        let currentGen = self.generation
        socket.send(.string(text)) { [weak self] error in
            guard let self, let error else {
                return
            }
            self.queue.async {
                TelegramServerLog.write("ws send failed: \(error.localizedDescription)")
                self.dropped(generation: currentGen)
            }
        }
    }

    /// Takes back a frame that still waits for the socket.
    func withdraw(_ request: String) {
        self.pending.removeAll(where: { $0["request_id"] as? String == request })
    }

    /// Bytes of a file the computer keeps: `limit` of them from `offset`,
    /// with the file's size and its media type. Nil when the computer does
    /// not give the file.
    func bytes(of path: String, session: String, offset: Int64, limit: Int, completion: @escaping ((data: Data, total: Int64, type: String)?) -> Void) {
        self.reach { [weak self] target in
            self?.bytes(of: path, session: session, offset: offset, limit: limit, at: target, completion: completion) ?? completion(nil)
        }
    }

    private func bytes(of path: String, session: String, offset: Int64, limit: Int, at target: ComputerRoute?, completion: @escaping ((data: Data, total: Int64, type: String)?) -> Void) {
        guard let target, var components = URLComponents(string: target.base + "/api/file-raw") else {
            completion(nil)
            return
        }
        components.queryItems = [URLQueryItem(name: "path", value: path), URLQueryItem(name: "session_id", value: session)]
        // A plus in a query is read as a space.
        components.percentEncodedQuery = components.percentEncodedQuery?.replacingOccurrences(of: "+", with: "%2B")
        guard let url = components.url else {
            completion(nil)
            return
        }
        var request = ComputerReach.request(url, token: target.token, timeout: 30)
        request.setValue("bytes=\(offset)-\(offset + Int64(limit) - 1)", forHTTPHeaderField: "Range")
        let queue = self.queue
        ComputerReach.session.dataTask(with: request) { data, response, _ in
            var found: (data: Data, total: Int64, type: String)?
            if let http = response as? HTTPURLResponse, let data {
                let type = (http.value(forHTTPHeaderField: "Content-Type") ?? "").components(separatedBy: ";")[0].trimmingCharacters(in: .whitespaces).lowercased()
                let total = (http.value(forHTTPHeaderField: "Content-Range") ?? "").split(separator: "/").last.flatMap { Int64($0) }
                switch http.statusCode {
                case 206:
                    if let total {
                        found = (data, total, type)
                    }
                case 200:
                    // The whole file, where a part was asked for.
                    let from = min(Int(offset), data.count)
                    found = (data.subdata(in: from ..< min(data.count, from + limit)), Int64(data.count), type)
                case 416:
                    // Asked from past its end.
                    if let total {
                        found = (Data(), total, type)
                    }
                default:
                    break
                }
            }
            queue.async {
                completion(found)
            }
        }.resume()
    }

    /// Downloads a project file's raw bytes via `/files/raw` (e.g. for native image preview).
    func rawFile(projectId: String, path: String, completion: @escaping (Result<Data, Error>) -> Void) {
        self.reach { target in
            Self.rawFile(projectId: projectId, path: path, at: target, completion: completion)
        }
    }

    private static func rawFile(projectId: String, path: String, at target: ComputerRoute?, completion: @escaping (Result<Data, Error>) -> Void) {
        var components = target.flatMap { URLComponents(string: $0.base + "/files/raw") }
        components?.queryItems = [
            URLQueryItem(name: "project_id", value: projectId),
            URLQueryItem(name: "path", value: path),
        ]
        if let query = components?.percentEncodedQuery {
            components?.percentEncodedQuery = query.replacingOccurrences(of: "+", with: "%2B")
        }
        guard let target, let url = components?.url else {
            DispatchQueue.main.async {
                completion(.failure(NSError(domain: "ComputerConnection", code: -1, userInfo: [NSLocalizedDescriptionKey: Self.unreached])))
            }
            return
        }
        ComputerReach.session.dataTask(with: ComputerReach.request(url, token: target.token, timeout: 30)) { data, response, error in
            if let error {
                DispatchQueue.main.async {
                    completion(.failure(error))
                }
                return
            }
            guard let http = response as? HTTPURLResponse, (200 ..< 300).contains(http.statusCode), let data else {
                let code = (response as? HTTPURLResponse)?.statusCode ?? -3
                DispatchQueue.main.async {
                    completion(.failure(NSError(domain: "ComputerConnection", code: code, userInfo: [NSLocalizedDescriptionKey: "HTTP \(code)"])))
                }
                return
            }
            DispatchQueue.main.async {
                completion(.success(data))
            }
        }.resume()
    }

    private static var unreached: String {
        return AppLanguage.isChinese ? "没有连接到电脑。" : "Not connected to the computer."
    }

    /// A file the computer makes for a call, with the name it gives it; nil with the reason when it makes none.
    func file(_ path: String, timeout: TimeInterval, completion: @escaping (Data?, String) -> Void) {
        self.reach { [weak self] target in
            guard let self, let target, let url = URL(string: target.base + path) else {
                completion(nil, Self.unreached)
                return
            }
            self.file(at: url, token: target.token, timeout: timeout, completion: completion)
        }
    }

    private func file(at url: URL, token: String, timeout: TimeInterval, completion: @escaping (Data?, String) -> Void) {
        let queue = self.queue
        ComputerReach.session.dataTask(with: ComputerReach.request(url, token: token, timeout: timeout)) { data, response, error in
            let http = response as? HTTPURLResponse
            let content = http.map { (200 ..< 300).contains($0.statusCode) } == true ? data : nil
            var said = error?.localizedDescription ?? "HTTP \(http?.statusCode ?? 0)"
            if content != nil {
                let named = (http?.value(forHTTPHeaderField: "Content-Disposition") ?? "").components(separatedBy: "filename*=UTF-8''")
                said = named.count > 1 ? (named[1].components(separatedBy: ";")[0].removingPercentEncoding ?? "").replacingOccurrences(of: "/", with: " ") : ""
            } else if let reply = data.flatMap({ try? JSONSerialization.jsonObject(with: $0) }) as? [String: Any] {
                said = AppLanguage.reason(reply) ?? said
            }
            let answer = said
            queue.async {
                completion(content, answer)
            }
        }.resume()
    }

    /// One of the computer's HTTP calls; `body` makes it a POST, unless `method` says otherwise.
    func http(_ path: String, body: [String: Any]? = nil, method: String? = nil, timeout: TimeInterval = 20, completion: @escaping (Any?) -> Void) {
        self.reach { [weak self] target in
            self?.http(path, body: body, method: method, timeout: timeout, at: target, completion: completion) ?? completion(nil)
        }
    }

    private func http(_ path: String, body: [String: Any]?, method: String?, timeout: TimeInterval, at target: ComputerRoute?, completion: @escaping (Any?) -> Void) {
        guard let target, let url = URL(string: target.base + path) else {
            completion(nil)
            return
        }
        var request = ComputerReach.request(url, token: target.token, timeout: timeout)
        if let body {
            request.httpMethod = "POST"
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try? JSONSerialization.data(withJSONObject: body)
        }
        if let method {
            request.httpMethod = method
        }
        let queue = self.queue
        ComputerReach.session.dataTask(with: request) { data, response, error in
            if let http = response as? HTTPURLResponse, !(200 ..< 300).contains(http.statusCode) {
                TelegramServerLog.write("http \(http.statusCode) \(path)")
            } else if let error {
                TelegramServerLog.write("http error \(path): \(error.localizedDescription)")
            }
            let value = data.flatMap { try? JSONSerialization.jsonObject(with: $0) }
            queue.async {
                completion(value)
            }
        }.resume()
    }
}
