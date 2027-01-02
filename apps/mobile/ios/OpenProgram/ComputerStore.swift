import Combine
import Foundation
import MtProtoKit
import Network
import Security
import UIKit

/// The phone's computers and the credentials for them. Which way leads to one
/// now is found by its connection (`ComputerConnection`).
///
/// Only the computer itself, once it has proved that it is the one, can say
/// that this phone was revoked (docs: reference/design/distribution/mobile-app).
@MainActor
final class ComputerStore: ObservableObject {
    static let shared = ComputerStore()

    @Published private(set) var list = ComputerList()
    /// Why no computer is left, for the pairing screen.
    @Published private(set) var notice: String?
    /// A pairing link the person opened while no computer is paired: the
    /// pairing screen asks about it.
    @Published var opened: String?
    /// The network changed, or the app is in front again: a computer may
    /// answer elsewhere, or again.
    let woke = PassthroughSubject<Void, Never>()

    var computers: [Computer] { list.computers }

    private let defaults = UserDefaults.standard
    private let monitor = NWPathMonitor()

    private init() {
        if let data = defaults.data(forKey: "computers.v1"),
           let saved = try? JSONDecoder().decode([Computer].self, from: data) {
            list.computers = saved
        }
        // An app from before kept a removed computer's id alone, for every computer.
        let paired = list.computers.filter { !$0.isLinked }.map(\.id)
        list.dismissed = Set((defaults.stringArray(forKey: "dismissed.v1") ?? []).flatMap { kept in
            kept.contains("/") ? [kept] : paired.map { $0 + "/" + kept }
        })
        #if DEBUG
        // For pictures: `-OpenProgramDemoComputers 5` as a launch argument.
        let shown = defaults.integer(forKey: "OpenProgramDemoComputers")
        if shown > 0 {
            list = ComputerList(computers: Self.demoComputers(shown))
        }
        #endif
        dropWithoutCredential()
        monitor.pathUpdateHandler = { [weak self] _ in
            Task { @MainActor in self?.woke.send() }
        }
        monitor.start(queue: .global(qos: .utility))
        // The network may have changed while the app was suspended.
        NotificationCenter.default.addObserver(forName: UIApplication.willEnterForegroundNotification, object: nil, queue: .main) { [weak self] _ in
            Task { @MainActor in self?.woke.send() }
        }
        // "Last seen 11:05" is another day's from midnight on.
        NotificationCenter.default.addObserver(forName: UIApplication.significantTimeChangeNotification, object: nil, queue: .main) { [weak self] _ in
            Task { @MainActor in self?.woke.send() }
        }
        NotificationCenter.default.addObserver(forName: UIApplication.didEnterBackgroundNotification, object: nil, queue: .main) { _ in
            let server = TelegramServer.shared
            // iOS lets it be done before it suspends the app.
            let task = MainActor.assumeIsolated { UIApplication.shared.beginBackgroundTask() }
            server.queue.async {
                server.catalogue.rest()
                DispatchQueue.main.async { UIApplication.shared.endBackgroundTask(task) }
            }
        }
        NotificationCenter.default.addObserver(forName: UIApplication.didReceiveMemoryWarningNotification, object: nil, queue: .main) { _ in
            let server = TelegramServer.shared
            server.queue.async { server.catalogue.free() }
        }
    }

    // MARK: Pairing

    /// Pair with the computer a pairing link names. Returns the entry it has now.
    /// Throws a `PairingError`.
    @discardableResult
    func pair(link: String) async throws -> Computer {
        let link = try PairingLink(link)
        let addresses = link.addresses
        var candidates = ComputerReach.ordered(addresses)
        if addresses.count > 1, let reachable = await Self.probeReachable(addresses) {
            candidates = [reachable] + candidates.filter { $0 != reachable }
        }
        for (index, origin) in candidates.enumerated() {
            let hasFallback = index < candidates.count - 1
            let timeout: TimeInterval = (hasFallback && ComputerReach.isLocal(origin)) ? 6 : 15
            do {
                let paired = try await Self.redeem(code: link.code, at: origin, timeout: timeout)
                var next = list
                guard let id = take(&next, Computer(id: paired.deviceID, name: paired.name, addresses: addresses, host: paired.host?.id, system: paired.host?.system), token: paired.token, at: origin) else {
                    throw PairingError.notStored
                }
                let server = TelegramServer.shared
                server.queue.async { server.catalogue.devices.paired(id) }
                return next.computers.first { $0.id == id }!
            } catch let error as PairingError where !error.canRetry {
                throw error
            } catch {
                // It does not answer here, or it is not an OpenProgram: the next address.
            }
        }
        throw PairingError.unreachable(addresses)
    }

    /// The computer gave the phone this credential: its entry in `next`, new or known. Nil: the Keychain did not
    /// take it, and the computer is asked to forget it.
    private func take(_ next: inout ComputerList, _ computer: Computer, token: String, at origin: String) -> String? {
        let id = next.pair(computer)
        let route = ComputerRoute(base: origin, token: token, through: nil)
        let replaced = credential(for: id)
        guard Keychain.set(token, for: id) else {
            revoke([token], at: [route])
            return nil
        }
        defaults.set(origin, forKey: "address.v1." + id)
        set(next)
        if let replaced {
            // The computer would list this phone twice, and the old credential would still open it.
            revoke([replaced], at: [route])
        }
        return id
    }

    /// A computer of the person's list the phone never met gave it a credential.
    func join(_ computer: Computer, token: String, at origin: String) {
        guard !list.computers.contains(where: \.isDemo) else { return }
        var next = list
        _ = take(&next, computer, token: token, at: origin)
    }

    /// Probes every pairing route in parallel with a short timeout and picks the first reachable one (preferring LAN if it answers within 300ms).
    private static func probeReachable(_ addresses: [String]) async -> String? {
        return await withTaskGroup(of: String?.self) { group in
            for origin in addresses {
                group.addTask {
                    guard let url = URL(string: origin + "/api/auth/session") else { return nil }
                    var request = URLRequest(url: url, timeoutInterval: 4)
                    request.httpMethod = "GET"
                    guard let (_, response) = try? await ComputerReach.session.data(for: request),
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
                if ComputerReach.isLocal(hit) {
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

    private struct Paired { let deviceID: String; let token: String; let name: String; let host: Wire.ServerHost? }

    private static func redeem(code: String, at origin: String, timeout: TimeInterval = 15) async throws -> Paired {
        var request = URLRequest(url: URL(string: origin + "/api/auth/pair")!, timeoutInterval: timeout)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        // No Origin: the computer answers a native client with the credential, not a cookie.
        request.httpBody = try JSONSerialization.data(withJSONObject: ["code": code, "label": "OpenProgram on " + ThisPhone.name])
        let (data, response) = try await ComputerReach.session.data(for: request)
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        if status == 401 { throw PairingError.refused }
        guard status == 200,
              let body = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let id = body["device_id"] as? String, let token = body["token"] as? String else {
            throw PairingError.unreachable([origin])
        }
        return Paired(deviceID: id, token: token, name: (body["name"] as? String) ?? "OpenProgram",
                      host: (body["host"] as? [String: Any]).map { Wire.ServerHost(json: $0) })
    }

    // MARK: Which computers

    /// Takes a new list and what its change means for the credentials.
    private func set(_ next: ComputerList, _ change: ComputerList.Change = ComputerList.Change()) {
        if let moved = change.moved, let token = credential(for: moved.from), Keychain.set(token, for: moved.to) {
            defaults.set(lastAddress(of: moved.from), forKey: "address.v1." + moved.to)
        }
        for id in change.gone {
            Keychain.remove(for: id)
            defaults.removeObject(forKey: "address.v1." + id)
        }
        if !next.computers.isEmpty {
            notice = nil
        }
        guard next != list else { return }
        list = next
        if !list.computers.contains(where: \.isDemo) {
            defaults.set(try? JSONEncoder().encode(list.computers), forKey: "computers.v1")
            defaults.set(Array(list.dismissed), forKey: "dismissed.v1")
        }
    }

    /// The person removed the computer with this device key.
    func forget(key: String) {
        if let id = list.computers.first(where: { $0.key == key })?.id {
            forget(id, isTold: true)
        }
    }

    /// The person removed a computer: it is asked to forget this phone too. `isTold`: it was one of their devices, and
    /// hears of it from the others too.
    func forget(_ id: String, isTold: Bool = false) {
        guard let computer = list.computers.first(where: { $0.id == id }) else { return }
        let routes = list.routes(of: computer, credential: credential).filter { $0.through == nil }
        let token = credential(for: id)
        var next = list
        let change = next.remove(id)
        set(next, change)
        guard let token, !computer.isLinked, !computer.isDemo else { return }
        let name = computer.displayName
        revoke([token], at: routes) { [weak self] in
            guard !isTold else { return }
            self?.say(AppLanguage.isChinese
                ? "\(name) 没有回应，它的设备列表里仍有这台手机。请在那台电脑的 设置 → 设备 中移除它。"
                : "\(name) did not answer and still lists this phone. Remove it there in Settings → Devices.")
        }
    }

    /// Has a computer forget credentials it gave this phone, so none stays valid unused.
    private func revoke(_ tokens: [String], at routes: [ComputerRoute], failed: @escaping () -> Void = {}) {
        let devices = tokens.compactMap { DeviceCredential($0)?.device }
        guard !devices.isEmpty else { return }
        Task {
            if await !ComputerReach.revoke(devices, at: routes) {
                failed()
            }
        }
    }

    /// Said on the pairing screen while that covers all others, else as Telegram's alert.
    private func say(_ text: String) {
        if list.computers.isEmpty {
            notice = text
        } else {
            let server = TelegramServer.shared
            server.queue.async { server.catalogue.tell(text) }
        }
    }

    /// A backup of the phone holds the list of computers and not their
    /// credentials: one the phone has no credential for is to be paired again.
    private func dropWithoutCredential() {
        let lost = list.computers.filter { !$0.isLinked && !$0.isDemo && Keychain.isMissing(for: $0.id) }
        guard !lost.isEmpty else { return }
        var next = list
        var change = ComputerList.Change()
        for computer in lost {
            change.gone += next.refuse(computer.id).gone
        }
        set(next, change)
        let names = AppLanguage.list(lost.map(\.displayName))
        say(AppLanguage.isChinese
            ? "这台手机上没有 \(names) 的凭证，它不会随备份恢复。请重新配对。"
            : "This phone has no credential for \(names): a backup does not restore it. Pair again.")
    }

    /// The computer proved itself and said that this phone is not paired any more. True: it was the last
    /// one, and the pairing screen, which now covers all others, says `reason`.
    func refuse(_ id: String, saying reason: String) -> Bool {
        var next = list
        let change = next.refuse(id)
        Keychain.remove(for: id)
        notice = next.computers.isEmpty ? reason : nil
        set(next, change)
        return next.computers.isEmpty
    }

    /// The computer proved that it is the one that gave its credential.
    func proved(_ id: String) {
        var next = list
        next.prove(id)
        set(next)
    }

    /// A connected computer said who it is.
    func learn(_ id: String, _ server: Wire.ServerIdentity) {
        var next = list
        let host = server.host
        let change = next.learn(id, host: host?.id, name: host?.name, system: host?.system, version: server.version)
        learned(next, change)
    }

    /// A connected computer proved its device key.
    func learn(_ id: String, key: String) {
        var next = list
        let change = next.learn(id, key: key)
        learned(next, change)
    }

    private func learned(_ next: ComputerList, _ change: ComputerList.Change) {
        // Two entries were one computer: it gave the phone two credentials, and one of them is left.
        let before = (change.gone + (change.moved.map { [$0.to] } ?? [])).compactMap(credential)
        set(next, change)
        if let stays = change.stays,
           let computer = list.computers.first(where: { $0.id == stays }) {
            let kept = credential(for: stays)
            revoke(before.filter { $0 != kept }, at: list.routes(of: computer, credential: credential))
        }
    }

    /// The person said whether the computer is one of their own; nil: they are to be asked.
    func own(_ id: String, _ mine: Bool?) {
        var next = list
        next.own(id, mine)
        set(next)
    }

    /// Renames a paired or linked computer locally on this phone; empty/nil restores its default name.
    @discardableResult
    func rename(_ id: String, to name: String?) -> String? {
        var next = list
        _ = next.rename(id, to: name)
        set(next)
        return list.computers.first(where: { $0.id == id })?.displayName
    }

    /// The newest card of a computer names these ways to it.
    func move(_ key: String, to ways: [String], answering: String?) {
        var next = list
        next.move(key, to: ways, answering: answering)
        set(next)
    }

    /// The computers linked to one of the phone's, as that one lists them.
    func link(through id: String, _ machines: [ComputerList.Machine]) {
        var next = list
        let change = next.link(through: id, machines)
        set(next, change)
    }

    func enterDemoMode() {
        set(ComputerList(computers: Self.demoComputers(1)))
    }

    func exitDemoMode() {
        set(ComputerList())
    }

    private static func demoComputers(_ count: Int) -> [Computer] {
        guard count > 1 else {
            return [Computer(id: Computer.demoID, name: "OpenProgram Demo", addresses: [])]
        }
        return TelegramWorld.demoOthers(count - 1).enumerated().reduce([Computer(id: Computer.demoID, name: "Mac Studio", addresses: [], system: "macos", version: "1.9.0")]) { computers, other in
            // One of them is linked to the first, not paired itself.
            let passages = other.element.isLinked ? [Computer.Passage(computer: Computer.demoID, machine: "linked")] : []
            return computers + [Computer(id: "\(Computer.demoID).\(other.offset + 2)", name: other.element.name, addresses: [], system: other.element.system, version: "1.9.0", passages: passages)]
        }
    }

    func credential(for id: String) -> String? { Keychain.get(for: id) }

    /// The address a computer answered on last: the next start begins there
    /// instead of trying each address again.
    func lastAddress(of id: String) -> String? { defaults.string(forKey: "address.v1." + id) }

    func reached(_ id: String, at address: String) {
        defaults.set(address, forKey: "address.v1." + id)
    }
}

/// This phone, as it says to a computer who it is.
enum ThisPhone {
    /// The permanent id's own Keychain item, beside the credentials.
    private static let account = "this-phone"
    private static let maxNameLength = 64
    private static let nameLock = NSLock()
    private static var nameLoaded = false
    private static var heldCustomName: String?

    private static var nameFile: URL? {
        return FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first?.appendingPathComponent("this-phone-name.txt")
    }

    static var defaultName: String { return MTApiEnvironment(deviceModelName: nil).deviceModel ?? "iPhone" }

    static var customName: String? {
        self.nameLock.lock()
        defer { self.nameLock.unlock() }
        if !self.nameLoaded {
            self.nameLoaded = true
            let raw = self.nameFile.flatMap { try? String(contentsOf: $0, encoding: .utf8) }
            self.heldCustomName = Self.normalizeName(raw)
        }
        return self.heldCustomName
    }

    static var name: String { return self.customName ?? self.defaultName }

    static func normalizeName(_ raw: String?) -> String? {
        guard let raw else { return nil }
        let singleLine = raw
            .replacingOccurrences(of: "\r", with: " ")
            .replacingOccurrences(of: "\n", with: " ")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        guard !singleLine.isEmpty else { return nil }
        return String(singleLine.prefix(self.maxNameLength)).trimmingCharacters(in: .whitespacesAndNewlines)
    }

    /// Sets a custom display name for this phone; nil or empty restores the hardware model name.
    @discardableResult
    static func setName(_ raw: String?) -> Bool {
        let before = self.name
        let normalized = Self.normalizeName(raw)
        let next = (normalized != nil && normalized != self.defaultName) ? normalized : nil
        self.nameLock.lock()
        self.nameLoaded = true
        self.heldCustomName = next
        self.nameLock.unlock()
        if var file = self.nameFile {
            if let next {
                try? FileManager.default.createDirectory(at: file.deletingLastPathComponent(), withIntermediateDirectories: true)
                try? Data(next.utf8).write(to: file, options: .atomic)
                var values = URLResourceValues()
                values.isExcludedFromBackup = true
                try? file.setResourceValues(values)
            } else {
                try? FileManager.default.removeItem(at: file)
            }
        }
        return self.name != before
    }

    /// The permanent id: made once and kept when the app is updated, deleted or paired again. It is random and
    /// not in a backup, so another phone has another. Nil while the Keychain cannot be read or does not take it:
    /// then none is said, as one that is not kept would be another phone the next time.
    static var id: String? {
        if Keychain.isMissing(for: self.account) {
            Keychain.set(UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased(), for: self.account)
        }
        return Keychain.get(for: self.account)
    }

    /// `me` of the action `my_devices`.
    static var introduction: [String: Any]? {
        return self.id.map { ["id": $0, "kind": "phone", "name": self.name, "system": "ios", "machine": "", "profile": ""] }
    }
}

/// Device credentials, one Keychain item per computer, readable after the first unlock.
enum Keychain {
    private static let service = "ai.openprogram.mobile.device"

    /// False: the Keychain did not take it, and holds what it held.
    @discardableResult
    static func set(_ value: String, for account: String) -> Bool {
        let item: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
        let content: [String: Any] = [
            kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
            kSecValueData as String: Data(value.utf8),
        ]
        let status = SecItemUpdate(item as CFDictionary, content as CFDictionary)
        guard status == errSecItemNotFound else {
            return status == errSecSuccess
        }
        return SecItemAdd(item.merging(content, uniquingKeysWith: { $1 }) as CFDictionary, nil) == errSecSuccess
    }

    static func get(for account: String) -> String? {
        return read(for: account).value
    }

    /// There is no item. One that cannot be read now, as before the first
    /// unlock, is not missing.
    static func isMissing(for account: String) -> Bool {
        return read(for: account).status == errSecItemNotFound
    }

    private static func read(for account: String) -> (value: String?, status: OSStatus) {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecReturnData as String: true,
        ]
        var result: AnyObject?
        let status = SecItemCopyMatching(query as CFDictionary, &result)
        return ((result as? Data).flatMap { String(data: $0, encoding: .utf8) }, status)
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
