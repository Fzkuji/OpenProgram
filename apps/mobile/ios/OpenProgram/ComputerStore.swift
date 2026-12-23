import Foundation
import Network
import Security
import UIKit

/// A computer this phone is paired with. The credential is not here: it lives in the Keychain.
struct Computer: Codable, Identifiable, Equatable, Sendable {
    static let demoID = "demo"

    /// The device id the computer gave this phone when it paired.
    let id: String
    var name: String
    /// Every address the pairing link named, as origins (`http://10.0.0.5:18100`, `https://x.ts.net`).
    var addresses: [String]

    var profileLabel: String? {
        guard id != Computer.demoID else { return nil }
        if name.hasSuffix(")"), let open = name.range(of: " (", options: .backwards) {
            let inner = String(name[open.upperBound ..< name.index(before: name.endIndex)]).trimmingCharacters(in: .whitespaces)
            if !inner.isEmpty {
                return inner.lowercased() == "dev" ? "Dev" : inner
            }
        }
        let sanitizedHost = Self.sanitizeDNSLabel(name)
        for origin in addresses {
            guard let url = URL(string: origin) else { continue }
            if let host = url.host?.lowercased() {
                let firstLabel = String(host.split(separator: ".", maxSplits: 1).first ?? "")
                if firstLabel == "openprogram-dev" || firstLabel.hasPrefix("openprogram-dev-") {
                    return "Dev"
                }
                if firstLabel.hasPrefix("openprogram-"), !sanitizedHost.isEmpty {
                    let rest = String(firstLabel.dropFirst("openprogram-".count))
                    let suffix = "-" + sanitizedHost
                    if rest.hasSuffix(suffix) {
                        let prefix = String(rest.dropLast(suffix.count))
                        if !prefix.isEmpty {
                            return prefix.lowercased() == "dev" ? "Dev" : prefix
                        }
                    }
                }
            }
            if url.port == 18200 {
                return "Dev"
            }
        }
        return nil
    }

    var displayName: String {
        guard id != Computer.demoID else { return name }
        if let profile = profileLabel,
           !name.hasSuffix("(\(profile))"),
           !name.lowercased().hasSuffix("(\(profile.lowercased()))") {
            return "\(name) (\(profile))"
        }
        return name
    }

    var appLabel: String {
        guard id != Computer.demoID else { return "OpenProgram Demo" }
        if let profile = profileLabel {
            return profile.lowercased() == "dev" ? "OpenProgram Dev" : "OpenProgram (\(profile))"
        }
        return "OpenProgram"
    }

    private static func sanitizeDNSLabel(_ raw: String) -> String {
        var result = ""
        var prevDash = false
        for scalar in raw.lowercased().unicodeScalars {
            let isAlnum = (scalar.value >= 97 && scalar.value <= 122) || (scalar.value >= 48 && scalar.value <= 57)
            if isAlnum {
                result.unicodeScalars.append(scalar)
                prevDash = false
            } else if !prevDash {
                result.append("-")
                prevDash = true
            }
        }
        return result.trimmingCharacters(in: CharacterSet(charactersIn: "-"))
    }
}

enum PairingError: LocalizedError {
    case notALink, unreachable, refused

    var errorDescription: String? {
        switch self {
        case .notALink:
            return String(localized: "This is not an OpenProgram pairing code. On the computer open Settings → Devices → Add device.")
        case .unreachable:
            return String(localized: "Can't reach the computer. Check that both devices are on the same Wi-Fi and port 18100 isn't blocked by Windows Firewall, or enable Anywhere on the computer.")
        case .refused:
            return String(localized: "This code has expired or was already used. Show a new one on the computer.")
        }
    }
}

/// The paired computers, the one in use, and the address it answers on.
///
/// Addresses are tried local network first. A network failure only moves
/// on to the next address; only a 401 from a computer that answered means
/// this phone was revoked (docs: reference/design/distribution/mobile-app).
@MainActor
final class ComputerStore: ObservableObject {
    static let shared = ComputerStore()

    @Published private(set) var computers: [Computer] = []
    @Published private(set) var currentID: String?
    /// The origin the current computer answered on, or nil while none has.
    @Published private(set) var address: String?

    var current: Computer? { computers.first { $0.id == currentID } }

    private let defaults = UserDefaults.standard
    private let monitor = NWPathMonitor()
    private var probing: Task<Void, Never>?

    private init() {
        if let data = defaults.data(forKey: "computers.v1"),
           let saved = try? JSONDecoder().decode([Computer].self, from: data) {
            computers = saved
        }
        currentID = defaults.string(forKey: "current.v1") ?? computers.first?.id
        address = currentID.flatMap { defaults.string(forKey: "address.v1." + $0) }
        monitor.pathUpdateHandler = { [weak self] _ in
            Task { @MainActor in self?.connect() }
        }
        monitor.start(queue: .global(qos: .utility))
        // The network may have changed while the app was suspended.
        NotificationCenter.default.addObserver(forName: UIApplication.willEnterForegroundNotification, object: nil, queue: .main) { [weak self] _ in
            Task { @MainActor in self?.connect() }
        }
    }

    // MARK: Pairing

    /// Pair with the computer a pairing link names: `<origin>/#pair=<code>&via=<origin>…`.
    func pair(link: String) async throws {
        let (addresses, code) = try Self.parse(link: link)
        var candidates = Self.ordered(addresses)
        if addresses.count > 1, let reachable = await Self.probeReachable(addresses) {
            candidates = [reachable] + candidates.filter { $0 != reachable }
        }
        var lastError: Error = PairingError.unreachable
        for (index, origin) in candidates.enumerated() {
            let hasFallback = index < candidates.count - 1
            let timeout: TimeInterval = (hasFallback && Self.isLocal(origin)) ? 6 : 15
            do {
                let paired = try await Self.redeem(code: code, at: origin, timeout: timeout)
                let computer = Computer(id: paired.deviceID, name: paired.name, addresses: addresses)
                Keychain.set(paired.token, for: computer.id)
                computers.removeAll { $0.id == computer.id }
                computers.append(computer)
                select(computer.id)
                return
            } catch PairingError.refused {
                throw PairingError.refused
            } catch {
                lastError = error
            }
        }
        throw lastError
    }

    /// Probes every pairing route in parallel with a short timeout and picks the first reachable one (preferring LAN if it answers within 300ms).
    private static func probeReachable(_ addresses: [String]) async -> String? {
        return await withTaskGroup(of: String?.self) { group in
            for origin in addresses {
                group.addTask {
                    guard let url = URL(string: origin + "/api/auth/session") else { return nil }
                    var request = URLRequest(url: url, timeoutInterval: 4)
                    request.httpMethod = "GET"
                    guard let (_, response) = try? await session.data(for: request),
                          let http = response as? HTTPURLResponse,
                          http.statusCode == 200 || http.statusCode == 401 else {
                        return nil
                    }
                    return origin
                }
            }
            var remote: String?
            while let hit = await group.next() {
                guard let hit else { continue }
                if hit.isEmpty {
                    group.cancelAll()
                    return remote
                }
                if isLocal(hit) {
                    group.cancelAll()
                    return hit
                }
                if remote == nil {
                    remote = hit
                    group.addTask {
                        try? await Task.sleep(nanoseconds: 300_000_000)
                        return ""
                    }
                }
            }
            return remote
        }
    }

    nonisolated static func parse(link: String) throws -> (addresses: [String], code: String) {
        guard var url = URL(string: link.trimmingCharacters(in: .whitespacesAndNewlines)) else {
            throw PairingError.notALink
        }
        // Unwrap exactly once. Never use the download site as a redemption endpoint.
        if url.host?.lowercased() == "openprogram.io", url.path == "/pair.html" {
            guard url.scheme == "https", url.port == nil, url.user == nil, url.password == nil,
                  let fragment = URLComponents(url: url, resolvingAgainstBaseURL: false)?.percentEncodedFragment,
                  fragment.hasPrefix("link="),
                  let raw = String(fragment.dropFirst(5)).removingPercentEncoding,
                  let direct = URL(string: raw) else { throw PairingError.notALink }
            url = direct
        }
        guard let first = origin(of: url),
              let fragment = URLComponents(url: url, resolvingAgainstBaseURL: false)?.percentEncodedFragment
        else { throw PairingError.notALink }
        let fields = fragment.split(separator: "&")
        guard let pair = fields.first(where: { $0.hasPrefix("pair=") }),
              let code = String(pair.dropFirst(5)).removingPercentEncoding, !code.isEmpty else {
            throw PairingError.notALink
        }
        var addresses = [first]
        for via in fields where via.hasPrefix("via=") {
            if let value = String(via.dropFirst(4)).removingPercentEncoding,
               let url = URL(string: value), let extra = origin(of: url), !addresses.contains(extra) {
                addresses.append(extra)
            }
        }
        return (addresses, code)
    }

    nonisolated private static func origin(of url: URL) -> String? {
        guard let scheme = url.scheme?.lowercased(), scheme == "http" || scheme == "https",
              url.user == nil, url.password == nil,
              let host = url.host, !host.isEmpty, host.lowercased() != "openprogram.io" else { return nil }
        let formattedHost = host.contains(":") && !host.hasPrefix("[") ? "[\(host)]" : host
        return url.port.map { "\(scheme)://\(formattedHost):\($0)" } ?? "\(scheme)://\(formattedHost)"
    }

    private struct Paired { let deviceID: String; let token: String; let name: String }

    private static func redeem(code: String, at origin: String, timeout: TimeInterval = 15) async throws -> Paired {
        var request = URLRequest(url: URL(string: origin + "/api/auth/pair")!, timeoutInterval: timeout)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        // No Origin: the computer answers a native client with the credential, not a cookie.
        request.httpBody = try JSONSerialization.data(withJSONObject: ["code": code, "label": "OpenProgram app on iPhone"])
        let (data, response) = try await session.data(for: request)
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        if status == 401 { throw PairingError.refused }
        guard status == 200,
              let body = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let id = body["device_id"] as? String, let token = body["token"] as? String else {
            throw PairingError.unreachable
        }
        return Paired(deviceID: id, token: token, name: (body["name"] as? String) ?? "OpenProgram")
    }

    // MARK: Choosing and forgetting

    func select(_ id: String) {
        // The one in use until now was last used now.
        let now = Date().timeIntervalSince1970
        if let before = currentID {
            defaults.set(now, forKey: "used.v1." + before)
        }
        defaults.set(now, forKey: "used.v1." + id)
        currentID = id
        address = defaults.string(forKey: "address.v1." + id)
        save()
        connect()
    }

    /// The computer refused this phone (revoked), or the user removed it.
    func forget(_ id: String) {
        Keychain.remove(for: id)
        defaults.removeObject(forKey: "used.v1." + id)
        computers.removeAll { $0.id == id }
        if currentID == id {
            currentID = computers.first?.id
            address = nil
        }
        save()
        connect()
    }

    func enterDemoMode() {
        let demo = Computer(id: Computer.demoID, name: "OpenProgram Demo", addresses: [])
        computers.removeAll { $0.id == Computer.demoID }
        computers.append(demo)
        select(Computer.demoID)
    }

    func exitDemoMode() {
        forget(Computer.demoID)
    }

    func credential(for id: String) -> String? { Keychain.get(for: id) }

    /// When a computer was last the one in use.
    func lastUsed(_ id: String) -> Date? {
        let stamp = defaults.double(forKey: "used.v1." + id)
        return stamp > 0 ? Date(timeIntervalSince1970: stamp) : nil
    }

    private func save() {
        defaults.set(try? JSONEncoder().encode(computers), forKey: "computers.v1")
        defaults.set(currentID, forKey: "current.v1")
    }

    func conversationTargets() -> AsyncStream<ComputerConnection.Target> {
        let candidates = computers.compactMap { computer -> (Computer, String)? in
            guard computer.id != Computer.demoID, let token = credential(for: computer.id) else { return nil }
            return (computer, token)
        }
        return AsyncStream { continuation in
            let task = Task {
                await withTaskGroup(of: ComputerConnection.Target?.self) { group in
                    for (computer, token) in candidates {
                        group.addTask {
                            guard case let .answered(origin) = await Self.firstAnswering(computer.addresses, token: token) else {
                                return nil
                            }
                            return ComputerConnection.Target(computer: computer, origin: origin, token: token)
                        }
                    }
                    for await target in group {
                        if let target { continuation.yield(target) }
                    }
                }
                continuation.finish()
            }
            continuation.onTermination = { _ in task.cancel() }
        }
    }

    // MARK: Addresses

    /// Find the address the current computer answers on, local network first.
    /// Called at start, when the network changes and when the app comes back.
    func connect() {
        probing?.cancel()
        guard let computer = current, computer.id != Computer.demoID, let token = credential(for: computer.id) else { return }
        probing = Task { [weak self] in
            while !Task.isCancelled {
                let result = await Self.firstAnswering(computer.addresses, token: token)
                guard !Task.isCancelled, self?.currentID == computer.id else { return }
                switch result {
                case .answered(let origin):
                    if self?.address != origin { self?.address = origin }
                    // The next start begins here instead of trying each address again.
                    self?.defaults.set(origin, forKey: "address.v1." + computer.id)
                    return
                case .revoked:
                    self?.forget(computer.id)
                    return
                case .none:
                    try? await Task.sleep(for: .seconds(5))
                }
            }
        }
    }

    private enum Probe { case answered(String), revoked, none }

    /// Every address is asked at once and the first answer wins, so an
    /// address that does not answer (home Wi-Fi while out) costs nothing.
    /// A local answer arriving within a moment of a remote one still wins:
    /// it is the faster path for every request after.
    nonisolated private static func firstAnswering(_ addresses: [String], token: String) async -> Probe {
        await withTaskGroup(of: (String, Probe).self) { group in
            for origin in ordered(addresses) {
                group.addTask {
                    var request = URLRequest(url: URL(string: origin + "/api/auth/session")!,
                                             timeoutInterval: isLocal(origin) ? 3 : 10)
                    request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
                    guard let (_, response) = try? await session.data(for: request),
                          let status = (response as? HTTPURLResponse)?.statusCode else { return (origin, .none) }
                    if status == 204 { return (origin, .answered(origin)) }
                    if status == 401 { return (origin, .revoked) }
                    return (origin, .none)
                }
            }
            var remote: Probe?
            var refused = false
            while let (origin, result) = await group.next() {
                switch result {
                case .revoked:
                    // Another address may reach a different instance; only
                    // a refusal with no address answering means revoked.
                    refused = true
                case .answered where isLocal(origin):
                    group.cancelAll()
                    return result
                case .answered:
                    if remote == nil {
                        remote = result
                        // The empty origin marks this timer's end.
                        group.addTask {
                            try? await Task.sleep(for: .milliseconds(300))
                            return ("", .none)
                        }
                    }
                case .none:
                    if origin.isEmpty, remote != nil {
                        group.cancelAll()
                        return remote!
                    }
                }
            }
            return remote ?? (refused ? .revoked : .none)
        }
    }

    /// Local/LAN addresses first (RFC1918 IPv4, localhost, .local, IPv6 link-local), before public/global IPv6 & WAN routes.
    nonisolated static func ordered(_ addresses: [String]) -> [String] {
        addresses.filter(isLocal) + addresses.filter { !isLocal($0) }
    }

    nonisolated static func isLocal(_ origin: String) -> Bool {
        guard let hostRaw = URL(string: origin)?.host?.lowercased() else { return false }
        let host = hostRaw.hasPrefix("[") && hostRaw.hasSuffix("]")
            ? String(hostRaw.dropFirst().dropLast())
            : hostRaw
        if host == "localhost" || host == "::1" || host == "127.0.0.1" || host.hasSuffix(".local") {
            return true
        }
        if host.hasPrefix("fe80:") || host.hasPrefix("fc") || host.hasPrefix("fd") {
            return true
        }
        if origin.hasPrefix("http://") {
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

    nonisolated private static func isRFC172LAN(_ host: String) -> Bool {
        let parts = host.split(separator: ".")
        guard parts.count == 4, parts[0] == "172", let second = Int(parts[1]) else { return false }
        return (16...31).contains(second)
    }

    nonisolated static let session: URLSession = {
        let config = URLSessionConfiguration.default
        config.httpCookieAcceptPolicy = .never
        config.httpShouldSetCookies = false
        config.requestCachePolicy = .reloadIgnoringLocalCacheData
        return URLSession(configuration: config)
    }()
}

/// Device credentials, one Keychain item per computer, readable after the first unlock.
enum Keychain {
    private static let service = "ai.openprogram.mobile.device"

    static func set(_ value: String, for account: String) {
        remove(for: account)
        let item: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
            kSecValueData as String: Data(value.utf8),
        ]
        SecItemAdd(item as CFDictionary, nil)
    }

    static func get(for account: String) -> String? {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecReturnData as String: true,
        ]
        var result: AnyObject?
        guard SecItemCopyMatching(query as CFDictionary, &result) == errSecSuccess,
              let data = result as? Data else { return nil }
        return String(data: data, encoding: .utf8)
    }

    static func remove(for account: String) {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
        SecItemDelete(query as CFDictionary)
    }
}
