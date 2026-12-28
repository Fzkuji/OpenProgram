import CryptoKit
import Foundation

/// One way to a computer: the address its paths go behind (an origin, or
/// `<origin>/via/<machine>` of a computer it is linked to) and the credential
/// sent there.
struct ComputerRoute: Equatable {
    let base: String
    let token: String
    /// The phone's computer it goes through; nil for a direct way.
    let through: String?
    /// Where the computer that gave the credential answers: `base`, or the
    /// part of it before the passage.
    let origin: String
    /// A passage's destination, as named by the last list of machines.
    let expectedHost: String?
    /// That computer has proved before that it is the one: it is never sent
    /// the credential without a proof again.
    var proves = false
    /// It has proved its device key too: it is asked at which address it answers, so none that only passes the
    /// question on is taken for it.
    var isBound = false

    init(base: String, token: String, through: String?, origin: String? = nil, expectedHost: String? = nil, proves: Bool = false, isBound: Bool = false) {
        self.base = base
        self.token = token
        self.through = through
        self.origin = origin ?? base
        self.expectedHost = expectedHost
        self.proves = proves
        self.isBound = isBound
    }

    /// Whether it is the same way, whatever is known of the computer.
    static func == (a: ComputerRoute, b: ComputerRoute) -> Bool {
        return a.base == b.base && a.token == b.token && a.through == b.through && a.expectedHost == b.expectedHost
    }

    /// The lower, the better: the local network, any other direct way, a
    /// passage through another computer.
    var rank: Int {
        return self.through != nil ? 2 : ComputerReach.isLocal(self.base) ? 0 : 1
    }
}

/// The credential a computer gave the phone: `opd1.<device id>.<secret>`.
/// The computer keeps the hash of the secret alone, and with it proves to the
/// phone that it is the one that gave it
/// (docs: reference/design/ui/remote-web-access).
struct DeviceCredential {
    let device: String
    private let key: SymmetricKey

    init?(_ token: String) {
        let parts = token.split(separator: ".", omittingEmptySubsequences: false)
        guard parts.count == 3, parts[0] == "opd1", !parts[1].isEmpty, !parts[2].isEmpty else {
            return nil
        }
        self.device = String(parts[1])
        self.key = SymmetricKey(data: SHA256.hash(data: Data(parts[2].utf8)))
    }

    /// Whether `proof` answers `nonce`, asked `at` this address if one was named, and says that this phone is `state` there.
    func isProof(_ proof: String, of state: String, for nonce: Data, at address: String?) -> Bool {
        guard let code = Self.data(proof) else {
            return false
        }
        let message = Data("openprogram-device-challenge-v1\0".utf8) + nonce + Data("\0\(state)\(address.map { "\0" + $0 } ?? "")".utf8)
        return HMAC<SHA256>.isValidAuthenticationCode(code, authenticating: message, using: self.key)
    }

    static func text(_ data: Data) -> String {
        return data.base64EncodedString().replacingOccurrences(of: "+", with: "-").replacingOccurrences(of: "/", with: "_").replacingOccurrences(of: "=", with: "")
    }

    static func data(_ text: String) -> Data? {
        let plain = text.replacingOccurrences(of: "-", with: "+").replacingOccurrences(of: "_", with: "/")
        return Data(base64Encoded: plain + String(repeating: "=", count: (4 - plain.count % 4) % 4))
    }
}

/// Finds the way a computer answers on now. The credential goes to no address
/// before the computer has proved there that it is the one that gave it. One
/// whose OpenProgram is too old to prove it is asked with the credential.
enum ComputerReach {
    enum Found {
        case answered(ComputerRoute)
        /// The computer proved itself and says it does not accept the phone any more.
        /// A separately authorized passage may still answer.
        case revoked(passage: ComputerRoute?)
        /// Something answers that is not proved to be the computer and does
        /// not accept the phone: another device at its address, or the
        /// computer with an OpenProgram too old to prove itself.
        case unproven
        case none
    }

    /// How long one address is waited for, and how long a better way is once
    /// a worse one has answered.
    struct Limits {
        var local: TimeInterval = 3
        var remote: TimeInterval = 10
        var betterDirect = 0.3
        var betterThanPassage = 1.5
    }

    static var limits = Limits()

    static let session: URLSession = {
        let config = URLSessionConfiguration.default
        config.httpCookieAcceptPolicy = .never
        config.httpShouldSetCookies = false
        config.requestCachePolicy = .reloadIgnoringLocalCacheData
        return URLSession(configuration: config)
    }()

    /// A request with the credential for a computer, which names the language
    /// its sentences are read in.
    static func request(_ url: URL, token: String, timeout: TimeInterval) -> URLRequest {
        var request = URLRequest(url: url, timeoutInterval: timeout)
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        request.setValue(AppLanguage.name, forHTTPHeaderField: "Accept-Language")
        return request
    }

    private enum Answer {
        case accepted, revoked, unproven, none
        /// The time for a better way is over.
        case late
    }

    /// Asks every address at once. The best kind of way wins as it answers;
    /// after another it has a moment to, so an address that does not answer
    /// (home Wi-Fi while out) costs nothing. The address that answered `last`
    /// is told at once, and the search for a better one goes on.
    static func find(_ routes: [ComputerRoute], last: String?, usual: @escaping (ComputerRoute) -> Void) async -> Found {
        let best = routes.map(\.rank).min() ?? 0
        return await withTaskGroup(of: (ComputerRoute?, Answer).self) { group in
            for route in routes {
                group.addTask { await self.ask(route) }
            }
            var held: ComputerRoute?
            var isRevoked = false
            var isUnproven = false
            search: while let (route, answer) = await group.next() {
                switch answer {
                case .accepted:
                    guard let route else {
                        continue
                    }
                    if route.rank == best {
                        group.cancelAll()
                        return .answered(route)
                    }
                    if route.base == last {
                        usual(route)
                    }
                    if held == nil {
                        let wait = route.through == nil ? self.limits.betterDirect : self.limits.betterThanPassage
                        group.addTask {
                            try? await Task.sleep(nanoseconds: UInt64(wait * 1_000_000_000))
                            return (nil, .late)
                        }
                    }
                    if held.map({ route.rank < $0.rank }) ?? true {
                        held = route
                    }
                case .revoked:
                    // Through another computer it is that one's credential.
                    isRevoked = isRevoked || route?.through == nil
                case .unproven:
                    isUnproven = isUnproven || route?.through == nil
                case .late:
                    group.cancelAll()
                    break search
                case .none:
                    break
                }
            }
            if isRevoked && (held == nil || held?.through != nil) {
                return .revoked(passage: held)
            }
            return held.map { .answered($0) } ?? (isUnproven ? .unproven : .none)
        }
    }

    private static func ask(_ route: ComputerRoute) async -> (ComputerRoute?, Answer) {
        let limit = self.isLocal(route.origin) ? self.limits.local : self.limits.remote
        var proven = route
        switch await self.prove(route, within: limit) {
        case .paired:
            proven.proves = true
            if route.through == nil {
                return (proven, .accepted)
            }
            // The computer the passage goes through is there. Is the other one?
        case .older:
            break
        case .revoked:
            return (route, .revoked)
        case .unproven:
            return (route, .unproven)
        case .none:
            return (route, .none)
        }
        guard let url = URL(string: route.base + "/api/auth/session") else {
            return (route, .none)
        }
        let request = self.request(url, token: route.token, timeout: limit)
        guard let (_, response) = try? await self.session.data(for: request),
              let status = (response as? HTTPURLResponse)?.statusCode else {
            return (route, .none)
        }
        return (proven, status == 204 ? .accepted : status == 401 ? .unproven : .none)
    }

    /// Has the computer forget `devices` of the phone; the credential of
    /// `routes` is one it still accepts. False: it did not answer, or did not
    /// prove that it is the one, and still has them.
    static func revoke(_ devices: [String], at routes: [ComputerRoute]) async -> Bool {
        switch await self.find(routes.filter { $0.through == nil }, last: nil, usual: { _ in }) {
        case let .answered(route):
            var done = true
            for device in devices {
                guard let url = URL(string: route.base + "/api/auth/devices/" + device) else {
                    return false
                }
                var request = self.request(url, token: route.token, timeout: self.limits.remote)
                request.httpMethod = "DELETE"
                let status = ((try? await self.session.data(for: request))?.1 as? HTTPURLResponse)?.statusCode
                done = done && (status == 204 || status == 404)
            }
            return done
        case .revoked:
            return true
        case .unproven, .none:
            return false
        }
    }

    /// What a computer of the person's list that has not met the phone says to it.
    enum Joined {
        /// It gave the phone a credential, at this address.
        case joined(answer: [String: Any], at: String)
        /// The phone is not in the list there: the computer has left it and has a new key, or shows that the phone was
        /// removed.
        case notInList(isRemoved: Bool)
        /// The phone was away for too long: a person pairs it again.
        case pairAgain
        case none
    }

    /// Asks the computer whose card this is for a credential: at each address first it proves its key, then the phone
    /// its own, with the facts that show that it is in the list (docs: reference/design/integrations/remote-openprogram).
    static func join(_ card: DeviceCard, own: DeviceEnvelope, facts: [DeviceEnvelope]) async -> Joined {
        guard let key = DeviceKey.key else {
            return .none
        }
        for address in card.ways.filter({ $0.hasPrefix("https:") }) + card.ways.filter({ !$0.hasPrefix("https:") }) {
            let nonce = DeviceKey.nonce()
            guard let (status, hello) = await self.post(address + "/api/auth/hello", ["v": 1, "key": key, "nonce": nonce, "at": address],
                                                          within: self.isLocal(address) ? self.limits.local : self.limits.remote), status == 200 else {
                continue
            }
            // The key it had signs that it was given up; nobody else can say so.
            if (hello["given_up"] as? [[String: Any]] ?? []).contains(where: { old in
                old["key"] as? String == card.key && DeviceKey.check(card.key, old["sig"] as? String ?? "", "given-up", [card.key])
            }) {
                return .notInList(isRemoved: false)
            }
            guard hello["key"] as? String == card.key, let theirs = hello["nonce"] as? String, let signature = hello["sig"] as? String,
                  DeviceKey.check(card.key, signature, "hello", [key, card.key, nonce, theirs, address]),
                  let mine = DeviceKey.sign("join", key, card.key, nonce, theirs, address),
                  let (answered, answer) = await self.post(address + "/api/auth/join", [
                      "v": 1, "key": key, "nonce": theirs, "sig": mine, "card": own.json, "facts": facts.map(\.json),
                  ], within: self.limits.remote) else {
                continue
            }
            switch (answered, (answer["detail"] ?? answer["error"]) as? String) {
            case (200, _) where answer["token"] is String && answer["device_id"] is String:
                return .joined(answer: answer, at: address)
            case (403, "not_in_list"):
                return .notInList(isRemoved: (answer["facts"] as? [Any])?.isEmpty == false)
            case (403, "pair_again"):
                return .pairAgain
            default:
                continue
            }
        }
        return .none
    }

    private static func post(_ address: String, _ body: [String: Any], within limit: TimeInterval) async -> (Int, [String: Any])? {
        guard let url = URL(string: address), let data = try? JSONSerialization.data(withJSONObject: body) else {
            return nil
        }
        var request = URLRequest(url: url, timeoutInterval: limit)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = data
        // What another address answers after a redirect is not this one's.
        guard let (answer, response) = try? await self.session.data(for: request), let http = response as? HTTPURLResponse, http.url == url else {
            return nil
        }
        return (http.statusCode, (try? JSONSerialization.jsonObject(with: answer)) as? [String: Any] ?? [:])
    }

    private enum Proof {
        case paired, revoked, unproven, none
        /// Its OpenProgram does not know the question.
        case older
    }

    /// Has what answers at the address prove that it gave the phone its
    /// credential, without sending it that.
    private static func prove(_ route: ComputerRoute, within limit: TimeInterval) async -> Proof {
        guard let credential = DeviceCredential(route.token) else {
            return .older
        }
        let nonce = SymmetricKey(size: .bits256).withUnsafeBytes { Data($0) }
        // Nobody else sits at a loopback address, the end of a tunnel or a simulator's own computer.
        let address = route.isBound && !self.isLoopback(route.origin) ? route.origin : nil
        let at = address?.addingPercentEncoding(withAllowedCharacters: .alphanumerics).map { "&at=" + $0 } ?? ""
        guard let url = URL(string: route.origin + "/api/auth/challenge?nonce=\(DeviceCredential.text(nonce))&device=\(credential.device)\(at)") else {
            return .none
        }
        // What another address answers after a redirect proves nothing of this one.
        guard let (data, response) = try? await self.session.data(for: URLRequest(url: url, timeoutInterval: limit)),
              let http = response as? HTTPURLResponse, http.url == url else {
            return .none
        }
        switch http.statusCode {
        case 200:
            guard let answer = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
                  let state = answer["device"] as? String, let proof = answer["proof"] as? String,
                  credential.isProof(proof, of: state, for: nonce, at: address) else {
                return .unproven
            }
            return state == "paired" ? .paired : .revoked
        case 400:
            return route.proves ? .unproven : .older
        case 401:
            return .unproven
        default:
            return .none
        }
    }

    /// Local addresses first (RFC1918 IPv4, localhost, .local, IPv6 link-local), before public ones.
    static func ordered(_ addresses: [String]) -> [String] {
        return addresses.filter(self.isLocal) + addresses.filter { !self.isLocal($0) }
    }

    private static func isLoopback(_ address: String) -> Bool {
        let host = URL(string: address)?.host?.lowercased() ?? ""
        return ["127.0.0.1", "::1", "[::1]"].contains(host) || host == "localhost" && !self.localhostIsRemote
    }

    /// Whether others on the network can read what goes to the address: over http, and neither to this device nor
    /// over the tailnet, which encrypts the way.
    static func isPlain(_ address: String) -> Bool {
        guard let url = URL(string: address), url.scheme?.lowercased() == "http", !self.isLoopback(address) else {
            return false
        }
        let parts = (url.host ?? "").split(separator: ".").map { Int($0) ?? -1 }
        return !(parts.count == 4 && parts[0] == 100 && (64 ... 127).contains(parts[1]))
    }

    static func isLocal(_ address: String) -> Bool {
        guard let hostRaw = URL(string: address)?.host?.lowercased() else { return false }
        let host = hostRaw.hasPrefix("[") && hostRaw.hasSuffix("]")
            ? String(hostRaw.dropFirst().dropLast())
            : hostRaw
        if host == "localhost" || host == "::1" || host == "127.0.0.1" || host.hasSuffix(".local") {
            return !self.localhostIsRemote || host != "localhost"
        }
        if host.hasPrefix("fe80:") || host.hasPrefix("fc") || host.hasPrefix("fd") {
            return true
        }
        if address.hasPrefix("http://") {
            // Global unicast IPv6 literal (`http://[2409:...]` / `http://[2606:...]`) is a WAN direct P2P route, not LAN.
            if host.contains(":") {
                return false
            }
            return host.hasPrefix("10.")
                || host.hasPrefix("192.168.")
                || host.hasPrefix("169.254.")
                || Self.isRFC172LAN(host)
        }
        return false
    }

    /// Where every address is of one machine, a test tells a remote one by this name.
    static var localhostIsRemote = false

    private static func isRFC172LAN(_ host: String) -> Bool {
        let parts = host.split(separator: ".")
        guard parts.count == 4, parts[0] == "172", let second = Int(parts[1]) else { return false }
        return (16...31).contains(second)
    }
}
