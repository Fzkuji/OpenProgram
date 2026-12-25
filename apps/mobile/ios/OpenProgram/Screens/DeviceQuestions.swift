import AccountContext
import AlertCheckComponent
import AlertComponent
import ComponentFlow
import Display
import Foundation
import LocalAuthentication
import PresentationDataUtils
import TelegramPresentationData
import TelegramUI
import UIKit

/// What the person is asked about their own devices (`MyDevices`), as Telegram asks before a session is ended.
enum DeviceQuestions {
    /// One that came while the app was not in front.
    private static var waiting: DeviceQuestion?
    private static var observer: NSObjectProtocol?

    /// `MyDevices` asks the next one after this one's answer.
    static func ask(_ question: DeviceQuestion) {
        guard UIApplication.shared.applicationState == .active, let context = currentAccountContext() else {
            self.waiting = question
            if self.observer == nil {
                self.observer = NotificationCenter.default.addObserver(forName: UIApplication.didBecomeActiveNotification, object: nil, queue: .main) { _ in
                    if let question = self.waiting {
                        self.waiting = nil
                        self.ask(question)
                    }
                }
            }
            return
        }
        context.sharedContext.presentGlobalController(textAlertController(context: context, title: nil, text: question.text, actions: question.choices.map { choice in
            TextAlertAction(type: choice.isRemoval ? .destructiveAction : .genericAction, title: choice.title, action: {
                guard choice.isGuarded else {
                    return choice.run()
                }
                self.confirm(question.text) { isOwner in
                    if isOwner {
                        choice.run()
                    } else {
                        self.ask(question)
                    }
                }
            })
        }, actionLayout: .vertical, dismissOnOutsideTap: false), nil)
    }

    /// Before a device is removed from all of the person's devices.
    static func removal(of name: String, hash: Int64, context: AccountContext, remove: @escaping () -> Void) -> ViewController {
        let isChinese = AppLanguage.isChinese
        let presentationData = context.sharedContext.currentPresentationData.with { $0 }
        let title = isChinese ? "从你的所有设备中移除 \(name)？" : "Remove \(name) from all your devices?"
        let isLost = AlertCheckComponent.ExternalState()
        return AlertScreen(
            configuration: AlertScreen.Configuration(actionAlignment: .vertical),
            content: [
                AnyComponentWithIdentity(id: "title", component: AnyComponent(AlertTitleComponent(title: title))),
                AnyComponentWithIdentity(id: "text", component: AnyComponent(AlertTextComponent(content: .plain(isChinese
                    ? "它不能再打开你的其他设备，它们也不能再打开它。它上面的内容不会被删除。"
                    : "It can no longer open any of them, and they can no longer open it. Nothing on it is deleted.")))),
                AnyComponentWithIdentity(id: "lost", component: AnyComponent(AlertCheckComponent(title: isChinese ? "我把它弄丢了" : "I lost it", initialValue: false, externalState: isLost))),
            ],
            actions: [
                .init(title: presentationData.strings.AuthSessions_TerminateSession, type: .defaultDestructive, action: {
                    self.confirm(title) { isOwner in
                        if isOwner {
                            TelegramGlance.lose(hash, isLost.value)
                            remove()
                        }
                    }
                }),
                .init(title: presentationData.strings.Common_Cancel),
            ],
            updatedPresentationData: (presentationData, context.sharedContext.presentationData)
        )
    }

    /// Face ID, or the phone's code. A phone without a code has nothing to ask for.
    private static func confirm(_ reason: String, _ done: @escaping (Bool) -> Void) {
        let context = LAContext()
        guard context.canEvaluatePolicy(.deviceOwnerAuthentication, error: nil) else {
            return done(true)
        }
        context.evaluatePolicy(.deviceOwnerAuthentication, localizedReason: reason) { isOwner, _ in
            DispatchQueue.main.async { done(isOwner) }
        }
    }
}
