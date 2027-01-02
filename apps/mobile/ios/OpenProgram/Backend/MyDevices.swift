import CryptoKit
import Foundation

/// The phone's own Ed25519 key, which proves to a computer it has never met which device it is. Its private half is a
/// Keychain item beside the phone's permanent id (`ThisPhone`) and in no backup. What is signed is
/// `openprogram-<purpose>-1`, a line break and the fields joined by line breaks, as on the computers
/// (openprogram/host/my_devices/key.py).
enum DeviceKey {
    private static let account = "this-phone-key"
    private static let lock = NSLock()
    private static var held: Curve25519.Signing.PrivateKey?

    /// Made once. Nil while the Keychain cannot be read or does not take it.
    private static var own: Curve25519.Signing.PrivateKey? {
        self.lock.lock()
        defer { self.lock.unlock() }
        if self.held == nil {
            if Keychain.isMissing(for: self.account) {
                Keychain.set(DeviceCredential.text(Curve25519.Signing.PrivateKey().rawRepresentation), for: self.account)
            }
            self.held = Keychain.get(for: self.account).flatMap(DeviceCredential.data).flatMap { try? Curve25519.Signing.PrivateKey(rawRepresentation: $0) }
        }
        return self.held
    }

    /// The phone's name in the list: the public half, 43 characters.
    static var key: String? {
        return self.own.map { DeviceCredential.text($0.publicKey.rawRepresentation) }
    }

    static func nonce() -> String {
        return SymmetricKey(size: .bits256).withUnsafeBytes { DeviceCredential.text(Data($0)) }
    }

    /// Nil: the fields could be read another way.
    static func bytes(_ purpose: String, _ fields: [String]) -> Data? {
        if fields.count > 1, fields.contains(where: { $0.utf8.contains(10) }) {
            return nil
        }
        return Data("openprogram-\(purpose)-1\n\(fields.joined(separator: "\n"))".utf8)
    }

    static func sign(_ purpose: String, _ fields: String...) -> String? {
        guard let bytes = self.bytes(purpose, fields), let signature = try? self.own?.signature(for: bytes) else {
            return nil
        }
        return DeviceCredential.text(signature)
    }

    /// Whether the device `key` signed exactly this. A key has one spelling only.
    static func check(_ key: String, _ signature: String, _ purpose: String, _ fields: [String]) -> Bool {
        guard let raw = DeviceCredential.data(key), raw.count == 32, DeviceCredential.text(raw) == key,
              let signed = DeviceCredential.data(signature), let bytes = self.bytes(purpose, fields),
              let known = try? Curve25519.Signing.PublicKey(rawRepresentation: raw) else {
            return false
        }
        return known.isValidSignature(signed, for: bytes)
    }
}

/// A signed fact or card as it came: its body and signature. It is passed on as it is, never written anew.
struct DeviceEnvelope: Codable, Hashable {
    let b: String
    let s: String

    init?(_ json: Any?) {
        guard let json = json as? [String: Any], let b = json["b"] as? String, let s = json["s"] as? String else {
            return nil
        }
        (self.b, self.s) = (b, s)
    }

    /// Signed by the phone.
    init?(_ type: String, _ body: [String: Any]) {
        guard let data = try? JSONSerialization.data(withJSONObject: body, options: [.sortedKeys, .withoutEscapingSlashes]),
              let signature = DeviceKey.sign(type, String(decoding: data, as: UTF8.self)) else {
            return nil
        }
        (self.b, self.s) = (DeviceCredential.text(data), signature)
    }

    var json: [String: Any] {
        return ["b": self.b, "s": self.s]
    }

    var size: Int {
        return self.b.utf8.count + self.s.utf8.count + 16
    }

    fileprivate var text: String? {
        return DeviceCredential.data(self.b).flatMap { String(data: $0, encoding: .utf8) }
    }

    /// What the computers name a fact by.
    var number: String {
        let bytes = self.text.flatMap { DeviceKey.bytes("fact", [$0]) } ?? Data()
        return SHA256.hash(data: bytes).prefix(16).map { String(format: "%02x", $0) }.joined()
    }
}

/// What a device says of itself, signed with its own key: its name and the addresses it is reached at.
struct DeviceCard {
    let envelope: DeviceEnvelope
    let key: String
    let revision: Int
    let label: String
    let name: String
    let kind: String
    let system: String
    /// Whose it is, when it is not a person's own: such a device is never asked for or added.
    let owner: String
    /// As origins. A way of another kind than these is for a newer app.
    let ways: [String]

    /// Nil: it is not signed by the device it names.
    init?(_ envelope: DeviceEnvelope) {
        guard let text = envelope.text, let body = (try? JSONSerialization.jsonObject(with: Data(text.utf8))) as? [String: Any],
              let key = body["key"] as? String, let revision = body["rev"] as? Int, DeviceKey.check(key, envelope.s, "card", [text]) else {
            return nil
        }
        func string(_ name: String) -> String {
            return body[name] as? String ?? ""
        }
        self.envelope = envelope
        (self.key, self.revision, self.label, self.name) = (key, revision, string("label"), string("name"))
        (self.kind, self.system, self.owner) = (string("kind"), string("system"), string("owner"))
        self.ways = body["v"] as? Int != 1 ? [] : (body["ways"] as? [[String: Any]] ?? []).prefix(8).compactMap { way in
            guard ["wifi", "tailscale", "own"].contains(way["way"] as? String), let text = way["url"] as? String,
                  let url = URL(string: text), url.path.isEmpty || url.path == "/", url.query == nil, url.fragment == nil else {
                return nil
            }
            return PairingLink.origin(of: url)
        }
    }
}

/// The person's own devices, as a computer of theirs shows them.
struct MyDevice: Codable, Equatable {
    let key: String
    let name: String
    let kind: String
    let system: String
    /// It is one of them. Others are known, and may be paired with that computer alone.
    let isIn: Bool
    /// The computers that have not heard yet that it was removed.
    let unaware: [String]
    /// Who had it added, on which computer.
    let by: String
    let on: String

    init?(_ json: [String: Any]) {
        guard let key = json["key"] as? String, !key.isEmpty else {
            return nil
        }
        let added = json["added"] as? [String: Any]
        self.key = key
        self.name = json["name"] as? String ?? ""
        self.kind = json["kind"] as? String ?? ""
        self.system = json["system"] as? String ?? ""
        self.isIn = json["in"] as? Bool == true
        self.unaware = json["unaware"] as? [String] ?? []
        self.by = added?["by"] as? String ?? ""
        self.on = added?["on"] as? String ?? ""
    }
}

/// Something the person is asked, or told with something to do about it.
struct DeviceQuestion {
    struct Choice {
        let title: String
        var isRemoval = false
        /// Face ID or the phone's code first.
        var isGuarded = false
        let run: () -> Void
    }

    let text: String
    let choices: [Choice]
}

/// The phone's part in the one list of a person's own devices (docs: reference/design/integrations/remote-openprogram).
///
/// The list is made of facts the computers sign and judge. The phone signs none and judges none: it keeps them unread
/// and hands them on, shows the devices as a computer of the list shows them, and sends that one what the person
/// decided. It signs its own card, checks those of others, and gets itself a credential from every computer of the
/// list it has never met.
///
/// It speaks only with computers it is connected to directly and whose key was proved on that connection. Everything
/// here runs on the catalogue's queue.
final class MyDevices {
    private struct Kept: Codable, Equatable {
        /// The phone's key it was kept for: a phone set up from another's backup is another device.
        var me = ""
        var list = ""
        var was: [String] = []
        var facts: [DeviceEnvelope] = []
        /// As the last computer of the list judged, and the facts that show that the phone is in.
        var good: [String] = []
        var join: [String] = []
        var seen: [String: Int] = [:]
        /// By key, the phone's own among them.
        var cards: [String: DeviceEnvelope] = [:]
        /// What the computers of the list show of it.
        var devices: [MyDevice] = []
        /// The computers just paired by hand, or said to be the person's, by their id on the phone: they are to be in
        /// the same list as the phone.
        var paired: [String] = []
        /// The keys a computer of the list is still to be asked to add.
        var adding: [String] = []
        /// What the person decided and no computer has taken yet.
        var removals: [Removal] = []
        /// The news that was told.
        var told: [String] = []
    }

    private struct Removal: Codable, Equatable {
        let key: String
        let name: String
        let lost: Bool
    }

    /// A computer whose key was proved on the open connection.
    private final class Peer {
        let key: String
        /// The list it is in, once it said.
        var list: String?
        var was: [String] = []
        /// The facts and cards it has.
        var facts: Set<DeviceEnvelope> = []
        var cards: [String: DeviceEnvelope] = [:]
        /// The list the phone last said it is in.
        var told = ""
        /// The list it was offered as a whole.
        var offered: Set<DeviceEnvelope>?
        /// A list that comes in several frames, until the last one is here.
        var parts: [[String: Any]] = []
        /// What it shows of its list; to be used when no newer one is asked for (`refresh`).
        var view: [MyDevice]?
        var questions: [[String: Any]] = []
        var news: [[String: Any]] = []
        var refreshes: String?
        /// What it was asked on this connection, so nothing is asked twice.
        var asked: Set<String> = []
        /// The removals and the keys to add sent to it, by request.
        var removals: [String: Removal] = [:]
        var adds: [String: String] = [:]
        /// The person said that its other devices come with it.
        var bringsAll = false

        init(key: String) {
            self.key = key
        }

        /// The devices of its own list beside itself and the phone.
        func others(than me: String) -> [MyDevice] {
            return (self.view ?? []).filter { $0.isIn && $0.key != self.key && $0.key != me }
        }
    }

    /// An attempt to get a credential from a computer of the list.
    private struct Attempt {
        var failures = 0
        var isRunning = false
        var isWaiting = false
        /// The computer said once that the phone is not in its list.
        var isSecond = false
        /// Why it is not tried again.
        var refusal: Refusal?
    }

    enum Refusal {
        case startedAgain, removed, tooLong
    }

    /// After an attempt that found no way: the last one goes on.
    static var pauses: [TimeInterval] = [600, 3600]
    /// After the first "you are not in": the computer may only now be hearing that the phone is.
    static var secondTry: TimeInterval = 10
    /// A frame holds this much of the facts and cards at most.
    static var frameLimit = 200 * 1024

    private unowned let catalogue: TelegramCatalogue
    private var kept = Kept()
    /// By the computer's id on the phone.
    private var peers: [String: Peer] = [:]
    /// The computers that proved another key than before.
    private var strangers: Set<String> = []
    /// The computers just paired by hand by a phone that has other devices: whether they are the person's is asked.
    private var scanned: Set<String> = []
    private var attempts: [String: Attempt] = [:]
    /// Asked in this run of the app, so none is asked twice in it.
    private var asked: Set<String> = []
    private var questions: [DeviceQuestion] = []
    private var isLoaded = false
    private var isSettling = false
    /// The phone has just come into its list, and has not been shown it yet.
    private var isNew = false
    /// A computer of the list showed it in this run of the app.
    private var isShown = false

    init(catalogue: TelegramCatalogue) {
        self.catalogue = catalogue
    }

    // MARK: What is kept

    /// Not among the computers' folders, which go with each of them. The backup of the phone does not have it.
    private static var file: URL? {
        return FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first?.appendingPathComponent("my-devices.json")
    }

    /// False: the phone has no key now, as before its first unlock.
    private func load() -> Bool {
        guard let me = DeviceKey.key else {
            return false
        }
        if !self.isLoaded {
            self.isLoaded = true
            if let data = Self.file.flatMap({ try? Data(contentsOf: $0) }), let kept = try? JSONDecoder().decode(Kept.self, from: data), kept.me == me {
                self.kept = kept
            }
            self.kept.me = me
        }
        return true
    }

    private func change(_ change: (inout Kept) -> Void) {
        var next = self.kept
        change(&next)
        guard next != self.kept else {
            return
        }
        self.kept = next
        guard var file = Self.file, let data = try? JSONEncoder().encode(next) else {
            return
        }
        try? FileManager.default.createDirectory(at: file.deletingLastPathComponent(), withIntermediateDirectories: true)
        try? data.write(to: file, options: .atomic)
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try? file.setResourceValues(values)
    }

    /// The phone's card. It has a new number when what it says is new.
    private func card() -> DeviceEnvelope? {
        guard let label = ThisPhone.id else {
            return nil
        }
        let heldCard = self.kept.cards[self.kept.me].flatMap(DeviceCard.init)
        if let held = self.kept.cards[self.kept.me], let card = heldCard, card.label == label, card.name == ThisPhone.name {
            return held
        }
        let revision = max((heldCard?.revision ?? 0) + 1, Int(Date().timeIntervalSince1970))
        let made = DeviceEnvelope("card", [
            "v": 1, "key": self.kept.me, "rev": revision, "label": label, "kind": "phone", "name": ThisPhone.name,
            "system": "ios", "profile": "", "owner": "", "ways": [] as [Any],
        ])
        self.change { $0.cards[$0.me] = made }
        return made
    }

    /// Broadcasts this phone's updated display name to connected computers via its signed card and paired-device label.
    func phoneNameChanged() {
        let newName = ThisPhone.name
        if self.load(), let card = self.card() {
            for world in self.catalogue.worlds {
                guard let peer = self.peers[world.computer.id] else {
                    continue
                }
                world.connection.send(["action": "my_devices", "card": card.json, "list": ["id": self.kept.list]])
                peer.told = self.kept.list
                self.refresh(peer, world)
            }
        }
        let segmentAllowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "-._~"))
        for world in self.catalogue.worlds where world.isHere && !world.computer.isLinked && !world.isDemo {
            guard let target = world.connection.target,
                  target.through == nil,
                  let deviceId = DeviceCredential(target.token)?.device,
                  !deviceId.isEmpty, deviceId != ".", deviceId != "..", !deviceId.contains("/"), !deviceId.contains("\\"),
                  let encoded = deviceId.addingPercentEncoding(withAllowedCharacters: segmentAllowed), !encoded.isEmpty else {
                continue
            }
            world.connection.http("/api/auth/devices/\(encoded)", body: ["label": newName], method: "PATCH") { _ in }
        }
        self.catalogue.remark()
    }

    // MARK: What the computers say

    /// The computer proved its key on this connection.
    func bound(_ world: TelegramWorld, key: String) {
        guard self.load() else {
            return
        }
        let id = world.computer.id
        if let known = world.computer.key, known != key {
            // A copy of its data folder, or the computer after a repair: a person pairs it again.
            self.strangers.insert(id)
            self.catalogue.remark()
            return
        }
        self.strangers.remove(id)
        self.catalogue.bound?(id, key)
        let peer = Peer(key: key)
        self.peers[id] = peer
        if let card = self.card() {
            // It says in which list the phone is: a computer paired just now begins none for a phone that has one.
            world.connection.send(["action": "my_devices", "card": card.json, "list": ["id": self.kept.list]])
            peer.told = self.kept.list
        }
        if world.computer.mine == false {
            world.connection.send(["action": "my_devices", "mine": false])
        }
        self.refresh(peer, world)
        if let card = self.kept.cards[key].flatMap(DeviceCard.init) {
            self.move(card)
        }
        self.settle()
    }

    /// Asks for what the computer shows of its list, after what it was sent.
    private func refresh(_ peer: Peer, _ world: TelegramWorld) {
        let request = UUID().uuidString
        peer.refreshes = request
        world.connection.send(["action": "my_devices_view", "request_id": request])
    }

    /// The connection to the computer ended.
    func left(_ id: String) {
        if self.peers.removeValue(forKey: id) != nil {
            self.catalogue.remark()
        }
    }

    func heard(_ world: TelegramWorld, _ type: String, _ data: [String: Any]) {
        guard let peer = self.peers[world.computer.id] else {
            return
        }
        if type == "my_devices_view" {
            self.shown(data, by: peer)
        } else {
            if let envelope = DeviceEnvelope(data["card"]), let card = DeviceCard(envelope), card.key == peer.key {
                self.take(card, isDirect: true)
            }
            if data["mine"] as? Bool == false, world.computer.mine != false {
                // Its code was for this phone alone, or the person said so there.
                self.own(world.computer.id, false)
            }
            if let part = data["list"] as? [String: Any], let list = Self.whole(part, &peer.parts) {
                self.take(list, from: world, peer)
            }
        }
        self.settle()
    }

    /// The whole list once its last part is here.
    private static func whole(_ part: [String: Any], _ held: inout [[String: Any]]) -> [String: Any]? {
        let place = part["part"] as? [Int] ?? [1, 1]
        guard place.count == 2, place[0] >= 1, place[0] <= place[1], place[1] <= 64 else {
            return nil
        }
        if place[0] == 1 {
            held = []
        }
        guard held.count == place[0] - 1 else {
            return nil
        }
        held.append(part)
        guard place[0] == place[1] else {
            return nil
        }
        defer { held = [] }
        return held.reduce(into: [:]) { list, part in
            for (name, value) in part {
                list[name] = (list[name] as? [Any]).flatMap { all in (value as? [Any]).map { all + $0 } } ?? value
            }
        }
    }

    private static func envelopes(_ json: Any?) -> [DeviceEnvelope] {
        return (json as? [Any] ?? []).compactMap(DeviceEnvelope.init)
    }

    /// A newer card counts, and always one from the device itself.
    private func take(_ card: DeviceCard, isDirect: Bool = false) {
        guard card.key != self.kept.me, self.kept.cards[card.key] != card.envelope else {
            return
        }
        if let held = self.kept.cards[card.key].flatMap(DeviceCard.init) {
            guard isDirect || card.revision > held.revision else {
                return
            }
        } else if self.kept.cards.count >= 500 {
            return
        }
        self.change { $0.cards[card.key] = card.envelope }
        self.attempts[card.key] = nil
        self.move(card)
    }

    /// The ways to a computer the phone is paired with are those of its newest card.
    private func move(_ card: DeviceCard) {
        guard card.owner.isEmpty else {
            return
        }
        let world = self.catalogue.worlds.first(where: { self.peers[$0.computer.id]?.key == card.key })
        self.catalogue.moved?(card.key, card.ways, world?.connection.target.flatMap { $0.through == nil ? $0.base : nil })
    }

    /// A list is taken from a computer of the same list, or by a phone that is in none. A computer of another list is
    /// followed when its list says that it took the phone's in; otherwise the person is asked (`invite`).
    private func take(_ list: [String: Any], from world: TelegramWorld, _ peer: Peer) {
        guard let id = list["id"] as? String, world.computer.mine != false else {
            return
        }
        let facts = Self.envelopes(list["facts"])
        let cards = Self.envelopes(list["cards"]).compactMap(DeviceCard.init)
        if peer.list != id {
            peer.facts = []
        }
        (peer.list, peer.was) = (id, list["was"] as? [String] ?? [])
        if peer.view != nil, !peer.facts.isSuperset(of: facts) {
            self.refresh(peer, world)
        }
        peer.facts.formUnion(facts)
        for card in cards {
            peer.cards[card.key] = card.envelope
        }
        guard !facts.isEmpty else {
            // It only says which list it is in, and names its devices.
            return
        }
        if id != self.kept.list {
            let isMine = self.kept.devices.contains(where: { $0.isIn && $0.key == peer.key })
            // Two lists that each took the other in: the smaller id stays.
            let follows = isMine && peer.was.contains(self.kept.list) && !(self.kept.was.contains(id) && self.kept.list < id)
            guard self.kept.list.isEmpty || follows else {
                return
            }
            let isFirst = self.kept.list.isEmpty
            self.change { kept in
                kept.was = Array((kept.was + [kept.list] + peer.was).filter { !$0.isEmpty && $0 != id }.suffix(20))
                (kept.list, kept.facts, kept.good, kept.join, kept.devices) = (id, [], [], [], [])
            }
            self.attempts = [:]
            self.askAgain()
            // What was added before the phone was there is no news to it.
            self.isNew = isFirst
        }
        for card in cards {
            self.take(card)
        }
        let held = Set(self.kept.facts)
        let new = facts.filter { !held.contains($0) }
        self.change { kept in
            kept.facts += new
            kept.was = Array(Set(kept.was + peer.was).subtracting([id])).sorted()
            kept.good = list["good"] as? [String] ?? kept.good
            kept.join = list["join"] as? [String] ?? kept.join
            for (key, day) in list["seen"] as? [String: Int] ?? [:] {
                kept.seen[key] = max(kept.seen[key] ?? 0, day)
            }
        }
        if !new.isEmpty {
            self.attempts = self.attempts.filter { $0.value.isRunning }
        }
    }

    private func shown(_ view: [String: Any], by peer: Peer) {
        let request = view["request_id"] as? String ?? ""
        if request == peer.refreshes {
            peer.refreshes = nil
        }
        let isFull = view["error_code"] as? String == "list_full"
        let full = self.say("The list of your devices is full. On a computer, use “Start again from this computer” in Settings → Devices.", "设备列表已满。请在电脑的 设置 → 设备 里选择“从这台电脑重新开始”。")
        let isError = view["status"] as? String == "error"
        if let removal = peer.removals.removeValue(forKey: request) {
            self.change { $0.removals.removeAll(where: { $0 == removal }) }
            if isError {
                self.catalogue.tell(isFull ? full : self.say("\(removal.name) was not removed. Remove it on a computer, in Settings → Devices.", "没有移除 \(removal.name)。请在电脑的 设置 → 设备 里移除它。"))
            } else if let devices = view["devices"] as? [[String: Any]] {
                self.removed(removal, devices.compactMap(MyDevice.init))
            }
        }
        if let key = peer.adds.removeValue(forKey: request), isError {
            self.change { $0.adding.removeAll(where: { $0 == key }) }
            self.catalogue.tell(isFull ? full : self.say("\(self.name(of: key)) could not join your other devices. Pair it with one of them on a computer.", "\(self.name(of: key)) 没能加入你的其他设备。请在电脑上让它与其中一台配对。"))
        }
        guard let devices = view["devices"] as? [[String: Any]] else {
            return
        }
        peer.view = devices.compactMap(MyDevice.init)
        peer.questions = view["questions"] as? [[String: Any]] ?? []
        peer.news = view["news"] as? [[String: Any]] ?? []
    }

    /// The computer is in the phone's list, and knows that the phone is.
    private func isMine(_ peer: Peer) -> Bool {
        return !self.kept.list.isEmpty && peer.list == self.kept.list && (self.kept.devices.isEmpty || self.has(peer.key))
    }

    /// Shows the list as this computer does, which knows all the phone knows of it.
    private func follow(_ peer: Peer) {
        guard let shown = peer.view, peer.refreshes == nil, peer.facts.isSuperset(of: self.kept.facts) else {
            return
        }
        guard shown.contains(where: { $0.isIn && $0.key == self.kept.me }) else {
            // Another device removed the phone.
            self.leaveList()
            return
        }
        self.isShown = true
        let removing = Set(self.kept.removals.map(\.key))
        self.change { kept in
            kept.devices = shown.filter { !removing.contains($0.key) }
            kept.adding.removeAll(where: { key in shown.contains(where: { $0.isIn && $0.key == key }) })
        }
        for world in self.catalogue.worlds where !self.kept.paired.contains(world.computer.id) && world.computer.mine != false {
            let key = self.device(of: world)
            if self.has(key) {
                if world.computer.mine == nil, !world.computer.isLinked {
                    world.computer.mine = true
                    self.catalogue.owned?(world.computer.id, true)
                }
            } else if world.computer.mine == true, let key {
                // It was one of them, and was removed on another device.
                self.catalogue.dropped?(key)
            }
        }
        let news = peer.news
        peer.news = []
        self.news(news)
        self.catalogue.remark()
    }

    // MARK: What follows from it

    /// Does what is to be done now, whatever changed.
    private func settle() {
        guard !self.isSettling, !self.catalogue.worlds.contains(where: \.isDemo) else {
            return
        }
        self.isSettling = true
        defer { self.isSettling = false }
        let mine = self.catalogue.worlds.filter { $0.computer.mine != false }
        for world in mine {
            if let peer = self.peers[world.computer.id], peer.told != self.kept.list {
                peer.told = self.kept.list
                world.connection.send(["action": "my_devices", "list": ["id": self.kept.list]])
            }
            guard let peer = self.peers[world.computer.id], self.isMine(peer) else {
                continue
            }
            self.change { $0.paired.removeAll(where: { $0 == world.computer.id }) }
            self.pass(to: peer, world)
            self.follow(peer)
            if self.isMine(peer) {
                self.add(on: peer, world)
                self.remove(on: peer, world)
                self.ask(peer, world)
            }
        }
        // The others after what those said of them.
        for world in mine where !self.kept.list.isEmpty {
            if let peer = self.peers[world.computer.id], !self.isMine(peer) {
                self.invite(peer, world)
            }
        }
        self.join()
    }

    /// Hands a computer of the list what it does not have yet of the facts and cards.
    private func pass(to peer: Peer, _ world: TelegramWorld) {
        let facts = self.kept.facts.filter { !peer.facts.contains($0) }
        let cards = self.kept.cards.filter { key, card in
            guard key != self.kept.me, key != peer.key, let held = peer.cards[key].flatMap(DeviceCard.init) else {
                return key != self.kept.me && key != peer.key
            }
            return DeviceCard(card).map { $0.revision > held.revision } ?? false
        }
        guard !facts.isEmpty || !cards.isEmpty else {
            return
        }
        self.send(facts, Array(cards.values), adopt: false, to: peer, world)
        self.refresh(peer, world)
    }

    private func send(_ facts: [DeviceEnvelope], _ cards: [DeviceEnvelope], adopt: Bool, was: [String] = [], to peer: Peer, _ world: TelegramWorld) {
        var parts: [(facts: [DeviceEnvelope], cards: [DeviceEnvelope])] = [([], [])]
        var size = 0
        func fits(_ envelope: DeviceEnvelope) {
            size += envelope.size
            if size > Self.frameLimit {
                parts.append(([], []))
                size = envelope.size
            }
        }
        for fact in facts {
            fits(fact)
            parts[parts.count - 1].facts.append(fact)
        }
        for card in cards {
            fits(card)
            parts[parts.count - 1].cards.append(card)
        }
        for (at, part) in parts.enumerated() {
            var list: [String: Any] = ["id": self.kept.list, "facts": part.facts.map(\.json), "cards": part.cards.map(\.json), "adopt": adopt, "part": [at + 1, parts.count]]
            if at == 0 {
                list["was"] = self.kept.was + was
                list["good"] = self.kept.good
                list["seen"] = self.kept.seen
            }
            world.connection.send(["action": "my_devices", "list": list])
        }
        peer.facts.formUnion(facts)
        for card in cards.compactMap(DeviceCard.init) {
            peer.cards[card.key] = card.envelope
        }
    }

    /// Brings a computer that is not in the phone's list into it. The phone signs nothing: a computer of the list adds
    /// it (`add`), and the phone takes the list to it. The two computers need not reach each other.
    private func invite(_ peer: Peer, _ world: TelegramWorld) {
        let id = world.computer.id
        let isWanted = self.kept.paired.contains(id)
        if self.has(peer.key) {
            // Added, here or on another device: the list shows it that, and that the phone is in. Again with every new
            // fact: the one that adds it may come after what the computers show.
            let facts = Set(self.kept.facts)
            if peer.offered != facts {
                peer.offered = facts
                self.send(self.kept.facts, Array(self.kept.cards.values), adopt: true, was: peer.list.map { [$0] } ?? [], to: peer, world)
            }
            return
        }
        // Its card, and whether it has devices of its own, come first.
        guard let card = self.kept.cards[peer.key].flatMap(DeviceCard.init), card.owner.isEmpty, peer.view != nil, peer.refreshes == nil,
              !self.kept.removals.contains(where: { $0.key == peer.key }) else {
            return
        }
        let name = self.name(of: peer.key, world.computer.displayName)
        guard isWanted else {
            // Paired before there was a list, when another computer may have added it meanwhile, or just now.
            if self.isShown || self.scanned.contains(id), world.computer.mine == nil {
                if self.scanned.remove(id) != nil {
                    self.asked.remove("mine " + peer.key)
                }
                self.ask("mine " + peer.key, DeviceQuestion(
                    text: self.say("Is \(name) yours too? Then it can open all your devices, and they can open it.", "\(name) 也是你的吗？是的话，它可以打开你的所有设备，它们也可以打开它。"),
                    choices: [
                        .init(title: self.say("Yes, It Is Mine", "是我的"), isGuarded: true) { [weak self] in self?.own(id, true) },
                        .init(title: self.say("Only This iPhone", "只连接这台 iPhone")) { [weak self] in self?.own(id, false) },
                    ]))
            }
            return
        }
        let others = peer.others(than: self.kept.me).filter { !self.has($0.key) }
        guard others.isEmpty || peer.bringsAll else {
            let mine = self.kept.devices.filter(\.isIn).map { self.name(of: $0.key, $0.name) }
            let all = AppLanguage.list(mine + [name] + others.map(\.name))
            self.ask("connect " + peer.key, DeviceQuestion(
                text: self.say("This iPhone and \(name) each have other devices. Connect all of them?\n\n\(all)", "这台 iPhone 和 \(name) 各自还有别的设备。要全部连接吗？\n\n\(all)"),
                choices: [
                    .init(title: self.say("Connect All", "全部连接")) { [weak self] in
                        self?.peers[id]?.bringsAll = true
                        self?.settle()
                    },
                    .init(title: self.say("Only These Two", "只连接这两台")) { [weak self] in self?.own(id, false) },
                ]))
            return
        }
        self.change { kept in
            kept.adding += ([peer.key] + others.map(\.key)).filter { !kept.adding.contains($0) }
            for other in others where kept.cards[other.key] == nil {
                kept.cards[other.key] = peer.cards[other.key]
            }
        }
        if let (first, through) = self.member() {
            self.add(on: first, through)
        } else if self.asked.insert("later " + peer.key).inserted {
            self.catalogue.tell(self.say("\(name) joins your other devices as soon as this iPhone reaches one of them.", "这台 iPhone 连上你的任意一台其他设备后，\(name) 就会加入。"))
        }
    }

    /// A computer of the list the phone is connected to.
    private func member(but key: String = "") -> (Peer, TelegramWorld)? {
        for world in self.catalogue.worlds {
            if let peer = self.peers[world.computer.id], peer.key != key, self.isMine(peer) {
                return (peer, world)
            }
        }
        return nil
    }

    /// Asks a computer of the list to add what the person wants in it. The card goes first: it says who that is.
    private func add(on peer: Peer, _ world: TelegramWorld) {
        for key in self.kept.adding where !peer.adds.values.contains(key) && !peer.asked.contains("add " + key) {
            guard let card = self.kept.cards[key] else {
                continue
            }
            peer.asked.insert("add " + key)
            self.send([], [card], adopt: false, to: peer, world)
            let request = UUID().uuidString
            peer.adds[request] = key
            world.connection.send(["action": "my_devices_edit", "request_id": request, "do": "add", "key": key])
        }
    }

    private func own(_ id: String, _ mine: Bool) {
        self.change { kept in
            kept.paired.removeAll(where: { $0 == id })
            if mine {
                kept.paired.append(id)
            }
        }
        if let world = self.catalogue.worlds.first(where: { $0.computer.id == id }), self.peers[id] != nil {
            world.computer.mine = mine
            world.connection.send(["action": "my_devices", "mine": mine])
        }
        self.catalogue.owned?(id, mine)
        self.settle()
        self.catalogue.remark()
    }

    /// The phone was paired with this computer by hand. It goes into one list with the phone; one that has other
    /// devices asks first (`invite`), as then the computer can open all of them.
    func paired(_ id: String) {
        guard self.load() else {
            return
        }
        self.strangers.remove(id)
        let isFirst = self.kept.list.isEmpty
        self.change { kept in
            kept.paired.removeAll(where: { $0 == id })
            if isFirst {
                kept.paired.append(id)
            }
        }
        if !isFirst {
            self.scanned.insert(id)
        }
        self.attempts = self.attempts.filter { $0.value.isRunning }
        self.settle()
    }

    // MARK: A credential from every computer of the list

    /// The computers of the list the phone has no credential for.
    private func join() {
        guard !self.kept.list.isEmpty, let own = self.card() else {
            return
        }
        for device in self.kept.devices where device.isIn && device.kind == "computer" && device.key != self.kept.me {
            guard let card = self.kept.cards[device.key].flatMap(DeviceCard.init), card.owner.isEmpty, !card.ways.isEmpty,
                  self.world(of: device.key)?.computer.isLinked != false, !self.kept.removals.contains(where: { $0.key == device.key }) else {
                continue
            }
            var attempt = self.attempts[device.key] ?? Attempt()
            guard !attempt.isRunning, !attempt.isWaiting, attempt.refusal == nil else {
                continue
            }
            attempt.isRunning = true
            self.attempts[device.key] = attempt
            let proof = Set(self.kept.join)
            let facts = proof.isEmpty ? self.kept.facts : self.kept.facts.filter { proof.contains($0.number) }
            let queue = self.catalogue.queue!
            Task { [weak self] in
                let answer = await ComputerReach.join(card, own: own, facts: facts)
                queue.async {
                    self?.joined(card, answer)
                }
            }
        }
    }

    private func joined(_ card: DeviceCard, _ answer: ComputerReach.Joined) {
        var attempt = self.attempts[card.key] ?? Attempt()
        attempt.isRunning = false
        attempt.refusal = nil
        switch answer {
        case let .joined(answer, address):
            // Not again until the phone has its entry (`computersChanged`).
            attempt.isRunning = true
            self.attempts[card.key] = attempt
            guard self.kept.devices.contains(where: { $0.isIn && $0.key == card.key }), let id = answer["device_id"] as? String, let token = answer["token"] as? String else {
                return
            }
            let host = (answer["host"] as? [String: Any]).map { Wire.ServerHost(json: $0) }
            self.catalogue.letIn?(Computer(id: id, name: answer["name"] as? String ?? card.name, addresses: [address] + card.ways.filter { $0 != address },
                                            host: host?.id, system: host?.system, key: card.key, mine: true), token, address)
            return
        case .notInList(isRemoved: false) where !attempt.isSecond:
            attempt.isSecond = true
            self.wait(Self.secondTry, for: card.key, &attempt)
        case let .notInList(isRemoved):
            attempt.refusal = isRemoved ? .removed : .startedAgain
        case .pairAgain:
            attempt.refusal = .tooLong
        case .none:
            self.wait(Self.pauses[min(attempt.failures, Self.pauses.count - 1)], for: card.key, &attempt)
            attempt.failures += 1
        }
        self.attempts[card.key] = attempt
        self.forgetList()
        self.catalogue.remark()
    }

    private func wait(_ pause: TimeInterval, for key: String, _ attempt: inout Attempt) {
        attempt.isWaiting = true
        self.catalogue.queue.asyncAfter(deadline: .now() + pause) { [weak self] in
            self?.attempts[key]?.isWaiting = false
            self?.settle()
        }
    }

    /// The phone's computers are others now, or were read when the app began.
    func computersChanged() {
        guard self.load() else {
            return
        }
        for key in self.attempts.keys where self.world(of: key)?.computer.isLinked == false {
            self.attempts[key] = nil
        }
        self.settle()
    }

    /// The network changed, or the app is in front again: a computer that did not answer may now.
    func wake() {
        guard self.load() else {
            return
        }
        for key in self.attempts.keys {
            self.attempts[key]?.isWaiting = false
        }
        self.settle()
    }

    /// The phone is in no list any more once none of its computers is paired with it and none lets it in.
    private func forgetList() {
        let computers = self.kept.devices.filter { $0.isIn && $0.kind == "computer" && $0.key != self.kept.me }.map(\.key)
        if !self.kept.list.isEmpty, computers.allSatisfy({ key in
            self.attempts[key]?.refusal != nil && !self.catalogue.worlds.contains(where: { $0.computer.key == key && !$0.computer.isLinked })
        }) {
            self.leaveList()
        }
    }

    private func leaveList() {
        self.change { kept in
            kept = Kept(me: kept.me, cards: kept.cards.filter { $0.key == kept.me }, told: kept.told)
        }
        self.attempts = [:]
        self.askAgain()
        self.catalogue.remark()
    }

    /// The phone's list is another: a computer that is not in it was not removed, but has not come along yet.
    private func askAgain() {
        self.isShown = false
        for world in self.catalogue.worlds where world.computer.mine == true {
            world.computer.mine = nil
            self.catalogue.owned?(world.computer.id, nil)
        }
    }

    // MARK: What the person decides

    /// Whether the computer or phone with this key is one of the person's devices, by the phone's list.
    func has(_ key: String?) -> Bool {
        return key != nil && self.kept.devices.contains(where: { $0.isIn && $0.key == key })
    }

    /// The device of the list with this number on Telegram's Devices screen.
    func key(of hash: Int64) -> String? {
        if let world = self.catalogue.worlds.first(where: { TelegramServer.computerHash($0.computer.id) == hash }) {
            let key = self.device(of: world)
            return self.has(key) ? key : nil
        }
        return self.kept.devices.first(where: { $0.isIn && TelegramServer.computerHash($0.key) == hash })?.key
    }

    /// Those of the list, by that number.
    var names: [Int64: String] {
        return Dictionary(self.kept.devices.filter { $0.isIn && $0.key != self.kept.me }.map { device in
            return (TelegramServer.computerHash(self.world(of: device.key)?.computer.id ?? device.key), self.name(of: device.key, device.name))
        }, uniquingKeysWith: { first, _ in first })
    }

    /// Takes a device out of the list, on every computer of it.
    func remove(_ key: String, lost: Bool) {
        guard let device = self.kept.devices.first(where: { $0.isIn && $0.key == key }) else {
            return
        }
        let brought = lost ? self.kept.devices.filter { $0.isIn && $0.key != self.kept.me && $0.key != key && ($0.by == key || $0.on == key) } : []
        let hasOthers = self.kept.devices.contains(where: { $0.isIn && $0.kind == "computer" && $0.key != key })
        guard hasOthers else {
            // The phone and this computer were all of it.
            self.leaveList()
            return
        }
        self.change { kept in
            kept.removals.removeAll(where: { $0.key == key })
            kept.removals.append(Removal(key: key, name: self.name(of: key, device.name), lost: lost))
            kept.devices.removeAll(where: { $0.key == key })
            kept.adding.removeAll(where: { $0 == key })
        }
        if self.member(but: key) == nil {
            self.catalogue.tell(self.say("\(device.name) is removed from your other devices as soon as this iPhone reaches one of them.", "这台 iPhone 连上你的任意一台其他设备后，它们就会移除 \(device.name)。"))
        }
        for other in brought {
            let name = self.name(of: other.key, other.name)
            self.ask("brought " + other.key, DeviceQuestion(
                text: self.say("\(device.name) had added \(name). Remove \(name) too?", "\(name) 是 \(device.name) 添加的。也要移除 \(name) 吗？"),
                choices: [
                    .init(title: self.say("It Is Mine", "是我的")) {},
                    .init(title: self.say("Remove", "移除"), isRemoval: true, isGuarded: true) { [weak self] in
                        self?.remove(other.key, lost: false)
                        self?.catalogue.dropped?(other.key)
                    },
                ]))
        }
        self.settle()
        self.catalogue.remark()
    }

    /// The person removed every computer from the phone: it leaves the list, and the other devices stay together.
    /// True: a computer was told, over a connection that is to last until then.
    func leave() -> Bool {
        let member = self.member()
        member?.1.connection.send(["action": "my_devices_edit", "request_id": UUID().uuidString, "do": "remove", "key": self.kept.me])
        self.leaveList()
        return member != nil
    }

    private func remove(on peer: Peer, _ world: TelegramWorld) {
        for removal in self.kept.removals where removal.key != peer.key && !peer.removals.values.contains(removal) {
            let request = UUID().uuidString
            peer.removals[request] = removal
            world.connection.send(["action": "my_devices_edit", "request_id": request, "do": "remove", "key": removal.key, "lost": removal.lost])
        }
    }

    /// A computer of the list took the removal.
    private func removed(_ removal: Removal, _ devices: [MyDevice]) {
        var lines: [String] = []
        if let unaware = devices.first(where: { $0.key == removal.key })?.unaware, !unaware.isEmpty {
            let names = AppLanguage.list(unaware)
            lines.append(self.say("\(removal.name) is removed. \(names) \(unaware.count > 1 ? "have" : "has") not confirmed it yet.", "\(removal.name) 已移除。\(names) 还没有确认。"))
        }
        if removal.lost {
            lines.append(self.say("If someone could run something on a computer with \(removal.name), remove that computer too and pair it again.", "如果有人可能用 \(removal.name) 在某台电脑上运行过东西，把那台电脑也移除，再重新配对。"))
        }
        if !lines.isEmpty {
            self.catalogue.tell(lines.joined(separator: "\n\n"))
        }
    }

    /// What only the person can say: whether a device that a removed one had added, or removed, is theirs, and whether
    /// a computer takes the place of the one that was there before.
    private func ask(_ peer: Peer, _ world: TelegramWorld) {
        for question in peer.questions {
            if question["t"] as? String == "again", let of = question["of"] as? String, let name = question["name"] as? String {
                let answer = { [weak self] (yes: Bool) in
                    self?.send(["do": yes ? "yes" : "no", "of": of], to: world.computer.id)
                }
                self.ask("again " + of, DeviceQuestion(
                    text: self.say("\(name) was here before. Replace the old entry?\n\nIts projects go on with the new connection. If these are two user accounts on one computer, keep both.", "\(name) 之前就在这里。替换旧的条目吗？\n\n它的项目会继续使用新的连接。如果是同一台电脑上的两个用户账户，请两个都保留。"),
                    choices: [
                        .init(title: self.say("Keep Both", "都保留")) { answer(false) },
                        .init(title: self.say("Replace", "替换"), isGuarded: true) { answer(true) },
                    ]))
                continue
            }
            guard let of = question["of"] as? String, let type = question["t"] as? String, type == "add" || type == "remove", let key = question["id"] as? String else {
                continue
            }
            let (by, on) = (question["by"] as? String ?? "", question["on"] as? String ?? "")
            let isBy = !self.has(by)
            let (name, removed) = (self.name(of: key), self.name(of: isBy ? by : on))
            let place = isBy && !on.isEmpty && on != by ? self.name(of: on) : nil
            let answer = { [weak self] (yes: Bool) in
                self?.send(["do": yes ? "yes" : "no", "of": of], to: world.computer.id)
            }
            let text = type == "add"
                ? self.say("\(removed), which you removed, had added \(name)\(place.map { " on " + $0 } ?? ""). Is \(name) yours?", "你移除的 \(removed) 之前\(place.map { "在 \($0) 上" } ?? "")添加了 \(name)。\(name) 是你的吗？")
                : self.say("\(removed), which you removed, had removed \(name)\(place.map { " on " + $0 } ?? ""). Is \(name) yours?", "你移除的 \(removed) 之前\(place.map { "在 \($0) 上" } ?? "")移除了 \(name)。\(name) 是你的吗？")
            self.ask("fact " + of, DeviceQuestion(text: text, choices: [
                .init(title: self.say("Not Mine", "不是我的")) { answer(false) },
                .init(title: self.say("Yes, It Is Mine", "是我的"), isGuarded: true) { answer(true) },
            ]))
        }
    }

    private func send(_ edit: [String: Any], to id: String) {
        self.catalogue.worlds.first(where: { $0.computer.id == id })?.connection.send(edit.merging(["action": "my_devices_edit", "request_id": UUID().uuidString]) { $1 })
    }

    /// Each of them is told once.
    private func news(_ news: [[String: Any]]) {
        defer { self.isNew = false }
        for item in news {
            guard let of = item["of"] as? String, !self.kept.told.contains(of) else {
                continue
            }
            let told = { [weak self] () -> Void in
                self?.change { $0.told = Array(($0.told + [of]).suffix(200)) }
            }
            guard !self.isNew, let key = item["id"] as? String, key != self.kept.me, item["by"] as? String != self.kept.me else {
                told()
                continue
            }
            let name = self.name(of: key)
            let done = DeviceQuestion.Choice(title: self.say("OK", "好"), run: told)
            switch item["t"] as? String {
            case "added" where self.has(key):
                let place = self.name(of: item["on"] as? String ?? "")
                self.ask("news " + of, DeviceQuestion(text: self.say("\(name) was added on \(place).", "在 \(place) 上添加了 \(name)。"), choices: [
                    .init(title: self.say("Not Yours? Remove", "不是你的？移除"), isRemoval: true, isGuarded: true) { [weak self] in
                        told()
                        self?.remove(key, lost: false)
                        self?.catalogue.dropped?(key)
                    },
                    done,
                ]))
            case "kept_out" where !self.has(key):
                self.ask("news " + of, DeviceQuestion(text: self.say("\(name) was kept out: a device you removed had added it.", "\(name) 没有加入：它是你移除的设备添加的。"), choices: [
                    .init(title: self.say("It Is Mine", "是我的"), isGuarded: true) { [weak self] in
                        told()
                        if let self, let (_, world) = self.member() {
                            self.send(["do": "yes", "of": of], to: world.computer.id)
                        }
                    },
                    done,
                ]))
            default:
                told()
            }
        }
    }

    /// Asks once in a run of the app, one question after another.
    private func ask(_ id: String, _ question: DeviceQuestion) {
        guard self.asked.insert(id).inserted else {
            return
        }
        self.questions.append(question)
        if self.questions.count == 1 {
            self.next()
        }
    }

    private func next() {
        guard let question = self.questions.first else {
            return
        }
        self.catalogue.asks?(DeviceQuestion(text: question.text, choices: question.choices.map { choice in
            DeviceQuestion.Choice(title: choice.title, isRemoval: choice.isRemoval, isGuarded: choice.isGuarded) { [weak self] in
                self?.catalogue.queue.async {
                    guard let self, !self.questions.isEmpty else {
                        return
                    }
                    self.questions.removeFirst()
                    choice.run()
                    self.next()
                }
            }
        }))
    }

    // MARK: What the screens show

    private func say(_ english: String, _ chinese: String) -> String {
        return AppLanguage.isChinese ? chinese : english
    }

    private func name(of key: String, _ other: String = "") -> String {
        if key == self.kept.me {
            return ThisPhone.name
        }
        if let world = self.world(of: key), world.computer.customName != nil {
            return self.catalogue.name(of: world)
        }
        let shown = self.peers.values.lazy.compactMap { $0.view?.first(where: { $0.key == key })?.name }.first(where: { !$0.isEmpty })
        let found = shown ?? self.kept.devices.first(where: { $0.key == key })?.name ?? self.kept.cards[key].flatMap(DeviceCard.init)?.name ?? other
        return found.isEmpty ? self.say("Another device", "另一台设备") : found
    }

    /// The phone's entry of this device. One that has not proved a key to the phone is known by its permanent id.
    private func world(of key: String) -> TelegramWorld? {
        let label = self.kept.cards[key].flatMap(DeviceCard.init)?.label
        return self.catalogue.worlds.first(where: { $0.computer.key == key || self.peers[$0.computer.id]?.key == key })
            ?? self.catalogue.worlds.first(where: { $0.computer.key == nil && $0.computer.host != nil && $0.computer.host == label })
    }

    /// The key of this entry's device.
    private func device(of world: TelegramWorld) -> String? {
        return self.peers[world.computer.id]?.key ?? world.computer.key ?? self.kept.devices.first(where: { self.world(of: $0.key) === world })?.key
    }

    /// A device of the list the phone has no entry for.
    struct Other {
        let device: MyDevice
        let state: String
        let note: String
    }

    /// The person's devices the phone does not open: other phones, and computers it has no way to.
    var others: [Other] {
        return self.catalogue.worlds.contains(where: \.isDemo) ? [] : self.kept.devices.filter { device in
            device.isIn && device.key != self.kept.me && self.world(of: device.key) == nil
        }.map { device in
            let name = self.name(of: device.key, device.name)
            if device.kind != "computer" {
                return Other(device: device, state: device.on.isEmpty ? self.say("Your device", "你的设备") : self.say("Added on \(self.name(of: device.on))", "在 \(self.name(of: device.on)) 上添加"), note: "")
            }
            switch self.attempts[device.key]?.refusal {
            case .startedAgain:
                return Other(device: device, state: self.say("Not connected", "未连接"), note: self.say("\(name) has left your devices. Pair it again or remove it.", "\(name) 已离开你的设备，请重新配对或移除。"))
            case .removed:
                return Other(device: device, state: self.say("Not connected", "未连接"), note: self.say("This iPhone was removed from your devices. Pair it with \(name) again.", "这台 iPhone 已从你的设备中移除。请与 \(name) 重新配对。"))
            case .tooLong:
                return Other(device: device, state: self.say("Not connected", "未连接"), note: self.say("This iPhone was not used for 30 days. Pair it with \(name) again.", "这台 iPhone 已有 30 天没有使用。请与 \(name) 重新配对。"))
            case nil where self.kept.cards[device.key].flatMap(DeviceCard.init)?.ways.contains(where: { $0.hasPrefix("https:") }) == true:
                // Over https it is reached from anywhere, so nothing there is to be turned on.
                return Other(device: device, state: self.say("Not connected", "未连接"), note: self.say("\(name) is off or cannot be reached now.", "\(name) 没开，或现在连不上。"))
            case nil:
                return Other(device: device, state: self.say("Not reachable from here", "从这里连不上"), note: self.say("Turn on Anywhere on \(name), or come to the same Wi-Fi.", "请在 \(name) 上开启“任何地方”，或连到同一个 Wi-Fi。"))
            }
        }
    }

    /// What a computer's own screen says of its place in the list; nil: nothing to say.
    func note(of world: TelegramWorld) -> String? {
        let computer = world.computer
        if self.strangers.contains(computer.id) {
            return self.say("This is a copy of the computer, or it was repaired. Pair it again.", "这是那台电脑的副本，或者它维修过。请重新配对。")
        }
        guard !computer.isLinked else {
            return nil
        }
        if computer.mine == false {
            return self.say("Only this iPhone connects to it.", "只有这台 iPhone 连接它。")
        }
        if computer.profileLabel == "Dev" {
            return nil    // The development version is in nobody's list.
        }
        if let abilities = world.abilities, !abilities.contains("device_keys") {
            return self.say("Update OpenProgram on this computer to join it to your devices.", "更新这台电脑上的 OpenProgram，它才能加入你的设备。")
        }
        if self.kept.paired.contains(computer.id), !self.kept.list.isEmpty, !self.has(self.device(of: world)) {
            return self.say("It joins your other devices as soon as this iPhone reaches one of them.", "这台 iPhone 连上你的任意一台其他设备后，它就会加入。")
        }
        return nil
    }
}
