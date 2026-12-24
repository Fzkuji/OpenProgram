import AccountContext
import AsyncDisplayKit
import Display
import Foundation
import PeerInfoScreen
import Postbox
import SettingsUI
import TelegramCore
import TelegramPresentationData
import TelegramUI
import UIKit
import UndoUI

enum OpenProgramHooksSetup {
    private static var isChinese: Bool {
        return Locale.preferredLanguages.first?.hasPrefix("zh") == true
    }

    static func install() {
        OpenProgramPeerHooks.makeAllConversationsController = {
            return MainActor.assumeIsolated { AllConversationsController() }
        }
        OpenProgramPeerHooks.isChinese = {
            return Self.isChinese
        }

        OpenProgramPeerHooks.setAgentAvatarLookup { userId in
            guard let snapshot = TelegramWorld.agentSnapshot(userId: userId) else {
                return nil
            }
            return (
                id: snapshot.id,
                about: snapshot.about,
                alwaysOn: snapshot.alwaysOn,
                avatarKind: snapshot.avatarKind,
                avatarShape: snapshot.avatarShape,
                avatarColor: snapshot.avatarColor,
                avatarFile: snapshot.avatarFile
            )
        }

        OpenProgramPeerHooks.chatSummary = { peerId, threadId in
            return TelegramServer.shared.queue.sync {
                let world = TelegramServer.shared.world
                if let chat = Self.chat(world: world, peerId: peerId, threadId: threadId) {
                    let model = chat.settings.model.isEmpty ? "" : chat.settings.model
                    let perm = Self.shortPermission(chat.settings.permissionMode)
                    return OpenProgramPeerHooks.ChatSummary(isTopic: true, model: model, permission: perm, changes: "")
                }
                if peerId.namespace == Namespaces.Peer.CloudChannel,
                   world.project(channel: peerId.id._internalGetInt64Value()) != nil {
                    return OpenProgramPeerHooks.ChatSummary(isTopic: false, model: "", permission: "", changes: "")
                }
                return nil
            }
        }

        OpenProgramPeerHooks.openServerSettings = { context, navigationController in
            DispatchQueue.main.async {
                navigationController.pushViewController(makeServerSettingsController(context: context))
            }
        }

        OpenProgramPeerHooks.openChatTurnSettings = { context, navigationController, peerId, threadId in
            let chatId = TelegramServer.shared.queue.sync {
                Self.chat(world: TelegramServer.shared.world, peerId: peerId, threadId: threadId)?.id
            }
            guard let chatId else { return }
            DispatchQueue.main.async {
                navigationController.pushViewController(makeTurnSettingsController(context: context, chatId: chatId))
            }
        }

        OpenProgramPeerHooks.openChatChanges = { context, navigationController, peerId, threadId in
            let target = TelegramServer.shared.queue.sync { () -> (chatId: String?, title: String) in
                let world = TelegramServer.shared.world
                if let chat = Self.chat(world: world, peerId: peerId, threadId: threadId) {
                    return (chat.id, chat.title)
                }
                if peerId.namespace == Namespaces.Peer.CloudChannel,
                   let project = world.project(channel: peerId.id._internalGetInt64Value()) {
                    let firstChat = world.chats(of: project).first?.id
                    return (firstChat, project.name)
                }
                return (nil, "")
            }
            guard let chatId = target.chatId else { return }
            DispatchQueue.main.async {
                navigationController.pushViewController(makeChangesController(context: context, chatId: chatId, title: target.title))
            }
        }

        OpenProgramPeerHooks.openChatFiles = { context, navigationController, peerId, threadId in
            let target = TelegramServer.shared.queue.sync { () -> (projectId: String?, title: String) in
                let world = TelegramServer.shared.world
                if let chat = Self.chat(world: world, peerId: peerId, threadId: threadId) {
                    let name = world.projects.first(where: { $0.id == chat.project })?.name ?? chat.title
                    return (chat.project, name)
                }
                if peerId.namespace == Namespaces.Peer.CloudChannel,
                   let project = world.project(channel: peerId.id._internalGetInt64Value()) {
                    return (project.id, project.name)
                }
                return (nil, "")
            }
            guard let projectId = target.projectId else { return }
            DispatchQueue.main.async {
                navigationController.pushViewController(makeFilesController(context: context, projectId: projectId, path: "", title: target.title))
            }
        }

        OpenProgramDeviceHooks.activeComputerHash = {
            return TelegramServer.shared.queue.sync {
                guard let id = TelegramServer.shared.world.computer?.id else { return nil }
                return TelegramServer.computerHash(id)
            }
        }

        OpenProgramDeviceHooks.switchComputer = { hash in
            Task { @MainActor in
                let store = ComputerStore.shared
                if let match = store.computers.first(where: { TelegramServer.computerHash($0.id) == hash }) {
                    store.select(match.id)
                }
            }
        }

        OpenProgramDeviceHooks.isDemoMode = {
            return TelegramServer.shared.queue.sync {
                TelegramServer.shared.world.isDemo
            }
        }

        OpenProgramDeviceHooks.exitDemoMode = {
            Task { @MainActor in
                ComputerStore.shared.exitDemoMode()
            }
        }

        OpenProgramDeviceHooks.isPairingLink = { link in
            return (try? ComputerStore.parse(link: link)) != nil
        }

        OpenProgramDeviceHooks.pairLink = { link, completion in
            Task { @MainActor in
                do {
                    try await ComputerStore.shared.pair(link: link)
                    completion(.success(ComputerStore.shared.current?.displayName ?? "OpenProgram"))
                } catch {
                    completion(.failure(error))
                }
            }
        }
    }

    /// Sharing and exporting ask the computer; the demo has none, so nothing answers there and the alert says so.
    static func share(chatId: String) {
        Task { @MainActor in
            ShareAlert.share(chatId: chatId) { method, path, body, answer in
                TelegramServer.shared.queue.async {
                    // The copy of a long conversation with many files takes a while.
                    TelegramServer.shared.world.connection.http(path, body: body, method: method, timeout: 300) { value in
                        DispatchQueue.main.async { answer(value) }
                    }
                }
            }
        }
    }

    static func export(chatId: String) {
        Task { @MainActor in
            ShareAlert.export(chatId: chatId) { path, answer in
                TelegramServer.shared.queue.async {
                    TelegramServer.shared.world.connection.file(path, timeout: 300) { content, said in
                        DispatchQueue.main.async { answer(content, said) }
                    }
                }
            }
        }
    }

    static func open(command: String, chatId: String, projectId: String) {
        switch command {
        case "share":
            Self.share(chatId: chatId)
            return
        case "export":
            Self.export(chatId: chatId)
            return
        default:
            break
        }
        guard let context = currentAccountContext(),
              let navigationController = currentNavigationController() else {
            return
        }
        switch command {
        case "settings":
            navigationController.pushViewController(makeTurnSettingsController(context: context, chatId: chatId))
        case "changes":
            navigationController.pushViewController(makeChangesController(context: context, chatId: chatId, title: ""))
        case "files":
            navigationController.pushViewController(makeFilesController(context: context, projectId: projectId, path: "", title: ""))
        default:
            break
        }
    }

    private static func chat(world: TelegramWorld, peerId: EnginePeer.Id, threadId: Int64?) -> TelegramWorld.Chat? {
        guard let rawThreadId = threadId, let topicId = Int32(exactly: rawThreadId), topicId > 0 else {
            return nil
        }
        if peerId.namespace == Namespaces.Peer.CloudChannel {
            return world.chat(channel: peerId.id._internalGetInt64Value(), topic: topicId)
        }
        if peerId.namespace == Namespaces.Peer.CloudUser {
            return world.chat(direct: topicId)
        }
        return nil
    }

    private static func shortPermission(_ mode: String) -> String {
        let zh = Self.isChinese
        switch mode.lowercased() {
        case "ask", "default": return zh ? "询问" : "Ask"
        case "acceptedits", "accept_edits": return zh ? "自动编辑" : "Accept edits"
        case "plan": return zh ? "只读规划" : "Plan"
        case "auto": return zh ? "自动审批" : "Auto"
        case "bypass", "full_access": return zh ? "完全访问" : "Bypass"
        default: return zh ? "完全访问" : "Bypass"
        }
    }
}

/// Native Telegram-themed monospace viewer for diffs and source files.
final class MonospaceViewerController: ViewController {
    private let context: AccountContext
    private let presentationData: PresentationData
    private let contentText: NSAttributedString
    private let plainText: String
    private let textView = UITextView()

    init(context: AccountContext, title: String, content: NSAttributedString, plainText: String) {
        self.context = context
        self.presentationData = context.sharedContext.currentPresentationData.with { $0 }
        self.contentText = content
        self.plainText = plainText

        super.init(navigationBarPresentationData: NavigationBarPresentationData(
            theme: NavigationBarTheme(rootControllerTheme: self.presentationData.theme),
            strings: NavigationBarStrings(presentationStrings: self.presentationData.strings)
        ))
        self.statusBar.statusBarStyle = self.presentationData.theme.rootController.statusBarStyle.style
        self._hasGlassStyle = true
        self.title = title
        let zh = Locale.preferredLanguages.first?.hasPrefix("zh") == true
        self.navigationItem.rightBarButtonItem = UIBarButtonItem(
            title: zh ? "复制" : "Copy",
            style: .plain,
            target: self,
            action: #selector(self.copyTapped)
        )
    }

    required init(coder aDecoder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    override func loadDisplayNode() {
        let node = ASDisplayNode()
        node.backgroundColor = self.presentationData.theme.list.plainBackgroundColor
        self.textView.isEditable = false
        self.textView.isSelectable = true
        self.textView.alwaysBounceVertical = true
        self.textView.backgroundColor = .clear
        self.textView.textContainerInset = UIEdgeInsets(top: 12, left: 12, bottom: 16, right: 12)
        self.textView.attributedText = self.contentText
        node.view.addSubview(self.textView)
        self.displayNode = node
        self.displayNodeDidLoad()
    }

    override func containerLayoutUpdated(_ layout: ContainerViewLayout, transition: ContainedViewLayoutTransition) {
        super.containerLayoutUpdated(layout, transition: transition)
        let navHeight = self.navigationLayout(layout: layout).navigationFrame.maxY
        self.textView.frame = CGRect(origin: .zero, size: layout.size)
        let insets = UIEdgeInsets(
            top: navHeight,
            left: layout.safeInsets.left,
            bottom: layout.intrinsicInsets.bottom,
            right: layout.safeInsets.right
        )
        self.textView.contentInset = insets
        self.textView.scrollIndicatorInsets = insets
    }

    @objc private func copyTapped() {
        UIPasteboard.general.string = self.plainText
        let zh = Locale.preferredLanguages.first?.hasPrefix("zh") == true
        self.present(
            UndoOverlayController(
                presentationData: self.presentationData,
                content: .copy(text: zh ? "已复制到剪贴板" : "Copied to clipboard"),
                elevatedLayout: false,
                action: { _ in return false }
            ),
            in: .current
        )
    }
}
