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
    private var observers = Set<AnyCancellable>()

    func start() {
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
