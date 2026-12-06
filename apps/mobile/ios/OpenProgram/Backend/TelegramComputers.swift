import Foundation
import MtProtoKit
import TelegramApi

/// Telegram's Devices screen lists where the account is signed in, signs one
/// out, and links another by scanning the code it shows. Here those are this
/// phone and the computers it is paired with: the phone is the current
/// session, a computer is a session whose device is the computer's name,
/// ending one forgets the computer, and Link Desktop Device scans a
/// computer's pairing code (Patches/Modules/QrCodeUI.patch hands the link
/// over as the token). The computer paired last is the one in use.
extension TelegramServer {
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
        @MainActor func session(_ computer: Computer, now: Int32) -> Api.Authorization {
            let store = ComputerStore.shared
            let used = store.lastUsed(computer.id).map { Int32($0.timeIntervalSince1970) } ?? now
            // Bits 3 and 4: it takes no secret chats and no calls.
            return .authorization(.init(flags: bits(3, 4), hash: hash(computer), deviceModel: computer.displayName, platform: "", systemVersion: "", apiId: 0, appName: computer.appLabel, appVersion: "", dateCreated: used, dateActive: computer.id == store.currentID ? now : used, ip: "", country: "", region: ""))
        }
        @MainActor func phone(now: Int32) -> Api.Authorization {
            // The device and system as Telegram's own client names them.
            let environment = MTApiEnvironment(deviceModelName: nil)
            let version = (Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String) ?? ""
            return .authorization(.init(flags: bits(0, 3, 4), hash: 0, deviceModel: environment.deviceModel ?? "iPhone", platform: "iOS", systemVersion: environment.systemVersion ?? "", apiId: 0, appName: "OpenProgram iOS", appVersion: version, dateCreated: now, dateActive: now, ip: "", country: "", region: ""))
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

        self.on("account.getAuthorizations") { _, reply in
            answer(reply) { store, now in
                let sessions = [phone(now: now)] + store.computers.map { session($0, now: now) }
                return .value(TelegramResponse.data(Api.account.Authorizations.authorizations(.init(authorizationTtlDays: 180, authorizations: sessions))))
            }
        }
        self.on("account.resetAuthorization") { request, reply in
            let asked = request.int64("hash")
            answer(reply) { store, _ in
                guard let computer = store.computers.first(where: { hash($0) == asked }) else {
                    return .error(400, "HASH_INVALID")
                }
                store.forget(computer.id)
                return yes
            }
        }
        self.on("auth.resetAuthorizations") { _, reply in
            answer(reply) { store, _ in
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
                    try await store.pair(link: link)
                } catch PairingError.refused {
                    return .error(400, "AUTH_TOKEN_EXPIRED")
                } catch {
                    return .error(400, "AUTH_TOKEN_INVALID")
                }
                guard let computer = store.current else {
                    return .error(400, "AUTH_TOKEN_INVALID")
                }
                return .value(TelegramResponse.data(session(computer, now: now)))
            }
        }
    }
}
