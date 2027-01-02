import AlertComponent
import AlertInputFieldComponent
import ComponentFlow
import Display
import Foundation
import SwiftSignalKit
import TelegramPresentationData
import TelegramUI

/// Telegram's alert with a field, for what the person says as they decline a
/// request. The agent reads it in the same turn.
enum DeclineNoteAlert {
    static func show(_ decline: @escaping (String) -> Void) {
        guard let context = currentAccountContext(), let controller = currentNavigationController()?.topViewController as? ViewController else {
            return
        }
        let zh = AppLanguage.isChinese
        let presentationData = context.sharedContext.currentPresentationData.with { $0 }
        let input = AlertInputFieldComponent.ExternalState()
        func note(_ value: String) -> String {
            return value.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        controller.present(AlertScreen(
            configuration: AlertScreen.Configuration(allowInputInset: true),
            content: [
                AnyComponentWithIdentity(id: "title", component: AnyComponent(AlertTitleComponent(title: zh ? "拒绝并说明" : "Decline with a Note"))),
                AnyComponentWithIdentity(id: "input", component: AnyComponent(AlertInputFieldComponent(
                    context: context,
                    placeholder: zh ? "告诉 Agent 原因或该怎么做" : "Tell the agent why, or what to do instead",
                    isInitiallyFocused: true,
                    externalState: input
                ))),
            ],
            actions: [
                .init(title: presentationData.strings.Common_Cancel),
                .init(title: zh ? "拒绝" : "Decline", type: .default, action: {
                    decline(note(input.value))
                }, isEnabled: input.valueSignal |> map { !note($0).isEmpty }),
            ],
            updatedPresentationData: (presentationData, context.sharedContext.presentationData)
        ), in: .window(.root))
    }
}
