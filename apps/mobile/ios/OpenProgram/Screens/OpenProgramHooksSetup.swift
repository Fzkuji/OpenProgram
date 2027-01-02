import AccountContext
import AlertComponent
import AlertInputFieldComponent
import AsyncDisplayKit
import AvatarNode
import ChatTextInputPanelNode
import ComponentFlow
import Display
import Foundation
import PeerInfoScreen
import Postbox
import PresentationDataUtils
import QrCodeUI
import SettingsUI
import SwiftSignalKit
import TelegramCore
import TelegramPresentationData
import TelegramUI
import UIKit
import UndoUI

enum OpenProgramHooksSetup {
    private static var isChinese: Bool {
        return AppLanguage.isChinese
    }

    /// The app's own texts are in the language Telegram's are in.
    static func follow(_ context: AccountContext) {
        let _ = (context.sharedContext.presentationData
        |> map { $0.strings.baseLanguageCode }
        |> distinctUntilChanged
        |> deliverOnMainQueue).start(next: { code in
            guard AppLanguage.use(code) else {
                return
            }
            OpenProgramTurnComposer.changed.putNext(Void())
            let server = TelegramServer.shared
            server.queue.async { server.catalogue.languageChanged() }
        })
    }

    static func install() {
        OpenProgramPeerHooks.isChinese = {
            return Self.isChinese
        }

        OpenProgramPeerHooks.setAgentAvatarLookup { userId in
            guard let snapshot = TelegramAgentSnapshots.snapshot(userId: userId) else {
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

        TelegramAgentPhotos.draw = { user, side in
            return OpenProgramAgentAvatar.picture(userId: user, side: CGFloat(side))
        }

        OpenProgramPeerHooks.chatSummary = { peerId, threadId in
            let isForum = peerId.namespace == Namespaces.Peer.CloudChannel
            let channel = peerId.id._internalGetInt64Value()
            if let topic = Self.topic(threadId), isForum || peerId.namespace == Namespaces.Peer.CloudUser,
               let settings = TelegramGlance.settings(in: isForum ? channel : TelegramIdentity.account, topic: topic) {
                return OpenProgramPeerHooks.ChatSummary(isTopic: true, model: TelegramModelOption.label(provider: settings.provider, model: settings.model, zh: Self.isChinese),
                                                        permission: TelegramPermissionModes.name(of: settings.permission, harness: settings.harness, zh: Self.isChinese), changes: "")
            }
            if isForum, TelegramGlance.homes(of: channel) != nil {
                return OpenProgramPeerHooks.ChatSummary(isTopic: false, model: "", permission: "", changes: "")
            }
            return nil
        }

        OpenProgramPeerHooks.openServerSettings = { context, navigationController in
            Self.askComputer(context, on: navigationController, title: Self.isChinese ? "哪台电脑的设置？" : "Settings of which computer?") {
                makeServerSettingsController(context: context, world: $0)
            }
        }

        OpenProgramMenus.newProject = {
            guard let context = currentAccountContext(), let navigationController = currentNavigationController() else {
                return
            }
            Self.askComputer(context, on: navigationController, title: Self.isChinese ? "在哪台电脑上新建项目？" : "New project on which computer?") {
                makeNewProjectController(context: context, world: $0)
            }
        }

        OpenProgramPeerHooks.openArchivedChats = { context, navigationController, peerId in
            Self.ask({ catalogue in
                (catalogue.project(channel: peerId.id._internalGetInt64Value())?.parts ?? []).map {
                    (world: $0.world, project: $0.project.id, name: catalogue.name(of: $0.world))
                }
            }) { homes in
                navigationController.pushViewController(makeArchivedChatsController(context: context, homes: homes))
            }
        }

        OpenProgramMenus.archive = { peerId, threadId in
            TelegramServer.shared.queue.async {
                if let chat = Self.chat(peerId: peerId, threadId: threadId) {
                    chat.world.archive(chat)
                }
            }
        }

        OpenProgramMenus.message = { message in
            return Signal { subscriber in
                TelegramServer.shared.queue.async {
                    subscriber.putNext(Self.items(of: message))
                    subscriber.putCompletion()
                }
                return EmptyDisposable
            }
        }

        OpenProgramPeerHooks.projectComputers = { peerId in
            guard peerId.namespace == Namespaces.Peer.CloudChannel else {
                return []
            }
            return (TelegramGlance.homes(of: peerId.id._internalGetInt64Value()) ?? []).map {
                OpenProgramPeerHooks.ProjectComputer(id: $0.computer, name: $0.name, state: $0.state, folder: $0.folder, hasChoice: $0.hasChoice)
            }
        }

        OpenProgramPeerHooks.openProjectComputer = { context, navigationController, peerId, computer in
            let channel = peerId.id._internalGetInt64Value()
            Self.ask({ catalogue in
                catalogue.computers(of: channel).first(where: { $0.computer == computer })
            }) { home in
                guard let home else { return }
                var choices: [(String, String, () -> Void)] = []
                if home.canSeparate {
                    choices.append((Self.isChinese ? "单独显示" : "Show separately", "", {
                        TelegramServer.shared.queue.async {
                            TelegramServer.shared.catalogue.separate(channel, on: computer)
                        }
                    }))
                }
                if !home.others.isEmpty {
                    choices.append((Self.isChinese ? "与另一个项目相同…" : "Same project as …", "", {
                        Self.ask(context, on: navigationController, title: Self.isChinese ? "与哪个项目相同？" : "Same project as", choices: home.others.map { other in
                            (other.name, "", {
                                TelegramServer.shared.queue.async {
                                    TelegramServer.shared.catalogue.join(channel, on: computer, with: other.channel)
                                }
                            })
                        })
                    }))
                }
                Self.ask(context, on: navigationController, title: home.name, choices: choices)
            }
        }

        // Which computer a conversation is on, wherever Telegram shows several.
        TelegramServer.shared.queue.async {
            let catalogue = TelegramServer.shared.catalogue
            catalogue.remarked = { marks in
                let peers = Dictionary(uniqueKeysWithValues: marks.map { (Self.peer(of: $0.row), Self.said($0)) })
                DispatchQueue.main.async {
                    OpenProgramComputers.update(peers)
                    OpenProgramDeviceHooks.changed.putNext(Void())
                }
            }
            catalogue.asks = { question in
                DispatchQueue.main.async { DeviceQuestions.ask(question) }
            }
            catalogue.forgotten = { files in
                DispatchQueue.main.async {
                    guard let mediaBox = currentAccountContext()?.account.postbox.mediaBox else { return }
                    let _ = mediaBox.removeCachedResources(files.map(MediaResourceId.init), force: true).startStandalone()
                    // What Telegram drew of a picture: the name, a colon and its size.
                    DispatchQueue.global(qos: .utility).async {
                        for folder in ["cache", "short-cache"] {
                            let folder = URL(fileURLWithPath: mediaBox.basePath).appendingPathComponent(folder)
                            for drawn in (try? FileManager.default.contentsOfDirectory(at: folder, includingPropertiesForKeys: nil)) ?? [] where files.contains(String(drawn.lastPathComponent.prefix(while: { $0 != ":" }))) {
                                try? FileManager.default.removeItem(at: drawn)
                            }
                        }
                    }
                }
            }
            catalogue.remark()
        }
        OpenProgramComputers.choose = { peerId, computer in
            TelegramServer.shared.queue.async {
                if let row = Self.row(of: peerId) {
                    TelegramServer.shared.catalogue.choose(computer, for: row)
                }
            }
        }
        OpenProgramComputers.shown = { peerId, topic, visible in
            TelegramServer.shared.queue.async {
                if let row = Self.row(of: peerId) {
                    TelegramServer.shared.catalogue.shown(row, chat: Self.chat(peerId: peerId, threadId: topic), visible)
                }
            }
        }

        OpenProgramComputers.openFile = { peerId, topic, url, done in
            guard let link = TelegramFileLink(url) else {
                return false
            }
            TelegramServer.shared.queue.async {
                guard let chat = Self.chat(peerId: peerId, threadId: topic) else {
                    DispatchQueue.main.async {
                        done(true)
                    }
                    return
                }
                chat.world.file(link, in: chat) { found in
                    DispatchQueue.main.async {
                        Self.show(found, done: done)
                    }
                }
            }
            return true
        }

        OpenProgramPeerHooks.openChatTurnSettings = { context, navigationController, peerId, threadId in
            Self.openTurnSettings(context: context, on: navigationController, peerId: peerId, threadId: threadId)
        }

        TelegramGlance.onSettingsChanged = {
            DispatchQueue.main.async {
                OpenProgramTurnComposer.changed.putNext(Void())
            }
        }

        OpenProgramTurnComposer.isEnabled = { peerId, threadId in
            guard !TelegramGlance.computers.isEmpty else {
                return false
            }
            switch peerId.namespace {
            case Namespaces.Peer.CloudChannel:
                return true
            case Namespaces.Peer.CloudUser:
                let userId = peerId.id._internalGetInt64Value()
                if TelegramAgentSnapshots.snapshot(userId: userId) != nil {
                    return true
                }
                if let topic = Self.resolveTopic(threadId),
                   TelegramGlance.settings(in: TelegramIdentity.account, topic: topic) != nil {
                    return true
                }
                return TelegramGlance.draftSettings(for: TelegramCatalogue.Row.agent(userId).key) != nil
            default:
                return false
            }
        }

        OpenProgramTurnComposer.chip = { peerId, threadId in
            return TurnComposerMenu.chipState(settings: Self.glanceSettings(peerId: peerId, threadId: threadId), zh: Self.isChinese)
        }

        OpenProgramTurnComposer.makeMenu = { context, peerId, threadId, sourceView, dismissDelay, requestImmediateLayout in
            return TurnComposerMenu.makeController(
                context: context,
                peerId: peerId,
                threadId: threadId,
                sourceView: sourceView,
                dismissDelay: dismissDelay,
                requestImmediateLayout: requestImmediateLayout
            )
        }

        OpenProgramPeerHooks.openChatChanges = { context, navigationController, peerId, threadId in
            Self.ask({ catalogue -> (world: TelegramWorld, chatId: String, title: String)? in
                if let chat = Self.chat(peerId: peerId, threadId: threadId) {
                    return (chat.world, chat.id, chat.title)
                }
                if peerId.namespace == Namespaces.Peer.CloudChannel,
                   let project = catalogue.project(channel: peerId.id._internalGetInt64Value()) {
                    return catalogue.chats(of: project).first.map { ($0.world, $0.id, project.name) }
                }
                return nil
            }) { target in
                guard let target else { return }
                navigationController.pushViewController(makeChangesController(context: context, world: target.world, chatId: target.chatId, title: target.title))
            }
        }

        OpenProgramPeerHooks.openChatFiles = { context, navigationController, peerId, threadId in
            Self.ask({ catalogue -> (world: TelegramWorld, projectId: String, title: String)? in
                if let chat = Self.chat(peerId: peerId, threadId: threadId) {
                    let name = chat.world.projects.first(where: { $0.id == chat.project })?.name ?? chat.title
                    return (chat.world, chat.project, name)
                }
                if peerId.namespace == Namespaces.Peer.CloudChannel,
                   let project = catalogue.project(channel: peerId.id._internalGetInt64Value()) {
                    // Those of the computer the next chat runs on, by its name.
                    guard let home = catalogue.home(of: .forum(project.channel)) else {
                        return nil
                    }
                    return (home.world, home.project.id, project.parts.count > 1 ? home.project.name + " · " + catalogue.name(of: home.world) : project.name)
                }
                return nil
            }) { target in
                guard let target else { return }
                navigationController.pushViewController(makeFilesController(context: context, world: target.world, projectId: target.projectId, path: "", title: target.title))
            }
        }

        OpenProgramDeviceHooks.isDemoMode = {
            return TelegramGlance.computers.first?.isDemo ?? false
        }

        OpenProgramDeviceHooks.removalText = { hash in
            let shown = TelegramGlance.computers
            let removed = shown.filter { hash == nil || TelegramServer.computerHash($0.id) == hash }
            guard !removed.isEmpty else {
                return nil
            }
            let names = AppLanguage.list(removed.map(\.name))
            let ids = removed.map(\.id)
            let linked = removed.count == shown.count ? [] : MainActor.assumeIsolated { ids.flatMap { ComputerStore.shared.list.gone(with: $0) } }
            return (Self.isChinese
                ? "从这台手机移除 \(names)？对话会从手机上消失，电脑上的内容不变。"
                : "Remove \(names) from this phone? The conversations leave the phone; everything stays on the computer.")
                + TelegramCatalogue.lost(with: ids, linked)
        }

        OpenProgramDeviceHooks.removal = { context, hash, remove in
            return TelegramGlance.devices[hash].map { DeviceQuestions.removal(of: $0, hash: hash, context: context, remove: remove) }
        }

        OpenProgramDeviceHooks.hasSettings = { hash in
            return TelegramGlance.computers.contains(where: { TelegramServer.computerHash($0.id) == hash })
        }

        OpenProgramDeviceHooks.openSettings = { context, navigationController, hash in
            Self.ask({ catalogue in
                catalogue.worlds.first(where: { TelegramServer.computerHash($0.computer.id) == hash })
            }) { world in
                guard let world else { return }
                navigationController.pushViewController(makeServerSettingsController(context: context, world: world))
            }
        }

        OpenProgramDeviceHooks.canRename = { hash in
            guard TelegramGlance.computers.first?.isDemo != true else {
                return false
            }
            if hash == 0 {
                return true
            }
            return TelegramGlance.computers.contains(where: { !$0.isDemo && TelegramServer.computerHash($0.id) == hash })
        }

        OpenProgramDeviceHooks.rename = { context, controller, hash, done in
            Task { @MainActor in
                let zh = Self.isChinese
                let presentationData = context.sharedContext.currentPresentationData.with { $0 }
                let title = zh ? "修改设备名称" : "Rename Device"
                let currentName: String
                let defaultName: String
                let explanation: String
                let targetComputerId: String?

                if hash == 0 {
                    currentName = ThisPhone.name
                    defaultName = ThisPhone.defaultName
                    explanation = zh
                        ? "更改这台 iPhone 在电脑和设备列表中的显示名称。留空将恢复默认名称（\(defaultName)）。"
                        : "Change how this iPhone appears on your computers and in Devices. Leave empty to restore the default name (\(defaultName))."
                    targetComputerId = nil
                } else if let computer = ComputerStore.shared.computers.first(where: { !$0.isDemo && TelegramServer.computerHash($0.id) == hash }) {
                    currentName = computer.displayName
                    defaultName = computer.defaultDisplayName
                    explanation = zh
                        ? "更改这台电脑在这台手机上的显示名称。留空将恢复默认名称（\(defaultName)）。"
                        : "Change how this computer appears on this phone. Leave empty to restore the default name (\(defaultName))."
                    targetComputerId = computer.id
                } else {
                    return
                }

                let input = AlertInputFieldComponent.ExternalState()
                let content: [AnyComponentWithIdentity<AlertComponentEnvironment>] = [
                    AnyComponentWithIdentity(id: "title", component: AnyComponent(AlertTitleComponent(title: title))),
                    AnyComponentWithIdentity(id: "text", component: AnyComponent(AlertTextComponent(content: .plain(explanation)))),
                    AnyComponentWithIdentity(id: "input", component: AnyComponent(AlertInputFieldComponent(
                        context: context,
                        initialValue: currentName,
                        placeholder: defaultName,
                        hasClearButton: true,
                        isSecureTextEntry: false,
                        keyboardType: .default,
                        autocapitalizationType: .words,
                        autocorrectionType: .no,
                        isInitiallyFocused: true,
                        externalState: input
                    ))),
                ]
                controller.present(AlertScreen(
                    configuration: AlertScreen.Configuration(allowInputInset: true),
                    content: content,
                    actions: [
                        .init(title: presentationData.strings.Common_Cancel),
                        .init(title: presentationData.strings.Common_Save, type: .default, action: {
                            let entered = input.value
                            if let computerId = targetComputerId {
                                let updated = ComputerStore.shared.rename(computerId, to: entered) ?? defaultName
                                done(updated)
                                OpenProgramDeviceHooks.changed.putNext(Void())
                            } else {
                                _ = ThisPhone.setName(entered)
                                let updated = ThisPhone.name
                                let server = TelegramServer.shared
                                server.queue.async {
                                    server.catalogue.phoneRenamed()
                                }
                                done(updated)
                                OpenProgramDeviceHooks.changed.putNext(Void())
                            }
                        }),
                    ],
                    updatedPresentationData: (presentationData, context.sharedContext.presentationData)
                ), in: .window(.root))
            }
        }

        OpenProgramDeviceHooks.exitDemoMode = {
            Task { @MainActor in
                ComputerStore.shared.exitDemoMode()
            }
        }

        OpenProgramPairingLink.isOne = { link in
            return (try? PairingLink(link)) != nil
        }

        OpenProgramPairingLink.open = { context, link in
            Task { @MainActor in
                PairingQuestion.ask(link, context: context)
            }
        }

        OpenProgramPairingLink.problem = { link, error in
            let problem: PairingError
            switch error {
            case .expired:
                problem = .refused
            case .invalid:
                problem = .notALink
            case .alreadyAccepted:
                problem = .notStored
            case .generic:
                problem = .unreachable((try? PairingLink(link))?.addresses ?? [])
            }
            return OpenProgramPairingLink.Problem(text: problem.errorDescription ?? "", retry: problem.canRetry ? (Self.isChinese ? "重试" : "Try Again") : nil)
        }
    }

    /// What the computer can do with a message, for its menu. Runs on the
    /// server's queue.
    private static func items(of message: EngineMessage.Id) -> [OpenProgramMenus.Item] {
        let catalogue = TelegramServer.shared.catalogue
        let isForum = message.peerId.namespace == Namespaces.Peer.CloudChannel
        let side: TelegramWorld.Side = isForum ? .forum : .agent
        guard message.namespace == Namespaces.Message.Cloud,
              let chat = isForum ? catalogue.chat(channel: message.peerId.id._internalGetInt64Value(), message: message.id) : catalogue.chat(directMessage: message.id),
              let row = chat.world.messages(of: chat, side).first(where: { $0.id == message.id })?.row else {
            return []
        }
        func item(_ title: String, _ icon: String, _ run: @escaping (@escaping (String?) -> Void) -> Void) -> OpenProgramMenus.Item {
            return OpenProgramMenus.Item(title: title, icon: icon) {
                TelegramServer.shared.queue.async {
                    run { refusal in
                        refusal.map(catalogue.tell)
                    }
                }
            }
        }
        var items: [OpenProgramMenus.Item] = []
        if chat.world.canRegenerate(row, in: chat) {
            items.append(item(Self.isChinese ? "重新生成" : "Regenerate", "Chat/Context Menu/Reload") { chat.world.regenerate(row, in: chat, completion: $0) })
        }
        if let versions = chat.world.versions(row, in: chat) {
            if let previous = versions.previous {
                items.append(item((Self.isChinese ? "上一个版本" : "Previous Version") + " (\(versions.index - 1)/\(versions.total))", "Chat/Context Menu/Back") { chat.world.show(version: previous, in: chat, completion: $0) })
            }
            if let next = versions.next {
                items.append(item((Self.isChinese ? "下一个版本" : "Next Version") + " (\(versions.index + 1)/\(versions.total))", "Chat/Context Menu/Arrow") { chat.world.show(version: next, in: chat, completion: $0) })
            }
        }
        return items
    }

    /// Opens a screen of a computer: of the one there is, or of the one the person chooses.
    private static func askComputer(_ context: AccountContext, on navigationController: NavigationController, title: String, screen: @escaping (TelegramWorld) -> ViewController) {
        Self.ask({ catalogue in
            catalogue.worlds.map { (world: $0, name: catalogue.name(of: $0), state: $0.isHere ? "" : Self.isChinese ? "未连接" : "Not connected") }
        }) { worlds in
            if worlds.count < 2 {
                if let only = worlds.first {
                    navigationController.pushViewController(screen(only.world))
                }
                return
            }
            Self.ask(context, on: navigationController, title: title, choices: worlds.map { item in
                (item.name, item.state, {
                    navigationController.pushViewController(screen(item.world))
                })
            })
        }
    }

    /// Reads what a screen begins with on the server's queue, and shows it on
    /// the main thread, which does not wait meanwhile.
    private static func ask<Value>(_ read: @escaping (TelegramCatalogue) -> Value, show: @escaping (Value) -> Void) {
        TelegramServer.shared.queue.async {
            let value = read(TelegramServer.shared.catalogue)
            DispatchQueue.main.async {
                show(value)
            }
        }
    }

    /// Sharing and exporting ask the computer of the chat; the demo has none, so nothing answers there and the alert says so.
    static func share(_ chatId: String, on world: TelegramWorld) {
        Task { @MainActor in
            ShareAlert.share(chatId: chatId) { method, path, body, answer in
                world.queue.async {
                    // The copy of a long conversation with many files takes a while.
                    world.connection.http(path, body: body, method: method, timeout: 300) { value in
                        DispatchQueue.main.async { answer(value) }
                    }
                }
            }
        }
    }

    static func export(_ chatId: String, on world: TelegramWorld) {
        Task { @MainActor in
            ShareAlert.export(chatId: chatId) { path, answer in
                world.queue.async {
                    world.connection.file(path, timeout: 300) { content, said in
                        DispatchQueue.main.async { answer(content, said) }
                    }
                }
            }
        }
    }

    /// What a command written in a chat opens. Asked on the server's queue,
    /// and run on the main thread.
    static func opening(_ command: String, of chat: TelegramWorld.Chat) -> () -> Void {
        let world = chat.world
        let (projectId, chatId) = (chat.project, chat.id)
        let initial = TurnSettingsState(chat)
        return {
            switch command {
            case "trust":
                world.queue.async { world.reviewFolder(of: chat, asked: true) }
                return
            case "share":
                Self.share(chatId, on: world)
                return
            case "export":
                Self.export(chatId, on: world)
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
                navigationController.pushViewController(makeTurnSettingsController(context: context, chat: chat, initial: initial))
            case "changes":
                navigationController.pushViewController(makeChangesController(context: context, world: world, chatId: chatId, title: ""))
            case "files":
                navigationController.pushViewController(makeFilesController(context: context, world: world, projectId: projectId, path: "", title: ""))
            default:
                break
            }
        }
    }

    private static func show(_ found: TelegramWorld.LinkedFile, done: (Bool) -> Void) {
        var refusal: String?
        switch found {
        case .notAFile:
            done(true)
            return
        case let .refused(text):
            refusal = text
        case let .file(name, data):
            if let context = currentAccountContext() {
                ComputerFiles.open(name, data, context: context) { currentNavigationController()?.pushViewController($0) }
            }
        }
        done(false)
        if let refusal, let context = currentAccountContext() {
            let presentationData = context.sharedContext.currentPresentationData.with { $0 }
            (currentNavigationController()?.topViewController as? ViewController)?.present(textAlertController(context: context, title: nil, text: refusal, actions: [
                TextAlertAction(type: .defaultAction, title: presentationData.strings.Common_OK, action: {}),
            ]), in: .window(.root))
        }
    }

    static func openTurnSettings(context: AccountContext, on navigationController: NavigationController? = nil, peerId: EnginePeer.Id, threadId: Int64?) {
        Self.ask({ catalogue -> (target: TurnSettingsTarget, initial: TurnSettingsState)? in
            if let chat = Self.resolveChat(peerId: peerId, threadId: threadId) {
                return (.chat(chat), TurnSettingsState(chat))
            }
            if let row = Self.resolveRow(of: peerId), let draft = catalogue.draftState(for: row) {
                let agentName = draft.world.agent(draft.agentId)?.name ?? (draft.agentId.isEmpty ? "OpenProgram" : draft.agentId)
                return (.draft(row: row, world: draft.world), TurnSettingsState(settings: draft.settings, agentId: draft.agentId, agentName: agentName))
            }
            return nil
        }) { resolved in
            guard let resolved, let nav = navigationController ?? currentNavigationController() else { return }
            nav.pushViewController(makeTurnSettingsController(context: context, target: resolved.target, initial: resolved.initial))
        }
    }

    static func glanceSettings(peerId: EnginePeer.Id, threadId: Int64?) -> TelegramGlance.Settings? {
        if let topic = Self.resolveTopic(threadId) {
            let space = peerId.namespace == Namespaces.Peer.CloudChannel
                ? peerId.id._internalGetInt64Value()
                : TelegramIdentity.account
            return TelegramGlance.settings(in: space, topic: topic)
        }
        if let row = Self.resolveRow(of: peerId) {
            return TelegramGlance.draftSettings(for: row.key)
        }
        return nil
    }

    static func resolveTopic(_ threadId: Int64?) -> Int32? {
        return Self.topic(threadId)
    }

    static func resolveChat(peerId: EnginePeer.Id, threadId: Int64?) -> TelegramWorld.Chat? {
        return Self.chat(peerId: peerId, threadId: threadId)
    }

    static func resolveRow(of peerId: EnginePeer.Id) -> TelegramCatalogue.Row? {
        return Self.row(of: peerId)
    }

    private static func topic(_ threadId: Int64?) -> Int32? {
        guard let threadId, threadId != EngineMessage.newTopicThreadId else {
            return nil
        }
        return Int32(exactly: threadId).flatMap { $0 > 0 ? $0 : nil }
    }

    private static func chat(peerId: EnginePeer.Id, threadId: Int64?) -> TelegramWorld.Chat? {
        guard let topicId = Self.topic(threadId) else {
            return nil
        }
        if peerId.namespace == Namespaces.Peer.CloudChannel {
            return TelegramServer.shared.catalogue.chat(channel: peerId.id._internalGetInt64Value(), topic: topicId)
        }
        if peerId.namespace == Namespaces.Peer.CloudUser {
            return TelegramServer.shared.catalogue.chat(direct: topicId)
        }
        return nil
    }

    private static func row(of peerId: EnginePeer.Id) -> TelegramCatalogue.Row? {
        let number = peerId.id._internalGetInt64Value()
        switch peerId.namespace {
        case Namespaces.Peer.CloudChannel:
            return .forum(number)
        case Namespaces.Peer.CloudUser:
            return .agent(number)
        default:
            return nil
        }
    }

    private static func peer(of row: TelegramCatalogue.Row) -> EnginePeer.Id {
        switch row {
        case let .forum(channel):
            return EnginePeer.Id(namespace: Namespaces.Peer.CloudChannel, id: EnginePeer.Id.Id._internalFromInt64Value(channel))
        case let .agent(user):
            return EnginePeer.Id(namespace: Namespaces.Peer.CloudUser, id: EnginePeer.Id.Id._internalFromInt64Value(user))
        }
    }

    private static func said(_ mark: TelegramCatalogue.Mark) -> OpenProgramComputers.Peer {
        func line(_ line: TelegramCatalogue.Line) -> OpenProgramComputers.Line {
            return OpenProgramComputers.Line(title: line.title, text: line.text, choices: line.choices.map { OpenProgramComputers.Choice(id: $0.computer, name: $0.name, detail: $0.detail) }, chosen: line.chosen)
        }
        func byTopic<Value, Result>(_ values: [Int32: Value], _ make: (Value) -> Result) -> [Int64: Result] {
            return Dictionary(uniqueKeysWithValues: values.map { (Int64($0.key), make($0.value)) })
        }
        return OpenProgramComputers.Peer(name: mark.name, source: mark.source, names: byTopic(mark.names) { $0 }, subtitles: byTopic(mark.subtitles) { $0 }, newLine: mark.newLine.map(line), unread: mark.unread)
    }

    /// Lists choices, each with a word beside it, and runs the one taken.
    private static func ask(_ context: AccountContext, on navigationController: NavigationController, title: String, choices: [(title: String, label: String, action: () -> Void)]) {
        let presentationData = context.sharedContext.currentPresentationData.with { $0 }
        let sheet = ActionSheetController(presentationData: presentationData)
        var items: [ActionSheetItem] = [ActionSheetTextItem(title: title)]
        items += choices.map { choice in
            ActionSheetCheckboxItem(title: choice.title, label: choice.label, value: false, action: { [weak sheet] _ in
                sheet?.dismissAnimated()
                choice.action()
            })
        }
        sheet.setItemGroups([
            ActionSheetItemGroup(items: items),
            ActionSheetItemGroup(items: [
                ActionSheetButtonItem(title: presentationData.strings.Common_Cancel, color: .accent, font: .bold, action: { [weak sheet] in
                    sheet?.dismissAnimated()
                })
            ]),
        ])
        (navigationController.topViewController as? ViewController)?.present(sheet, in: .window(.root))
    }
}
