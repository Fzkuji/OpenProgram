import Combine
import SwiftUI
import UIKit

/// While no computer is paired, the pairing screen covers Telegram's screens:
/// they have nothing to show yet. It is its own window, above Telegram's, so
/// none of Telegram's controllers has to know about it.
@MainActor
final class PairingCover {
    static let shared = PairingCover()

    private var window: UIWindow?
    private var confirmation: UIWindow?
    private var pendingLink: URL?
    private var observers = Set<AnyCancellable>()

    func start() {
        NotificationCenter.default.publisher(for: Notification.Name("OpenProgramPairingURL"))
            .compactMap { $0.object as? URL }
            .receive(on: DispatchQueue.main)
            .sink { [weak self] url in
                guard let self, self.confirmation == nil else { return }
                self.pendingLink = url
                self.update()
            }
            .store(in: &observers)
        let activations = NotificationCenter.default.publisher(for: UIScene.didActivateNotification).map { _ in () }
        ComputerStore.shared.$currentID.map { _ in () }
            .merge(with: activations)
            .receive(on: DispatchQueue.main)
            .sink { [weak self] in
                self?.update()
            }
            .store(in: &self.observers)
    }

    private func update() {
        // A cold launch can deliver the activity before the scene becomes active.
        if let url = pendingLink, confirmation == nil,
           let scene = UIApplication.shared.connectedScenes.compactMap({ $0 as? UIWindowScene })
               .first(where: { $0.activationState == .foregroundActive }) {
            pendingLink = nil
            let prompt = UIWindow(windowScene: scene)
            prompt.windowLevel = .alert
            prompt.rootViewController = UIHostingController(rootView: PairingConfirmation(link: url.absoluteString) { [weak self] in
                self?.confirmation?.isHidden = true
                self?.confirmation = nil
                self?.update()
            })
            confirmation = prompt
            prompt.isHidden = false
        }
        if ComputerStore.shared.current != nil {
            self.window?.isHidden = true
            self.window = nil
            return
        }
        guard self.window == nil, let scene = UIApplication.shared.connectedScenes.compactMap({ $0 as? UIWindowScene }).first else {
            return
        }
        let window = UIWindow(windowScene: scene)
        window.windowLevel = .statusBar - 1
        window.rootViewController = UIHostingController(rootView: PairView().environmentObject(ComputerStore.shared))
        window.isHidden = false
        self.window = window
    }
}

/// A link from another app must not silently add or select a computer.
private struct PairingConfirmation: View {
    let link: String
    let close: () -> Void
    @State private var busy = false
    @State private var failure: String?

    var body: some View {
        let zh = Locale.preferredLanguages.first?.hasPrefix("zh") == true
        VStack(spacing: 20) {
            Image("Logo").resizable().frame(width: 72, height: 72)
            Text(zh ? "连接到这台电脑？" : "Connect to this computer?").font(.title2.bold())
            if let error = failure {
                Text(error).foregroundStyle(.red)
            } else if let target = try? ComputerStore.parse(link: link) {
                Text(target.addresses.joined(separator: "\n")).font(.callout.monospaced())
                if busy {
                    ProgressView()
                } else {
                    Button(zh ? "连接" : "Connect") {
                        busy = true
                        Task { @MainActor in
                            do {
                                try await ComputerStore.shared.pair(link: link)
                                close()
                            } catch {
                                failure = error.localizedDescription
                                busy = false
                            }
                        }
                    }
                    .buttonStyle(.borderedProminent)
                }
            } else {
                Text(PairingError.notALink.localizedDescription)
            }
            if !busy { Button(zh ? "关闭" : "Close", action: close) }
        }
        .multilineTextAlignment(.center)
        .padding(24)
    }
}
