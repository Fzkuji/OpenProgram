import AccountContext
import Combine
import Display
import TelegramPresentationData
import TelegramUI
import UIKit

/// While no computer is paired, the pairing screen covers Telegram's screens:
/// they have nothing to show yet. It lies over them in Telegram's own window,
/// where Telegram puts its sign-in, so none of Telegram's controllers has to
/// know about it, and its scanner and alerts open as they do elsewhere.
@MainActor
final class PairingCover {
    static let shared = PairingCover()

    private var cover: NavigationController?
    private var observer: AnyCancellable?
    private var waits = false
    /// The first one is there when the app opens; a later one slides in.
    private var isFirst = true

    func start() {
        self.observer = ComputerStore.shared.$list
            .receive(on: DispatchQueue.main)
            .sink { [weak self] _ in
                self?.update()
            }
    }

    private func update() {
        guard ComputerStore.shared.computers.isEmpty else {
            self.isFirst = false
            self.uncover()
            return
        }
        guard self.cover == nil else {
            return
        }
        // Telegram's own screens are made first.
        guard let context = currentAccountContext(), let window = context.sharedContext.mainWindow else {
            self.updateSoon()
            return
        }
        let theme = context.sharedContext.currentPresentationData.with { $0 }.theme
        let cover = NavigationController(mode: .single, theme: NavigationControllerTheme(presentationTheme: theme))
        cover.setViewControllers([PairingController(context: context)], animated: false)
        self.cover = cover
        window.present(cover, on: .root)
        if !self.isFirst {
            let layer = cover.view.layer
            layer.animatePosition(from: CGPoint(x: layer.position.x, y: layer.position.y + layer.bounds.size.height), to: layer.position, duration: 0.5, timingFunction: kCAMediaTimingFunctionSpring)
        }
        self.isFirst = false
    }

    /// Goes as Telegram's sign-in does.
    private func uncover() {
        guard let cover = self.cover else {
            return
        }
        // The window takes a controller in a moment after it was asked to.
        guard cover.presentingViewController != nil else {
            self.updateSoon()
            return
        }
        self.cover = nil
        let layer = cover.view.layer
        layer.animatePosition(from: layer.position, to: CGPoint(x: layer.position.x, y: layer.position.y + layer.bounds.size.height), duration: 0.2, timingFunction: CAMediaTimingFunctionName.easeInEaseOut.rawValue, removeOnCompletion: false, completion: { _ in
            cover.presentingViewController?.dismiss(animated: false, completion: nil)
        })
    }

    private func updateSoon() {
        guard !self.waits else {
            return
        }
        self.waits = true
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.0 / 60.0) {
            self.waits = false
            self.update()
        }
    }
}
