import Foundation

/// A computer whose conversations the phone shows: one it is paired with, or
/// one linked to such a computer. The credential is not here: it lives in
/// the Keychain, under `id`.
struct Computer: Codable, Identifiable, Equatable {
    static let demoID = "demo"

    /// A way to the computer through another of the phone's: `machine` is what
    /// that one calls it.
    struct Passage: Codable, Equatable {
        let computer: String
        let machine: String
    }

    /// The device id the computer gave this phone when it paired first, or
    /// one made for a linked computer. What the phone keeps is under it.
    let id: String
    var name: String
    /// An optional local display name chosen by the user on this phone.
    var customName: String?
    /// Every address the pairing link named, as origins (`http://10.0.0.5:18100`,
    /// `https://x.ts.net`). None: the phone is not paired with it itself.
    var addresses: [String]
    /// The computer's permanent id; nil until it said it, or for a Worker that has none.
    var host: String?
    var system: String?
    var version: String?
    var passages: [Passage]
    /// It has proved to the phone that it is the one that gave the credential
    /// (`ComputerRoute.proves`).
    var proves = false
    /// Its device key, once it proved it over this pairing (`DeviceKey`); nil: not yet, or an older OpenProgram.
    var key: String?
    /// Whether it is one of the person's own devices; nil: nobody has said.
    var mine: Bool?

    init(id: String, name: String, customName: String? = nil, addresses: [String], host: String? = nil, system: String? = nil, version: String? = nil, passages: [Passage] = [], key: String? = nil, mine: Bool? = nil) {
        self.id = id
        self.name = name
        self.customName = Self.normalizeCustomName(customName)
        self.addresses = addresses
        self.host = host
        self.system = system
        self.version = version
        self.passages = passages
        self.key = key
        self.mine = mine
    }

    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        self.id = try values.decode(String.self, forKey: .id)
        self.name = try values.decode(String.self, forKey: .name)
        self.customName = Self.normalizeCustomName(try values.decodeIfPresent(String.self, forKey: .customName))
        self.addresses = try values.decode([String].self, forKey: .addresses)
        self.host = try values.decodeIfPresent(String.self, forKey: .host)
        self.system = try values.decodeIfPresent(String.self, forKey: .system)
        self.version = try values.decodeIfPresent(String.self, forKey: .version)
        // An app from before had one computer at a time and no passages.
        self.passages = try values.decodeIfPresent([Passage].self, forKey: .passages) ?? []
        self.proves = try values.decodeIfPresent(Bool.self, forKey: .proves) ?? false
        self.key = try values.decodeIfPresent(String.self, forKey: .key)
        self.mine = try values.decodeIfPresent(Bool.self, forKey: .mine)
    }

    /// The demo shows one computer; its pictures for a review show several.
    var isDemo: Bool {
        return id == Computer.demoID || id.hasPrefix(Computer.demoID + ".")
    }

    /// Only known through another computer: the phone has no credential for it.
    var isLinked: Bool {
        return addresses.isEmpty && !isDemo
    }

    var profileLabel: String? {
        guard !isDemo else { return nil }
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

    static let maxCustomNameLength = 64

    static func normalizeCustomName(_ raw: String?) -> String? {
        guard let raw else { return nil }
        let singleLine = raw
            .replacingOccurrences(of: "\r", with: " ")
            .replacingOccurrences(of: "\n", with: " ")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        guard !singleLine.isEmpty else { return nil }
        return String(singleLine.prefix(Self.maxCustomNameLength)).trimmingCharacters(in: .whitespacesAndNewlines)
    }

    var defaultDisplayName: String {
        guard !isDemo else { return name }
        if let profile = profileLabel,
           !name.hasSuffix("(\(profile))"),
           !name.lowercased().hasSuffix("(\(profile.lowercased()))") {
            return "\(name) (\(profile))"
        }
        return name
    }

    var displayName: String {
        guard !isDemo else { return name }
        if let custom = Self.normalizeCustomName(customName) {
            return custom
        }
        return defaultDisplayName
    }

    var appLabel: String {
        guard !isDemo else { return "OpenProgram Demo" }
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

/// The phone's computers, and what changes which of them there are. A computer
/// is one entry however often it was paired and however many ways lead to it:
/// it is known by its device key, and before it proved one by its permanent id.
struct ComputerList: Equatable {
    /// A computer linked to one of the phone's, as that one lists it.
    struct Machine: Equatable {
        let id: String
        let name: String
        let host: String?
        let system: String?
    }

    /// What the credentials have to follow: entries that are gone, and one
    /// whose credential is now another's.
    struct Change: Equatable {
        var gone: [String] = []
        var moved: (from: String, to: String)?
        /// The entry two became.
        var stays: String?

        static func == (a: Change, b: Change) -> Bool {
            return a.gone == b.gone && a.moved?.from == b.moved?.from && a.moved?.to == b.moved?.to && a.stays == b.stays
        }
    }

    var computers: [Computer] = []
    /// The computers the person removed, by a paired computer that may list
    /// them as linked and their permanent id there (or what that one calls
    /// them): its list does not bring them back.
    var dismissed: Set<String> = []

    private func index(_ id: String) -> Int? {
        return self.computers.firstIndex(where: { $0.id == id })
    }

    private static func keys(_ machine: Machine, through computer: String) -> Set<String> {
        return Set([machine.host, machine.id].compactMap { $0 }.map { computer + "/" + $0 })
    }

    /// The introduction and the key proof can arrive separately. When
    /// multiple keys share a host id, only a matching key can merge entries.
    private func match(_ computer: Computer) -> Int? {
        if let key = computer.key, let known = self.computers.firstIndex(where: { $0.id != computer.id && $0.key == key }) {
            return known
        }
        guard let host = computer.host, !self.hasConflictingKeys(host) else { return nil }
        return self.computers.firstIndex {
            $0.id != computer.id && $0.host == host && ($0.key == nil || computer.key == nil)
        }
    }

    /// A copy of the data folder can have the same host id. Its passage
    /// does not prove which of the two device keys would answer there.
    func hasConflictingKeys(_ host: String?) -> Bool {
        guard let host else { return false }
        return Set(self.computers.compactMap { $0.host == host ? $0.key : nil }).count > 1
    }

    /// The phone was paired with a computer: the entry of one it knows gets
    /// the new addresses. Returns the id its credential belongs under.
    mutating func pair(_ computer: Computer) -> String {
        self.computers.removeAll(where: \.isDemo)
        if let host = computer.host {
            self.dismissed = self.dismissed.filter { !$0.hasSuffix("/" + host) }
        }
        if let known = self.index(computer.id) ?? self.match(computer) {
            self.computers[known].name = computer.name
            if let incomingCustom = Computer.normalizeCustomName(computer.customName) {
                self.computers[known].customName = incomingCustom
            }
            self.computers[known].addresses = computer.addresses
            self.computers[known].host = computer.host ?? self.computers[known].host
            self.computers[known].system = computer.system ?? self.computers[known].system
            // A new credential, perhaps of an older OpenProgram than before.
            self.computers[known].proves = false
            // Whose key it has now it proves on the new pairing.
            self.computers[known].key = computer.key
            self.computers[known].mine = computer.mine
            return self.computers[known].id
        }
        self.computers.append(computer)
        return computer.id
    }

    /// A connected computer said who it is. Two entries that turn out to be
    /// one computer become the older of them, with the credential that has
    /// just worked. `key`: the device key it proved.
    mutating func learn(_ id: String, host: String? = nil, name: String? = nil, system: String? = nil, version: String? = nil, key: String? = nil) -> Change {
        guard let at = self.index(id) else {
            return Change()
        }
        self.computers[at].host = host ?? self.computers[at].host
        self.computers[at].system = system ?? self.computers[at].system
        self.computers[at].version = version ?? self.computers[at].version
        self.computers[at].key = key ?? self.computers[at].key
        if let name, !name.isEmpty {
            self.computers[at].name = name
        }
        guard let other = self.match(self.computers[at]) else {
            return Change()
        }
        let (stays, goes) = (min(at, other), max(at, other))
        var change = Change(gone: [self.computers[goes].id], stays: self.computers[stays].id)
        if !self.computers[at].isLinked && at != stays {
            change.moved = (self.computers[at].id, self.computers[stays].id)
        } else if self.computers[at].isLinked && !self.computers[other].isLinked && other != stays {
            change.moved = (self.computers[other].id, self.computers[stays].id)
        }
        let left = self.computers[goes]
        self.computers[stays].name = self.computers[at].name
        self.computers[stays].customName = self.computers[stays].customName ?? left.customName
        self.computers[stays].system = self.computers[at].system
        self.computers[stays].version = self.computers[at].version
        self.computers[stays].proves = self.computers[stays].proves || left.proves
        self.computers[stays].host = self.computers[at].host ?? left.host
        self.computers[stays].key = self.computers[at].key ?? left.key ?? self.computers[stays].key
        self.computers[stays].mine = self.computers[stays].mine ?? left.mine
        for address in left.addresses where !self.computers[stays].addresses.contains(address) {
            self.computers[stays].addresses.append(address)
        }
        for passage in left.passages where !self.computers[stays].passages.contains(passage) {
            self.computers[stays].passages.append(passage)
        }
        self.computers.remove(at: goes)
        self.settle(&change)
        return change
    }

    /// The computer proved that it is the one that gave the credential.
    mutating func prove(_ id: String) {
        if let at = self.index(id) {
            self.computers[at].proves = true
        }
    }

    /// The person said whether the computer is one of their own; nil: they are to be asked.
    mutating func own(_ id: String, _ mine: Bool?) {
        if let at = self.index(id) {
            self.computers[at].mine = mine
        }
    }

    /// Gives a paired or linked computer a local display name on this phone; nil or empty restores its default name.
    @discardableResult
    mutating func rename(_ id: String, to name: String?) -> Bool {
        guard let at = self.index(id), !self.computers[at].isDemo else {
            return false
        }
        let normalized = Computer.normalizeCustomName(name)
        let target = (normalized == self.computers[at].defaultDisplayName) ? nil : normalized
        guard self.computers[at].customName != target else {
            return false
        }
        self.computers[at].customName = target
        return true
    }

    /// The newest card of a computer the phone is paired with names these ways to it. A new one is tried as well. One
    /// it does not name any more goes once the computer has proved itself at another, `answering`.
    mutating func move(_ key: String, to ways: [String], answering: String?) {
        guard !ways.isEmpty, let at = self.computers.firstIndex(where: { $0.key == key && !$0.isLinked }) else {
            return
        }
        let held = self.computers[at].addresses
        let kept = held.filter { answering == nil || $0 == answering || ways.contains($0) }
        self.computers[at].addresses = kept + ways.filter { !kept.contains($0) }
    }

    /// The computers linked to one of the phone's, from its own list: each is
    /// one of the phone's too, reached through it.
    mutating func link(through id: String, _ machines: [Machine]) -> Change {
        guard let own = self.index(id) else {
            return Change()
        }
        let ownHost = self.computers[own].host
        var held: [Computer.Passage] = []
        for machine in machines where machine.host == nil || machine.host != ownHost {
            let passage = Computer.Passage(computer: id, machine: machine.id)
            if self.hasConflictingKeys(machine.host) {
                // Keep an existing association dormant. A list without the
                // key cannot move it to either computer or create a new one.
                if self.computers.contains(where: { $0.host == machine.host && $0.passages.contains(passage) }) {
                    held.append(passage)
                }
                continue
            }
            held.append(passage)
            // The computer can reuse a name between two lists. A passage
            // belongs to only one host, even if the previous one is paired too.
            let hostMatch = machine.host.flatMap { host in self.computers.firstIndex { $0.host == host } }
            let previous = self.computers.firstIndex { $0.id != id && $0.passages.contains(passage) }
            var known = hostMatch ?? previous
            if let previous, let host = machine.host, let old = self.computers[previous].host, old != host {
                known = hostMatch
            }
            if let previous, previous != known {
                self.computers[previous].passages.removeAll { $0 == passage }
            }
            if let known {
                if !self.computers[known].passages.contains(passage) {
                    self.computers[known].passages.append(passage)
                }
                if self.computers[known].isLinked {
                    self.computers[known].name = machine.name
                    self.computers[known].host = self.computers[known].host ?? machine.host
                }
            } else if self.dismissed.isDisjoint(with: Self.keys(machine, through: id)) {
                // A paired computer keeps its local id after a host change.
                // Even entries leaving in this update still own their chats.
                let base = "via-" + (machine.host ?? id + "-" + machine.id).replacingOccurrences(of: "/", with: "_")
                var made = base
                var suffix = 1
                while self.index(made) != nil {
                    made = base + "-" + String(suffix)
                    suffix += 1
                }
                self.computers.append(Computer(id: made, name: machine.name, addresses: [], host: machine.host, system: machine.system, passages: [passage]))
            }
        }
        // One that was unlinked there and is linked again is new.
        let listed = machines.reduce(into: Set<String>()) { $0.formUnion(Self.keys($1, through: id)) }
        self.dismissed = self.dismissed.filter { !$0.hasPrefix(id + "/") || listed.contains($0) }
        for at in self.computers.indices {
            self.computers[at].passages.removeAll(where: { $0.computer == id && !held.contains($0) })
        }
        var change = Change()
        self.settle(&change)
        return change
    }

    /// The person removed a computer. It does not come back as a linked one.
    mutating func remove(_ id: String) -> Change {
        guard let at = self.index(id) else {
            return Change()
        }
        let removed = self.computers.remove(at: at)
        self.dismissed.formUnion(removed.passages.map { $0.computer + "/" + $0.machine })
        if let host = removed.host {
            self.dismissed.formUnion(self.computers.filter { !$0.isLinked }.map { $0.id + "/" + host })
        }
        self.dismissed = self.dismissed.filter { !$0.hasPrefix(id + "/") }
        var change = Change(gone: [id])
        self.settle(&change)
        return change
    }

    /// The computer itself said that it does not accept the phone any more. A linked
    /// computer is still reached through the other one.
    mutating func refuse(_ id: String) -> Change {
        guard let at = self.index(id), !self.computers[at].isLinked else {
            return Change()
        }
        var change = Change()
        self.computers[at].addresses = []
        if self.computers[at].passages.isEmpty {
            change.gone = [id]
            self.computers.remove(at: at)
        }
        self.settle(&change)
        return change
    }

    /// The computers that are gone with one: those the phone reaches through it alone.
    /// `refused`: it said so itself, and is still reached through another one it is linked to.
    func gone(with id: String, refused: Bool = false) -> [String] {
        var after = self
        return (refused ? after.refuse(id) : after.remove(id)).gone.filter { $0 != id }
    }

    /// Takes out the passages through computers that are gone, and the
    /// computers no way leads to.
    private mutating func settle(_ change: inout Change) {
        while true {
            let open = Set(self.computers.filter { !$0.isLinked }.map(\.id))
            for at in self.computers.indices {
                self.computers[at].passages.removeAll(where: { !open.contains($0.computer) })
            }
            let lost = self.computers.filter { $0.isLinked && $0.passages.isEmpty }.map(\.id)
            if lost.isEmpty {
                return
            }
            change.gone += lost
            self.computers.removeAll(where: { lost.contains($0.id) })
        }
    }

    /// Every way to a computer, the direct ones first. `credential` gives the
    /// phone's own for a paired computer: a passage is entered with that of
    /// the computer it goes through.
    func routes(of computer: Computer, credential: (String) -> String?) -> [ComputerRoute] {
        var routes: [ComputerRoute] = []
        if !computer.addresses.isEmpty, let token = credential(computer.id) {
            routes = ComputerReach.ordered(computer.addresses).map { ComputerRoute(base: $0, token: token, through: nil, proves: computer.proves, isBound: computer.key != nil) }
        }
        guard !computer.passages.isEmpty, !self.hasConflictingKeys(computer.host) else { return routes }
        for passage in computer.passages {
            if let through = self.computers.first(where: { $0.id == passage.computer }), !through.isLinked, let token = credential(through.id),
               let machine = passage.machine.addingPercentEncoding(withAllowedCharacters: .alphanumerics.union(CharacterSet(charactersIn: "-._~"))) {
                routes += ComputerReach.ordered(through.addresses).map { ComputerRoute(base: $0 + "/via/" + machine, token: token, through: through.id, origin: $0, expectedHost: computer.host, proves: through.proves, isBound: through.key != nil) }
            }
        }
        return routes
    }
}
