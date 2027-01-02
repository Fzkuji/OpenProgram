import AccountContext
import AppBundle
import ChatTextInputPanelNode
import ContextUI
import Display
import Foundation
import SwiftSignalKit
import TelegramCore
import TelegramPresentationData
import UIKit

/// Formatting and native Liquid Glass context menu for the inline model, harness,
/// thinking effort, and permissions chip in `ChatTextInputPanelNode`.
enum TurnComposerMenu {
    static func shortHarnessLabel(_ harness: String) -> String {
        switch harness {
        case "", TelegramHarnessOption.none:
            return ""
        case "claude-code":
            return "Claude Code"
        case "codex":
            return "Codex"
        case "gemini-cli":
            return "Gemini CLI"
        case "antigravity":
            return "Antigravity"
        case "deepseek-harness":
            return "DeepSeek"
        case "hermes":
            return "Hermes"
        case "cursor":
            return "Cursor"
        case "opencode":
            return "OpenCode"
        case "copilot":
            return "Copilot"
        case "goose":
            return "Goose"
        case "grok":
            return "Grok"
        case "pi":
            return "Pi"
        default:
            if harness.hasPrefix("acp-") {
                let tail = String(harness.dropFirst("acp-".count))
                return tail.isEmpty ? harness : tail
            }
            return harness
        }
    }

    static func bareModelName(_ model: String) -> String {
        guard !model.isEmpty else {
            return ""
        }
        if let slash = model.lastIndex(of: "/") {
            let tail = String(model[model.index(after: slash)...])
            if !tail.isEmpty {
                return tail
            }
        }
        if let colon = model.firstIndex(of: ":") {
            let tail = String(model[model.index(after: colon)...])
            if !tail.isEmpty {
                return tail
            }
        }
        return model
    }

    static func shortEffortLabel(_ effort: String, zh: Bool) -> String {
        switch effort {
        case "", "default":
            return ""
        case "off":
            return zh ? "关闭" : "Off"
        case "minimal":
            return zh ? "最低" : "Min"
        case "low":
            return zh ? "低" : "Low"
        case "medium":
            return zh ? "中" : "Med"
        case "high":
            return zh ? "高" : "High"
        case "xhigh":
            return zh ? "很高" : "XHigh"
        case "max":
            return zh ? "最高" : "Max"
        default:
            return effort
        }
    }

    static func chipState(settings: TelegramGlance.Settings?, zh: Bool) -> OpenProgramTurnComposer.ChipState {
        let harness = settings?.harness ?? ""
        let harnessLabel = self.shortHarnessLabel(harness)
        let model = self.bareModelName(TelegramModelOption.label(provider: settings?.provider ?? "", model: settings?.model ?? "", zh: zh))
        let effort = settings?.effort ?? "default"
        let permission = settings?.permission ?? ""

        let modelTitle: String
        if model.isEmpty {
            modelTitle = harnessLabel.isEmpty ? (zh ? "模型" : "Model") : harnessLabel
        } else if !harnessLabel.isEmpty && !model.lowercased().hasPrefix(harnessLabel.lowercased()) {
            modelTitle = "\(harnessLabel) · \(model)"
        } else {
            modelTitle = model
        }

        // A branch in a worktree of its own writes elsewhere than in the chat's folder: that is in sight.
        let worktree = settings?.worktree?.name ?? ""
        let effortTitle = self.shortEffortLabel(effort, zh: zh)
        let isMax = effort == "max"

        var spoken: [String] = []
        spoken.append((zh ? "执行器 " : "Harness ") + (harnessLabel.isEmpty ? "OpenProgram" : harnessLabel))
        spoken.append((zh ? "模型 " : "Model ") + (model.isEmpty ? (zh ? "默认" : "Default") : model))
        if !effortTitle.isEmpty {
            spoken.append((zh ? "思考强度 " : "Thinking ") + labelForThinking(effort, zh: zh))
        }
        if !worktree.isEmpty {
            spoken.append("Worktree " + worktree)
        }
        if !permission.isEmpty {
            spoken.append((zh ? "权限 " : "Permissions ") + labelForPermission(permission, harness: harness, zh: zh))
        }
        return OpenProgramTurnComposer.ChipState(
            modelTitle: modelTitle,
            effortTitle: [effortTitle, worktree.count > 14 ? worktree.prefix(13) + "…" : worktree].filter { !$0.isEmpty }.joined(separator: " · "),
            isMax: isMax,
            accessibilityLabel: spoken.joined(separator: ", ")
        )
    }

    static func makeController(
        context: AccountContext,
        peerId: EnginePeer.Id,
        threadId: Int64?,
        sourceView: UIView,
        dismissDelay: @escaping () -> Double,
        requestImmediateLayout: @escaping () -> Void
    ) -> ContextController? {
        guard OpenProgramHooksSetup.resolveRow(of: peerId) != nil else {
            return nil
        }
        let presentationData = context.sharedContext.currentPresentationData.with { $0 }
        let session = TurnComposerMenuSession(
            context: context,
            peerId: peerId,
            threadId: threadId,
            zh: AppLanguage.isChinese,
            isDraft: OpenProgramHooksSetup.resolveTopic(threadId) == nil,
            dismissDelay: dismissDelay,
            requestImmediateLayout: requestImmediateLayout
        )
        let controller = makeContextController(
            context: context,
            presentationData: presentationData,
            source: .reference(TurnComposerReferenceSource(sourceView: sourceView)),
            items: .single(ContextController.Items(content: .list(session.makeRootItems()))),
            gesture: nil
        )
        controller.willDismiss = {
            session.markDismissed()
        }
        controller.dismissedForCancel = {
            session.markDismissed()
        }
        return controller
    }
}

/// Holds menu state and builds items without strong self-capturing closure cycles
/// or strong references to `ContextControllerProtocol`.
private final class TurnComposerMenuSession {
    private let context: AccountContext
    private let peerId: EnginePeer.Id
    private let threadId: Int64?
    private let zh: Bool
    private let isDraft: Bool
    private let dismissDelay: () -> Double
    private let requestImmediateLayout: () -> Void

    private var token: Int = 0
    private var dismissed: Bool = false

    init(
        context: AccountContext,
        peerId: EnginePeer.Id,
        threadId: Int64?,
        zh: Bool,
        isDraft: Bool,
        dismissDelay: @escaping () -> Double,
        requestImmediateLayout: @escaping () -> Void
    ) {
        self.context = context
        self.peerId = peerId
        self.threadId = threadId
        self.zh = zh
        self.isDraft = isDraft
        self.dismissDelay = dismissDelay
        self.requestImmediateLayout = requestImmediateLayout
    }

    func markDismissed() {
        self.dismissed = true
        self.token += 1
    }

    private func currentGlance() -> TelegramGlance.Settings? {
        return OpenProgramHooksSetup.glanceSettings(peerId: self.peerId, threadId: self.threadId)
    }

    private static func icon(_ name: String) -> (PresentationTheme) -> UIImage? {
        return { theme in
            generateTintedImage(image: UIImage(bundleImageName: name), color: theme.contextMenu.primaryColor)
        }
    }

    private static func checkIcon(_ checked: Bool) -> (PresentationTheme) -> UIImage? {
        return { theme in
            checked
                ? generateTintedImage(image: UIImage(bundleImageName: "Chat/Context Menu/Check"), color: theme.contextMenu.primaryColor)
                : UIImage()
        }
    }

    private func finishDismiss(_ dismiss: @escaping (ContextMenuActionResult) -> Void) {
        self.markDismissed()
        let delay = self.dismissDelay()
        if delay > 0.0 {
            DispatchQueue.main.asyncAfter(deadline: .now() + delay) {
                dismiss(.default)
            }
        } else {
            dismiss(.default)
        }
    }

    private func applyChoice(_ choice: TelegramChoice, dismiss: @escaping (ContextMenuActionResult) -> Void) {
        let peerId = self.peerId
        let threadId = self.threadId
        let requestImmediateLayout = self.requestImmediateLayout
        TelegramServer.shared.queue.async {
            if let chat = OpenProgramHooksSetup.resolveChat(peerId: peerId, threadId: threadId) {
                chat.world.choose(choice, for: chat)
            } else if let row = OpenProgramHooksSetup.resolveRow(of: peerId) {
                TelegramServer.shared.catalogue.chooseDraft(choice, for: row)
            }
            DispatchQueue.main.async {
                requestImmediateLayout()
            }
        }
        self.finishDismiss(dismiss)
    }

    private func replace(_ controller: ContextControllerProtocol?, items: [ContextMenuItem]) {
        guard !self.dismissed, let controller else {
            return
        }
        controller.setItems(.single(ContextController.Items(content: .list(items))), minHeight: nil, animated: true)
    }

    private func backHeader() -> [ContextMenuItem] {
        return [
            .action(ContextMenuActionItem(
                text: self.zh ? "返回" : "Back",
                textLayout: .singleLine,
                icon: Self.icon("Chat/Context Menu/Back"),
                iconPosition: .left,
                action: { c, _ in
                    self.token += 1
                    self.replace(c, items: self.makeRootItems())
                }
            )),
            .separator,
        ]
    }

    private func showStatusSubmenu(on controller: ContextControllerProtocol?, message: String) {
        let noAction: ((ContextMenuActionItem.Action) -> Void)? = nil
        let items = self.backHeader() + [
            .action(ContextMenuActionItem(
                text: message,
                textColor: .disabled,
                textLayout: .multiline,
                icon: { _ in nil },
                action: noAction
            )),
        ]
        self.replace(controller, items: items)
    }

    private func withTarget(
        on controller: ContextControllerProtocol?,
        loadingText: String,
        run: @escaping (_ target: TurnSettingsTarget, _ done: @escaping ([ContextMenuItem]) -> Void) -> Void
    ) {
        self.token += 1
        let expected = self.token
        self.showStatusSubmenu(on: controller, message: loadingText)
        let peerId = self.peerId
        let threadId = self.threadId
        let zh = self.zh
        TelegramServer.shared.queue.async { [weak controller] in
            let catalogue = TelegramServer.shared.catalogue
            let target: TurnSettingsTarget?
            if let chat = OpenProgramHooksSetup.resolveChat(peerId: peerId, threadId: threadId) {
                target = .chat(chat)
            } else if let row = OpenProgramHooksSetup.resolveRow(of: peerId), let home = catalogue.home(of: row) {
                target = .draft(row: row, world: home.world)
            } else {
                target = nil
            }
            guard let target else {
                DispatchQueue.main.async { [weak controller] in
                    guard let controller, self.token == expected, !self.dismissed else { return }
                    self.showStatusSubmenu(on: controller, message: zh ? "当前没有可用的电脑。" : "No computer available.")
                }
                return
            }
            if let absence = catalogue.absence(of: target.world, seen: false) {
                DispatchQueue.main.async { [weak controller] in
                    guard let controller, self.token == expected, !self.dismissed else { return }
                    self.showStatusSubmenu(on: controller, message: absence + (zh ? "。" : "."))
                }
                return
            }
            run(target) { [weak controller] optionItems in
                DispatchQueue.main.async { [weak controller] in
                    guard let controller, self.token == expected, !self.dismissed else { return }
                    if optionItems.isEmpty {
                        self.showStatusSubmenu(on: controller, message: zh ? "电脑没有给出可选项。" : "No options available.")
                    } else {
                        self.replace(controller, items: self.backHeader() + optionItems)
                    }
                }
            }
        }
    }

    private func openHarnessSubmenu(on controller: ContextControllerProtocol?) {
        let currentHarness = self.currentGlance()?.harness ?? ""
        let selectedId = currentHarness.isEmpty ? TelegramHarnessOption.none : currentHarness
        let zh = self.zh
        self.withTarget(on: controller, loadingText: zh ? "正在加载执行器…" : "Loading harnesses…") { target, done in
            let handle: ([TelegramHarnessOption]?) -> Void = { harnesses in
                let items: [ContextMenuItem] = (harnesses ?? []).map { harness in
                    let detailParts = harness.id == TelegramHarnessOption.none
                        ? [zh ? "内置" : "Built-in"]
                        : [harness.version, harness.signedIn ? "" : (zh ? "未登录" : "Not signed in")]
                    let detail = detailParts.filter { !$0.isEmpty }.joined(separator: " · ")
                    let selected = harness.id == selectedId
                    return .action(ContextMenuActionItem(
                        text: harness.name,
                        textLayout: detail.isEmpty ? .singleLine : .secondLineWithValue(detail),
                        icon: Self.checkIcon(selected),
                        action: { _, dismiss in
                            self.applyChoice(.harness(
                                id: harness.id,
                                provider: harness.first?.provider ?? "",
                                model: harness.first?.id ?? "",
                                efforts: harness.first?.efforts ?? []
                            ), dismiss: dismiss)
                        },
                        accessibilityIsSelected: selected
                    ))
                }
                done(items)
            }
            switch target {
            case let .chat(chat):
                target.world.readHarnesses(for: chat, completion: handle)
            case .draft:
                target.world.readHarnesses(sessionId: "", completion: handle)
            }
        }
    }

    private func openModelSubmenu(on controller: ContextControllerProtocol?) {
        let glance = self.currentGlance()
        let selectedKey = "\(glance?.provider ?? ""):\(glance?.model ?? "")"
        let currentHarness = glance?.harness ?? ""
        let zh = self.zh
        self.withTarget(on: controller, loadingText: zh ? "正在加载模型…" : "Loading models…") { target, done in
            let handle: ([TelegramModelOption], Bool) -> Void = { models, complete in
                guard complete || !models.isEmpty else {
                    return
                }
                let items: [ContextMenuItem] = models.map { model in
                    let selected = model.key == selectedKey || (selectedKey == ":\(model.id)")
                    return .action(ContextMenuActionItem(
                        text: model.name,
                        textLayout: model.source.isEmpty ? .singleLine : .secondLineWithValue(model.source),
                        icon: Self.checkIcon(selected),
                        action: { _, dismiss in
                            self.applyChoice(.model(provider: model.provider, id: model.id, efforts: model.efforts), dismiss: dismiss)
                        },
                        accessibilityIsSelected: selected
                    ))
                }
                done(items)
            }
            switch target {
            case let .chat(chat):
                target.world.readModels(for: chat, handle)
            case .draft:
                target.world.readModels(sessionId: "", harness: currentHarness, handle)
            }
        }
    }

    private func openThinkingSubmenu(on controller: ContextControllerProtocol?) {
        let current = self.currentGlance()?.effort ?? "default"
        let zh = self.zh
        self.withTarget(on: controller, loadingText: zh ? "正在加载思考强度…" : "Loading thinking levels…") { target, done in
            let handle: ([String]?) -> Void = { levels in
                let named = ["default"] + (levels ?? [])
                let ordered = named.contains(current) ? named : named + [current]
                let items: [ContextMenuItem] = ordered.map { level in
                    let selected = level == current
                    return .action(ContextMenuActionItem(
                        text: labelForThinking(level, zh: zh),
                        textLayout: .singleLine,
                        icon: Self.checkIcon(selected),
                        action: { _, dismiss in
                            self.applyChoice(.effort(level), dismiss: dismiss)
                        },
                        accessibilityIsSelected: selected
                    ))
                }
                done(items)
            }
            switch target {
            case let .chat(chat):
                target.world.readEfforts(of: chat, completion: handle)
            case let .draft(row, _):
                target.world.readEfforts(sessionId: nil, choices: target.world.catalogue.draftChoices(for: row), completion: handle)
            }
        }
    }

    private func openPermissionsSubmenu(on controller: ContextControllerProtocol?) {
        self.token += 1
        let glance = self.currentGlance()
        let (permission, harness) = (glance?.permission ?? "", glance?.harness ?? "")
        let current = TelegramPermissionModes.shown(permission, harness: harness)
        let items = self.backHeader() + TelegramPermissionModes.offered(current: permission, harness: harness, zh: self.zh).map { mode in
            let selected = mode.id == current
            return ContextMenuItem.action(ContextMenuActionItem(
                text: mode.name,
                textLayout: .singleLine,
                icon: Self.checkIcon(selected),
                action: { _, dismiss in
                    self.applyChoice(.permission(mode.id), dismiss: dismiss)
                },
                accessibilityIsSelected: selected
            ))
        }
        self.replace(controller, items: items)
    }

    private func openWorktreeSubmenu(_ worktree: TelegramWorktree, on controller: ContextControllerProtocol?) {
        self.token += 1
        let message: String
        if worktree.name.isEmpty {
            message = self.zh ? "这个分支直接在 \(worktree.repository) 里工作。" : "This branch works in \(worktree.repository)."
        } else {
            message = worktree.path + "\n" + (self.zh
                ? "\(worktree.repository) 的分支 \(worktree.branch)。合并前工作目录保持不动。"
                : "Branch \(worktree.branch) of \(worktree.repository). The checkout is untouched until you merge.")
        }
        self.showStatusSubmenu(on: controller, message: message)
    }

    func makeRootItems() -> [ContextMenuItem] {
        let zh = self.zh
        let glance = self.currentGlance()
        let harnessLabel = TurnComposerMenu.shortHarnessLabel(glance?.harness ?? "")
        let harnessValue = harnessLabel.isEmpty ? "OpenProgram" : harnessLabel
        let bareModel = TurnComposerMenu.bareModelName(TelegramModelOption.label(provider: glance?.provider ?? "", model: glance?.model ?? "", zh: zh))
        let modelValue = bareModel.isEmpty ? (zh ? "默认" : "Default") : bareModel
        let effortValue = labelForThinking(glance?.effort ?? "default", zh: zh)
        let permissionValue = labelForPermission(glance?.permission ?? "", harness: glance?.harness ?? "", zh: zh, isDraft: self.isDraft)

        let worktree: [ContextMenuItem] = (glance?.worktree).map { worktree in
            [.action(ContextMenuActionItem(
                text: "Worktree",
                textLayout: .secondLineWithValue(worktree.name.isEmpty ? (zh ? "工作目录" : "Checkout") : worktree.name),
                icon: Self.icon("Chat/Context Menu/Folder"),
                action: { c, _ in
                    self.openWorktreeSubmenu(worktree, on: c)
                }
            ))]
        } ?? []
        return [
            .action(ContextMenuActionItem(
                text: zh ? "执行器" : "Harness",
                textLayout: .secondLineWithValue(harnessValue),
                icon: Self.icon("Chat/Context Menu/Bots"),
                action: { c, _ in
                    self.openHarnessSubmenu(on: c)
                }
            )),
            .action(ContextMenuActionItem(
                text: zh ? "模型" : "Model",
                textLayout: .secondLineWithValue(modelValue),
                icon: Self.icon("Chat/Context Menu/Stars"),
                action: { c, _ in
                    self.openModelSubmenu(on: c)
                }
            )),
            .action(ContextMenuActionItem(
                text: zh ? "思考强度" : "Thinking",
                textLayout: .secondLineWithValue(effortValue),
                icon: Self.icon("Chat/Context Menu/Speed"),
                action: { c, _ in
                    self.openThinkingSubmenu(on: c)
                }
            )),
            .action(ContextMenuActionItem(
                text: zh ? "权限模式" : "Permissions",
                textLayout: .secondLineWithValue(permissionValue),
                icon: Self.icon("Chat/Context Menu/Lock"),
                action: { c, _ in
                    self.openPermissionsSubmenu(on: c)
                }
            )),
        ] + worktree + [
            .separator,
            .action(ContextMenuActionItem(
                text: zh ? "全部对话设置…" : "All Turn Settings…",
                textLayout: .singleLine,
                icon: Self.icon("Chat/Context Menu/Settings"),
                action: { _, dismiss in
                    self.markDismissed()
                    dismiss(.dismissWithoutContent)
                    OpenProgramHooksSetup.openTurnSettings(context: self.context, peerId: self.peerId, threadId: self.threadId)
                }
            )),
        ]
    }
}

private final class TurnComposerReferenceSource: ContextReferenceContentSource {
    private weak var sourceView: UIView?

    /// Opens over the keyboard without dismissing it while composing.
    var forceDisplayBelowKeyboard: Bool {
        return true
    }

    init(sourceView: UIView) {
        self.sourceView = sourceView
    }

    func transitionInfo() -> ContextControllerReferenceViewInfo? {
        guard let sourceView = self.sourceView else {
            return nil
        }
        let bounds = sourceView.window?.bounds ?? UIScreen.main.bounds
        return ContextControllerReferenceViewInfo(
            referenceView: sourceView,
            contentAreaInScreenSpace: bounds,
            actionsPosition: .top,
            morphedActionsAlignment: .leading
        )
    }
}
