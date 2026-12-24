import Foundation
import MtProtoKit
import SwiftSignalKit
import TelegramCore

/// What a call is answered with: a value of Telegram's API as a server writes
/// it, or the error a server would send.
enum TelegramAnswer {
    case value(Data)
    case error(Int32, String)

    static let notImplemented = TelegramAnswer.error(400, "METHOD_INVALID")
}

/// Telegram's network engine (`NetworkEngine`), with OpenProgram in the place
/// of Telegram's datacenters: a session hands every call to `TelegramServer`
/// and gives Telegram the answer, and the server pushes updates back through
/// the session the way a datacenter does.
final class OpenProgramNetworkEngine: NetworkEngine {
    let kind: NetworkEngineKind = .rust
    private let server: TelegramServer

    init(server: TelegramServer) {
        self.server = server
    }

    func makeSession(datacenterId: Int, role: NetworkEngineSessionRole, usageCalculationInfo: MTNetworkUsageCalculationInfo?, delegate: NetworkEngineSessionDelegate?) -> NetworkEngineSession {
        return OpenProgramNetworkSession(server: self.server, datacenterId: datacenterId, isMain: role == .main, delegate: delegate)
    }
}

private final class OpenProgramRequestService: NetworkEngineRequestService {
    private let server: TelegramServer
    private let stopped = Atomic<Bool>(value: false)

    init(server: TelegramServer) {
        self.server = server
    }

    func stop() {
        let _ = self.stopped.swap(true)
    }

    func add(_ request: NetworkEngineRequest) -> Disposable {
        if self.stopped.with({ $0 }) {
            return EmptyDisposable
        }
        let cancelled = Atomic<Bool>(value: false)
        let started = CFAbsoluteTimeGetCurrent()
        let stopped = self.stopped
        let answered = Atomic<Bool>(value: false)
        self.server.answer(payload: request.payload) { answer in
            let _ = answered.swap(true)
            if cancelled.with({ $0 }) || stopped.with({ $0 }) {
                return
            }
            let info = NetworkEngineResponseInfo(timestamp: Date().timeIntervalSince1970, networkType: 0, duration: CFAbsoluteTimeGetCurrent() - started)
            switch answer {
            case let .value(data):
                if let result = request.parse(data) {
                    request.completed(.success(NetworkEngineResponse(result: result, info: info)))
                } else {
                    request.completed(.failure(NetworkEngineRequestFailure(error: MTRpcError(errorCode: 500, errorDescription: "TL_PARSING_ERROR"), info: info)))
                }
            case let .error(code, text):
                request.completed(.failure(NetworkEngineRequestFailure(error: MTRpcError(errorCode: code, errorDescription: text), info: info)))
            }
        }
        return ActionDisposable { [server] in
            let _ = cancelled.swap(true)
            if !answered.with({ $0 }) && !stopped.with({ $0 }) {
                server.withdraw(payload: request.payload)
            }
        }
    }
}

private final class OpenProgramNetworkSession: NetworkEngineSession {
    let datacenterId: Int
    private let service: OpenProgramRequestService
    private let server: TelegramServer
    private let isMain: Bool
    private weak var delegate: NetworkEngineSessionDelegate?
    private var sinkIndex: Int?

    var requestService: NetworkEngineRequestService {
        return self.service
    }

    init(server: TelegramServer, datacenterId: Int, isMain: Bool, delegate: NetworkEngineSessionDelegate?) {
        self.server = server
        self.datacenterId = datacenterId
        self.isMain = isMain
        self.delegate = delegate
        self.service = OpenProgramRequestService(server: server)
        if isMain, let delegate {
            server.follow(delegate)
        }
    }

    deinit {
        self.service.stop()
        self.server.removeUpdateSinks(of: ObjectIdentifier(self))
    }

    func setPaused(_ paused: Bool) {
        // The computer is reached by OpenProgram's own connection, which this
        // session does not own: there is nothing of it to pause.
    }

    func setOnline(_ online: Bool) {
    }

    func awaitLaunchLead() {
    }

    func addUpdateSink(_ sink: NetworkEngineUpdateSink) {
        if self.isMain {
            self.server.addUpdateSink(sink, of: ObjectIdentifier(self))
        }
    }

    func stop() {
        self.service.stop()
        self.server.removeUpdateSinks(of: ObjectIdentifier(self))
    }

    func movePendingRequests(to service: NetworkEngineRequestService, deadline: Double, completion: @escaping () -> Void) {
        self.service.stop()
        completion()
    }
}
