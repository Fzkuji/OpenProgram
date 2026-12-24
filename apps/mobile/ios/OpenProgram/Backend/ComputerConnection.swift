import Combine
import Foundation

/// The phone's connection to the paired computer: OpenProgram's one WebSocket
/// (`{"action": …}` out, `{"type": …, "data": …}` in) and its few HTTP calls,
/// both under the device credential. It follows `ComputerStore`: another
/// computer or another address and it connects there; a dropped socket is
/// opened again.
final class ComputerConnection: NSObject, URLSessionWebSocketDelegate {
    struct Target: Equatable, Sendable {
        let computer: Computer
        let origin: String
        let token: String
    }

    /// A frame the computer sent: its `type` and `data`.
    var received: ((String, Any, [String: Any]) -> Void)?
    /// The socket opened (true) or the phone has no computer to talk to (false).
    var connected: ((Bool) -> Void)?
    /// What the Worker says it can do (`worker_capabilities`), once per
    /// connection and before it answers anything; empty when it says nothing.
    var announced: ((Set<String>) -> Void)?
    private(set) var target: Target?
    /// Where the computer answered last, while a socket to another address of
    /// it is open and kept. The next socket goes there.
    private var nextTarget: Target?

    private let queue: DispatchQueue
    private lazy var session = URLSession(configuration: ComputerStore.session.configuration, delegate: self, delegateQueue: {
        let operations = OperationQueue()
        operations.underlyingQueue = self.queue
        operations.maxConcurrentOperationCount = 1
        return operations
    }())
    private var fixedComputer = false
    private var socket: URLSessionWebSocketTask?
    private var isOpen = false
    private var hasAnnounced = false
    private var pending: [[String: Any]] = []
    private var observers = Set<AnyCancellable>()
    private var generation = 0
    private var reconnectAttempt = 0
    private var ping: DispatchSourceTimer?
    private var pongWatchdog: DispatchSourceTimer?
    /// How often the connection is tried, how long an answer may take, and
    /// the slowest upload one is waited for behind, in bytes a second.
    struct Heartbeat {
        var interval: TimeInterval = 15
        var limit: TimeInterval = 10
        /// The limit once the computer answered at another address.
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
    /// Bytes sent on this socket, as many of them as went before the last
    /// ping, and as many as are known to have arrived: those before a ping
    /// that was answered.
    private var sentBytes = 0
    private var sentBeforePing = 0
    private var arrivedBytes = 0
    private var lastFrameAt: TimeInterval = 0
    private var fragments: [String: String] = [:]

    init(queue: DispatchQueue) {
        self.queue = queue
        super.init()
    }

    func start() {
        DispatchQueue.main.async {
            let store = ComputerStore.shared
            store.$address.combineLatest(store.$currentID)
                .sink { [weak self] address, id in
                    var target: Target?
                    if let computer = store.computers.first(where: { $0.id == id }) {
                        if computer.id == Computer.demoID {
                            target = Target(computer: computer, origin: "demo://local", token: "demo")
                        } else if let token = store.credential(for: computer.id) {
                            let knownAddress = address.flatMap { computer.addresses.contains($0) ? $0 : nil }
                            if let origin = knownAddress ?? ComputerStore.ordered(computer.addresses).first {
                                target = Target(computer: computer, origin: origin, token: token)
                            }
                        }
                    }
                    self?.queue.async {
                        self?.connect(to: target)
                    }
                }
                .store(in: &self.observers)
            store.connect()
        }
    }

    func start(target: Target) {
        self.fixedComputer = true
        self.connect(to: target)
    }

    func stop() {
        self.pending.removeAll()
        self.connect(to: nil)
        self.session.invalidateAndCancel()
    }

    private func connect(to target: Target?) {
        self.nextTarget = nil
        if target == self.target && self.socket != nil {
            return
        }
        // Keep an already-open socket to the same computer unless upgrading
        // from a remote URL to a local-network address.
        if let current = self.target, let next = target,
           current.computer.id == next.computer.id, current.token == next.token,
           self.socket != nil, self.isOpen,
           !(!ComputerStore.isLocal(current.origin) && ComputerStore.isLocal(next.origin)) {
            self.nextTarget = next
            // Another address answers now, as after leaving the local network:
            // the open socket has a short time to show that it still works.
            let slowest = ComputerStore.isLocal(current.origin) ? Self.heartbeat.slowestLocalUpload : Self.heartbeat.slowestUpload
            self.beat(within: Self.heartbeat.addressChangeLimit, uploadingAt: slowest, generation: self.generation)
            return
        }
        let previous = self.target
        self.target = target
        if previous?.computer.id != target?.computer.id {
            self.pending.removeAll()
            if let previous, let target, previous.computer.id != Computer.demoID, target.computer.id != Computer.demoID, !self.isOpen {
                // `open` reports the end of an open socket only, and what
                // waited for the previous computer has to end here too.
                self.connected?(false)
            }
        }
        self.open()
    }

    private func open() {
        self.generation += 1
        if let next = self.nextTarget {
            self.target = next
            self.nextTarget = nil
        }
        self.socket?.cancel(with: .goingAway, reason: nil)
        self.socket = nil
        self.ping?.cancel()
        self.ping = nil
        self.pongWatchdog?.cancel()
        self.pongWatchdog = nil
        self.close()
        self.fragments = [:]
        if self.target?.computer.id == Computer.demoID {
            self.connected?(false)
            return
        }
        guard let target = self.target, var components = URLComponents(string: target.origin) else {
            self.connected?(false)
            return
        }
        components.scheme = components.scheme == "https" ? "wss" : "ws"
        components.path = "/ws"
        guard let wsURL = components.url else {
            self.connected?(false)
            return
        }
        var request = URLRequest(url: wsURL, timeoutInterval: ComputerStore.isLocal(target.origin) ? 5 : 15)
        request.setValue("Bearer \(target.token)", forHTTPHeaderField: "Authorization")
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
                self.lastFrameAt = Date().timeIntervalSince1970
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
        if type == "pong" {
            self.awaitsPong = false
            self.arrivedBytes = self.sentBeforePing
            // A Worker reads frames only after it has announced itself, so a
            // pong with nothing before it is from one that announces nothing.
            self.announce([])
            return
        }
        if type == "worker_capabilities" {
            self.announce(Set((frame["server"] as? [String: Any])?["capabilities"] as? [String] ?? []))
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
        self.announced?(capabilities)
    }

    /// The socket that was open is not: what was sent on it and not
    /// answered will not be.
    private func close() {
        if self.isOpen {
            self.isOpen = false
            self.connected?(false)
        }
    }

    private func dropped(generation: Int) {
        guard generation == self.generation else {
            return
        }
        self.generation += 1
        let nextGeneration = self.generation
        self.ping?.cancel()
        self.ping = nil
        self.pongWatchdog?.cancel()
        self.pongWatchdog = nil
        self.close()
        self.socket?.cancel(with: .goingAway, reason: nil)
        self.socket = nil
        let baseDelay = min(15.0, 0.5 * pow(2.0, Double(min(5, self.reconnectAttempt))))
        let jitter = Double.random(in: 0.8...1.2)
        let delay = max(0.3, baseDelay * jitter)
        self.reconnectAttempt += 1
        self.queue.asyncAfter(deadline: .now() + delay) { [weak self] in
            guard let self, nextGeneration == self.generation else {
                return
            }
            self.open()
            guard !self.fixedComputer else { return }
            DispatchQueue.main.async {
                // The address may be the one that stopped answering.
                ComputerStore.shared.connect()
            }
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
        if self.pongWatchdog == nil || limit < Self.heartbeat.limit {
            let onTheirWay = Double(self.sentBytes - self.arrivedBytes)
            self.pongLimit = limit + onTheirWay / slowest
            self.armPongWatchdog(after: self.pongLimit, generation: generation)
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
        watchdog.schedule(deadline: .now() + limit)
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
        self.isOpen = true
        self.hasAnnounced = false
        self.reconnectAttempt = 0
        self.lastFrameAt = Date().timeIntervalSince1970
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
        self.connected?(true)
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

    /// The address the computer answered on last, for its HTTP calls.
    private var answering: Target? {
        return self.nextTarget ?? self.target
    }

    /// Bytes of a file the computer keeps: `limit` of them from `offset`,
    /// with the file's size and its media type. Nil when the computer does
    /// not give the file.
    func bytes(of path: String, session: String, offset: Int64, limit: Int, completion: @escaping ((data: Data, total: Int64, type: String)?) -> Void) {
        guard let target = self.answering, var components = URLComponents(string: target.origin + "/api/file-raw") else {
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
        var request = URLRequest(url: url, timeoutInterval: 30)
        request.setValue("Bearer \(target.token)", forHTTPHeaderField: "Authorization")
        request.setValue("bytes=\(offset)-\(offset + Int64(limit) - 1)", forHTTPHeaderField: "Range")
        let queue = self.queue
        ComputerStore.session.dataTask(with: request) { data, response, _ in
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
        guard let target = self.answering, var components = URLComponents(string: target.origin + "/files/raw") else {
            DispatchQueue.main.async {
                completion(.failure(NSError(domain: "ComputerConnection", code: -1, userInfo: [NSLocalizedDescriptionKey: "Not connected"])))
            }
            return
        }
        components.queryItems = [
            URLQueryItem(name: "project_id", value: projectId),
            URLQueryItem(name: "path", value: path),
        ]
        components.percentEncodedQuery = components.percentEncodedQuery?.replacingOccurrences(of: "+", with: "%2B")
        guard let url = components.url else {
            DispatchQueue.main.async {
                completion(.failure(NSError(domain: "ComputerConnection", code: -2, userInfo: [NSLocalizedDescriptionKey: "Invalid URL"])))
            }
            return
        }
        var request = URLRequest(url: url, timeoutInterval: 30)
        request.setValue("Bearer \(target.token)", forHTTPHeaderField: "Authorization")
        ComputerStore.session.dataTask(with: request) { data, response, error in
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

    /// A file the computer makes for a call, with the name it gives it; nil with the reason when it makes none.
    func file(_ path: String, timeout: TimeInterval, completion: @escaping (Data?, String) -> Void) {
        let zh = Locale.preferredLanguages.first?.hasPrefix("zh") == true
        guard let target = self.answering, let url = URL(string: target.origin + path) else {
            completion(nil, zh ? "没有连接到电脑。" : "Not connected to the computer.")
            return
        }
        var request = URLRequest(url: url, timeoutInterval: timeout)
        request.setValue("Bearer \(target.token)", forHTTPHeaderField: "Authorization")
        let queue = self.queue
        ComputerStore.session.dataTask(with: request) { data, response, error in
            let http = response as? HTTPURLResponse
            let content = http.map { (200 ..< 300).contains($0.statusCode) } == true ? data : nil
            var said = error?.localizedDescription ?? "HTTP \(http?.statusCode ?? 0)"
            if content != nil {
                let named = (http?.value(forHTTPHeaderField: "Content-Disposition") ?? "").components(separatedBy: "filename*=UTF-8''")
                said = named.count > 1 ? (named[1].components(separatedBy: ";")[0].removingPercentEncoding ?? "").replacingOccurrences(of: "/", with: " ") : ""
            } else if let reply = data.flatMap({ try? JSONSerialization.jsonObject(with: $0) }) as? [String: Any] {
                said = (zh ? reply["message_zh"] as? String : nil) ?? reply["error"] as? String ?? reply["detail"] as? String ?? said
            }
            let answer = said
            queue.async {
                completion(content, answer)
            }
        }.resume()
    }

    /// One of the computer's HTTP calls; `body` makes it a POST, unless `method` says otherwise.
    func http(_ path: String, body: [String: Any]? = nil, method: String? = nil, timeout: TimeInterval = 20, completion: @escaping (Any?) -> Void) {
        guard let target = self.answering, let url = URL(string: target.origin + path) else {
            completion(nil)
            return
        }
        var request = URLRequest(url: url, timeoutInterval: timeout)
        request.setValue("Bearer \(target.token)", forHTTPHeaderField: "Authorization")
        if let body {
            request.httpMethod = "POST"
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try? JSONSerialization.data(withJSONObject: body)
        }
        if let method {
            request.httpMethod = method
        }
        let queue = self.queue
        ComputerStore.session.dataTask(with: request) { data, response, error in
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
