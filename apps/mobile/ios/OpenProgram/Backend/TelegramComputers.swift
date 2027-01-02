import Foundation
import MtProtoKit
import TelegramApi

/// Telegram's Devices screen lists where the account is signed in, signs one
/// out, and links another by scanning the code it shows. Here those are this
/// phone and the computers it is paired with: the phone is the current
/// session, a computer is a session whose device is the computer's name,
/// ending one forgets the computer, and Link Desktop Device scans a
/// computer's pairing code (Patches/Modules/QrCodeUI.patch hands the link
/// over as the token). All of them are in use at once: a session says whether
/// its computer is connected, how it is reached and what it is too old for.
/// The person's other devices (`MyDevices`), as an iPad, are sessions too.
extension TelegramServer {
    /// What a computer's session says beside its name.
    struct Standing {
        /// As everywhere, with a number where two have the same one.
        var name: String?
        var state = ""
        var way = ""
        var note = ""
    }

    /// By computer.
    private func standings() -> [String: Standing] {
        let zh = AppLanguage.isChinese
        let worlds = self.catalogue.worlds
        let names = Dictionary(uniqueKeysWithValues: worlds.map { ($0.computer.id, self.catalogue.name(of: $0)) })
        let hosts = Set(worlds.compactMap(\.computer.host))
        return Dictionary(uniqueKeysWithValues: worlds.map { world in
            var standing = Standing(name: names[world.computer.id], state: self.catalogue.state(of: world))
            let through = world.connection.target?.through ?? (world.computer.addresses.isEmpty ? world.computer.passages.first?.computer : nil)
            if let through {
                let name = names[through] ?? through
                standing.way = zh ? "经由 \(name)" : "through \(name)"
            } else if world.isHere, let address = world.connection.target?.base {
                standing.way = ComputerReach.isLocal(address) ? (zh ? "本地网络" : "Local network") : (zh ? "远程地址" : "Remote address")
            }
            var notes = [self.catalogue.devices.note(of: world)].compactMap { $0 }
            if world.abilities != nil, world.computer.host == nil {
                notes.append(zh ? "更新这台电脑上的 OpenProgram，才能合并它的项目。" : "Update OpenProgram on this computer to merge its projects.")
            }
            if world.hidesLinked {
                notes.append(zh ? "更新这台电脑上的 OpenProgram，才能连接与它相连的电脑。" : "Update OpenProgram on this computer to reach the computers linked to it.")
            }
            let missing = world.found.filter { found in found.host.map { !hosts.contains($0) } ?? true }.map(\.name)
            if !missing.isEmpty {
                let list = AppLanguage.list(missing)
                notes.append(zh ? "这台电脑还发现了 \(list)。在电脑上连接它，或用手机与它配对后，才会显示在这里。" : "This computer also found \(list). Link it there or pair this phone with it to see it here.")
            }
            standing.note = notes.joined(separator: "\n")
            return (world.computer.id, standing)
        })
    }

    static func computerHash(_ id: String) -> Int64 {
        var value: UInt64 = 0xcbf29ce484222325
        for byte in id.utf8 {
            value = (value ^ UInt64(byte)) &* 0x100000001b3
        }
        let hash = Int64(bitPattern: value)
        return hash == 0 ? 1 : hash
    }

    func registerComputers() {
        /// The number Telegram knows a computer's session by: never 0, which
        /// is the current session's.
        func hash(_ computer: Computer) -> Int64 {
            return TelegramServer.computerHash(computer.id)
        }
        func session(_ computer: Computer, _ standing: Standing?, now: Int32) -> Api.Authorization {
            let standing = standing ?? Standing()
            // Bits 3 and 4: it takes no secret chats and no calls.
            return .authorization(.init(flags: bits(3, 4), hash: hash(computer), deviceModel: standing.name ?? computer.displayName, platform: computer.system ?? "", systemVersion: "", apiId: 0, appName: computer.appLabel, appVersion: computer.version ?? "", dateCreated: now, dateActive: now, ip: standing.note, country: standing.way, region: standing.state))
        }
        @MainActor func phone(now: Int32) -> Api.Authorization {
            // The device and system as Telegram's own client names them, with any user-chosen phone name.
            let environment = MTApiEnvironment(deviceModelName: nil)
            let version = (Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String) ?? ""
            return .authorization(.init(flags: bits(0, 3, 4), hash: 0, deviceModel: ThisPhone.name, platform: "iOS", systemVersion: environment.systemVersion ?? "", apiId: 0, appName: "OpenProgram iOS", appVersion: version, dateCreated: now, dateActive: now, ip: "", country: "", region: ""))
        }
        func session(_ other: MyDevices.Other, now: Int32) -> Api.Authorization {
            let device = other.device
            return .authorization(.init(flags: bits(3, 4), hash: TelegramServer.computerHash(device.key), deviceModel: device.name, platform: device.system, systemVersion: "", apiId: 0, appName: device.kind == "phone" ? "OpenProgram iOS" : "OpenProgram", appVersion: "", dateCreated: now, dateActive: now, ip: other.note, country: "", region: other.state))
        }
        let queue = self.queue
        func answer(_ reply: @escaping Reply, _ make: @escaping @MainActor (ComputerStore, Int32) async -> TelegramAnswer) {
            Task { @MainActor in
                let answer = await make(ComputerStore.shared, Int32(Date().timeIntervalSince1970))
                queue.async {
                    reply(answer)
                }
            }
        }
        let yes = TelegramAnswer.value(TelegramResponse.data(Api.Bool.boolTrue))

        self.on("account.getAuthorizations") { [weak self] _, reply in
            let standings = self?.standings() ?? [:]
            let others = self?.catalogue.devices.others ?? []
            answer(reply) { store, now in
                let sessions = [phone(now: now)] + store.computers.map { session($0, standings[$0.id], now: now) } + others.map { session($0, now: now) }
                return .value(TelegramResponse.data(Api.account.Authorizations.authorizations(.init(authorizationTtlDays: 180, authorizations: sessions))))
            }
        }
        self.on("account.resetAuthorization") { [weak self] request, reply in
            let asked = request.int64("hash")
            guard let devices = self?.catalogue.devices else {
                return
            }
            let removed = devices.key(of: asked)
            if let removed {
                // From all of the person's devices.
                devices.remove(removed, lost: TelegramGlance.takeLost(asked))
            }
            answer(reply) { store, _ in
                guard let computer = store.computers.first(where: { hash($0) == asked }) else {
                    return removed == nil ? .error(400, "HASH_INVALID") : yes
                }
                store.forget(computer.id, isTold: removed != nil)
                return yes
            }
        }
        self.on("auth.resetAuthorizations") { [weak self] _, reply in
            let isTold = self?.catalogue.devices.leave() ?? false
            answer(reply) { store, _ in
                if isTold {
                    try? await Task.sleep(nanoseconds: 1_000_000_000)
                }
                for computer in store.computers {
                    store.forget(computer.id)
                }
                return yes
            }
        }
        self.on("auth.acceptLoginToken") { request, reply in
            let link = (request["token"] as? Data).flatMap { String(data: $0, encoding: .utf8) } ?? ""
            answer(reply) { store, now in
                do {
                    return .value(TelegramResponse.data(session(try await store.pair(link: link), nil, now: now)))
                } catch PairingError.notALink {
                    return .error(400, "AUTH_TOKEN_INVALID")
                } catch PairingError.refused {
                    return .error(400, "AUTH_TOKEN_EXPIRED")
                } catch PairingError.notStored {
                    return .error(400, "AUTH_TOKEN_ALREADY_ACCEPTED")
                } catch {
                    // One that Telegram has no name for: the code may do later.
                    return .error(400, "AUTH_TOKEN_UNREACHABLE")
                }
            }
        }
    }
}
