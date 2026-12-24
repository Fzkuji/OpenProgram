import AccountContext
import AppBundle
import AvatarNode
import ContextUI
import Display
import Foundation
import SwiftSignalKit
import TelegramCore
import TelegramPresentationData
import UIKit

// OpenProgram's file, beside Telegram's (TelegramKit/Replacements/TelegramUI).

/// The computers a new conversation can run on, in the menu Telegram opens
/// from a panel above the input field: a check on the chosen one, and under
/// one that is not connected that it is not.
func presentComputerChoices(context: AccountContext, controller: ViewController, sourceView: UIView, line: OpenProgramComputers.Line, choose: @escaping (String) -> Void) {
    let items: [ContextMenuItem] = line.choices.map { choice in
        return .action(ContextMenuActionItem(text: choice.name, textLayout: choice.detail.isEmpty ? .singleLine : .secondLineWithValue(choice.detail), icon: { theme in
            return choice.id == line.chosen ? generateTintedImage(image: UIImage(bundleImageName: "Chat/Context Menu/Check"), color: theme.contextMenu.primaryColor) : UIImage()
        }, action: { _, f in
            f(.default)
            choose(choice.id)
        }))
    }
    let menu = makeContextController(
        presentationData: context.sharedContext.currentPresentationData.with { $0 },
        source: .reference(ChatControllerContextReferenceContentSource(controller: controller, sourceView: sourceView, insets: UIEdgeInsets(), actionsOnTop: true)),
        items: .single(ContextController.Items(content: .list(items)))
    )
    controller.presentInGlobalOverlay(menu)
}

/// A document of a computer in the viewer Telegram opens those in that its
/// browser does not take.
public func presentComputerDocument(context: AccountContext, file: TelegramMediaFile) {
    guard let window = context.sharedContext.mainWindow, let root = window.hostView.containerView.window?.rootViewController else {
        return
    }
    let presentationData = context.sharedContext.currentPresentationData.with { $0 }
    presentDocumentPreviewController(rootController: root, theme: presentationData.theme, strings: presentationData.strings, postbox: context.account.postbox, file: file, canShare: true)
}
