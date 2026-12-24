import AccountContext
import Display
import Foundation
import OverlayStatusController
import PresentationDataUtils
import TelegramPresentationData
import TelegramUI
import UndoUI

/// A pairing link the person opened, in a message, on a web page or with the
/// phone's camera. Anybody can write one, so the person is asked before the
/// phone sends anything to its addresses. While no computer is paired the
/// pairing screen covers Telegram's and asks itself (`PairingController`).
@MainActor
enum PairingQuestion {
    static func ask(_ text: String, context: AccountContext) {
        let store = ComputerStore.shared
        guard let link = try? PairingLink(text) else {
            return
        }
        if store.computers.isEmpty {
            store.opened = text
            return
        }
        context.sharedContext.presentGlobalController(textAlertController(context: context, title: PairingLink.questionTitle, text: link.question(store.computers), actions: [
            TextAlertAction(type: .genericAction, title: self.strings(context).Common_Cancel, action: {}),
            TextAlertAction(type: .defaultAction, title: AppLanguage.isChinese ? "连接" : "Connect", action: {
                self.pair(text, context: context)
            }),
        ]), nil)
    }

    private static func pair(_ text: String, context: AccountContext) {
        let progress = OverlayStatusController(theme: context.sharedContext.currentPresentationData.with { $0 }.theme, type: .loading(cancelled: nil))
        context.sharedContext.presentGlobalController(progress, nil)
        Task {
            do {
                let computer = try await ComputerStore.shared.pair(link: text)
                progress.dismiss()
                let done = AppLanguage.isChinese ? "已与 \(computer.displayName) 配对" : "Paired with \(computer.displayName)"
                (currentNavigationController()?.topViewController as? ViewController)?.present(UndoOverlayController(presentationData: context.sharedContext.currentPresentationData.with { $0 }, content: .succeed(text: done, timeout: nil, customUndoText: nil), elevatedLayout: false, action: { _ in false }), in: .window(.root))
            } catch {
                progress.dismiss()
                var actions = [TextAlertAction(type: .genericAction, title: self.strings(context).Common_OK, action: {})]
                if (error as? PairingError)?.canRetry == true {
                    actions.append(TextAlertAction(type: .defaultAction, title: AppLanguage.isChinese ? "重试" : "Try Again", action: {
                        self.pair(text, context: context)
                    }))
                }
                context.sharedContext.presentGlobalController(textAlertController(context: context, title: nil, text: error.localizedDescription, actions: actions), nil)
            }
        }
    }

    private static func strings(_ context: AccountContext) -> PresentationStrings {
        return context.sharedContext.currentPresentationData.with { $0 }.strings
    }
}
