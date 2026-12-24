import AccountContext
import AsyncDisplayKit
import AuthorizationUtils
import Combine
import DeviceAccess
import Display
import LegacyComponents
import Markdown
import OverlayStatusController
import PresentationDataUtils
import QrCodeUI
import SolidRoundedButtonNode
import SwiftSignalKit
import TelegramPresentationData
import UIKit

/// The first screen, while no computer is paired. The phone has no sign-in; it
/// is paired with a computer by the code the computer shows. It is Telegram's
/// first screen (AuthorizationSequenceSplashController and its
/// RMIntroViewController) with this app's name, words and picture: their
/// places, fonts, colors and buttons. Scanner, progress and alerts are
/// Telegram's own.
final class PairingController: ViewController {
    private let context: AccountContext
    private var presentationData: PresentationData
    private var presentationDataDisposable: Disposable?
    private var observers = Set<AnyCancellable>()
    private var validLayout: ContainerViewLayout?
    private var busy = false

    private let logo = UIImageView(image: UIImage(named: "Logo"))
    private let headline = UILabel()
    private let directions = UILabel()
    private let scanButton: SolidRoundedButtonNode
    private let pasteButton = TGModernButton()
    private let demoButton = TGModernButton()

    init(context: AccountContext) {
        self.context = context
        self.presentationData = context.sharedContext.currentPresentationData.with { $0 }
        self.scanButton = SolidRoundedButtonNode(title: "", theme: SolidRoundedButtonTheme(theme: self.presentationData.theme), glass: false, height: 50.0, cornerRadius: 50.0 * 0.5, isShimmering: true)

        super.init(navigationBarPresentationData: nil)

        self._hasGlassStyle = true
        self.supportedOrientations = ViewControllerSupportedOrientations(regularSize: .all, compactSize: .portrait)
        self.statusBar.statusBarStyle = self.presentationData.theme.intro.statusBarStyle.style
    }

    required init(coder aDecoder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    deinit {
        self.presentationDataDisposable?.dispose()
    }

    override func loadDisplayNode() {
        self.displayNode = ASDisplayNode()
        self.displayNodeDidLoad()

        let view = self.displayNode.view
        view.disablesInteractiveTransitionGestureRecognizer = true

        self.headline.font = UIFont.boldSystemFont(ofSize: 35.0)
        self.headline.textAlignment = .center
        self.headline.text = "OpenProgram"
        self.headline.accessibilityTraits = [.staticText, .header]
        self.directions.numberOfLines = 0
        for part in [self.logo, self.headline, self.directions] {
            view.addSubview(part)
        }

        self.displayNode.addSubnode(self.scanButton)
        self.scanButton.pressed = { [weak self] in
            self?.scan()
        }
        for (button, action) in [(self.pasteButton, #selector(self.pastePressed)), (self.demoButton, #selector(self.demoPressed))] {
            button.modernHighlight = true
            button.titleLabel?.font = UIFont.systemFont(ofSize: 18.0)
            button.addTarget(self, action: action, for: .touchUpInside)
            view.addSubview(button)
        }

        self.updatePresentation()
        self.presentationDataDisposable = (self.context.sharedContext.presentationData
        |> deliverOnMainQueue).start(next: { [weak self] presentationData in
            guard let self, self.presentationData !== presentationData else {
                return
            }
            self.presentationData = presentationData
            self.updatePresentation()
        })
    }

    private func updatePresentation() {
        let theme = self.presentationData.theme
        self.statusBar.statusBarStyle = theme.intro.statusBarStyle.style
        (self.navigationController as? NavigationController)?.updateTheme(NavigationControllerTheme(presentationTheme: theme))
        self.displayNode.backgroundColor = theme.list.plainBackgroundColor
        self.headline.textColor = theme.list.itemPrimaryTextColor

        let body = MarkdownAttributeSet(font: UIFont.systemFont(ofSize: Places.fontSize), textColor: theme.list.itemPrimaryTextColor)
        let bold = MarkdownAttributeSet(font: UIFont.boldSystemFont(ofSize: Places.fontSize), textColor: theme.list.itemPrimaryTextColor)
        let text = NSMutableAttributedString(attributedString: parseMarkdownIntoAttributedString(self.say(
            "In OpenProgram on the computer, open **\(Self.path("Settings", "Devices", "Add device", "Phone or tablet"))** and scan the code it shows.",
            "在电脑的 OpenProgram 里打开 **\(Self.path("设置", "设备", "添加设备", "手机或平板"))**，扫它显示的二维码。"
        ), attributes: MarkdownAttributes(body: body, bold: bold, link: body, linkAttribute: { _ in nil })))
        let style = NSMutableParagraphStyle()
        style.lineSpacing = Places.lineSpacing
        style.lineBreakMode = .byWordWrapping
        style.alignment = .center
        text.addAttribute(.paragraphStyle, value: style, range: NSRange(location: 0, length: text.length))
        self.directions.attributedText = text

        self.scanButton.updateTheme(SolidRoundedButtonTheme(theme: theme))
        self.scanButton.title = self.presentationData.strings.AuthSessions_AddDevice_ScanTitle
        self.pasteButton.setTitle(self.say("Paste Link", "粘贴链接"), for: .normal)
        self.demoButton.setTitle(self.say("Explore Demo", "体验演示模式"), for: .normal)
        for button in [self.pasteButton, self.demoButton] {
            button.setTitleColor(theme.list.itemAccentColor)
            button.sizeToFit()
        }

        if let layout = self.validLayout {
            self.updateLayout(layout)
        }
    }

    /// The names of menus, each whole on its line: a line of Chinese may end
    /// between any two characters that no word joiner stands between.
    private static func path(_ names: String...) -> String {
        return names.map { name in
            name.map { $0 == " " ? "\u{a0}" : String($0) }.joined(separator: name.utf8.count == name.count ? "" : "\u{2060}")
        }.joined(separator: "\u{a0}→ ")
    }

    // MARK: Layout

    /// Where RMIntroViewController puts things, by the longer side of the screen.
    private struct Places {
        /// Top of the 200 points its picture turns in.
        let picture: CGFloat
        /// Top of the page with title and text.
        let page: CGFloat
        /// From the start button's top to the bottom of the screen.
        let button: CGFloat
        /// How much a text button below lifts it.
        let spread: CGFloat
        /// From a button to the text button below it.
        let offset: CGFloat

        static let isPad = UIDevice.current.userInterfaceIdiom == .pad
        static let fontSize: CGFloat = isPad ? 22.0 : 17.0
        static let lineSpacing: CGFloat = isPad ? 4.0 : 3.0
        static let pictureArea: CGFloat = isPad ? 240.0 : 200.0
        /// The sphere's size in that area.
        static let pictureSide: CGFloat = isPad ? 178.0 : 148.0

        init(picture: CGFloat, page: CGFloat, button: CGFloat, spread: CGFloat = 60.0, offset: CGFloat = 26.0) {
            self.picture = picture
            self.page = page
            self.button = button
            self.spread = spread
            self.offset = offset
        }

        init(size: CGSize) {
            let side = Int(max(size.width, size.height))
            let isVertical = size.height > size.width
            if Self.isPad {
                if side == 1366 {
                    self.init(picture: isVertical ? 331.0 : 221.0, page: isVertical ? 605.0 : 435.0, button: 120.0)
                } else {
                    self.init(picture: isVertical ? 211.0 : 121.0, page: isVertical ? 485.0 : 335.0, button: 120.0)
                }
                return
            }
            switch side {
            case 568:
                self.init(picture: 62.0, page: 245.0, button: 75.0, spread: 50.0, offset: 20.0)
            case 667:
                self.init(picture: 87.0, page: 295.0, button: 80.0)
            case 896:
                self.init(picture: 147.0, page: 370.0, button: 105.0)
            default:
                self.init(picture: 107.0, page: 330.0, button: 95.0)
            }
        }
    }

    override func containerLayoutUpdated(_ layout: ContainerViewLayout, transition: ContainedViewLayoutTransition) {
        super.containerLayoutUpdated(layout, transition: transition)

        self.validLayout = layout
        if case let .animated(duration, _) = transition {
            UIView.animate(withDuration: duration) {
                self.updateLayout(layout)
            }
        } else {
            self.updateLayout(layout)
        }
    }

    private func updateLayout(_ layout: ContainerViewLayout) {
        let band = authorizationContentBand(layout: layout)
        let places = Places(size: CGSize(width: band.width, height: layout.size.height))
        let center = band.minX + band.width / 2.0

        let picture = Places.pictureSide
        self.logo.frame = CGRect(x: floor(center - picture / 2.0), y: places.picture + floor((Places.pictureArea - picture) / 2.0), width: picture, height: picture)

        // The pages begin 20 points down the screen.
        let page = places.page + 20.0
        self.headline.frame = CGRect(x: band.minX, y: page, width: band.width, height: 72.0)

        // Telegram's texts are two lines, centered in their place. This one
        // begins where they do, and is longer.
        let buttonWidth = min(430.0 - 48.0, band.width - 48.0)
        let textWidth = min(floor(buttonWidth * Places.fontSize / 17.0), band.width - 48.0)
        let textSize = self.directions.sizeThatFits(CGSize(width: textWidth, height: .greatestFiniteMagnitude))
        self.directions.frame = CGRect(x: floor(center - textWidth / 2.0), y: page + (Places.isPad ? 85.0 : 70.0), width: textWidth, height: ceil(textSize.height))

        // One text button there; here another one below it.
        let spacing: CGFloat = 8.0
        var y = layout.size.height - places.button - places.spread - spacing - self.demoButton.bounds.height
        let _ = self.scanButton.updateLayout(width: buttonWidth, transition: .immediate)
        self.scanButton.frame = CGRect(x: floor(center - buttonWidth / 2.0), y: y, width: buttonWidth, height: 50.0)
        y += 50.0 + places.offset
        for button in [self.pasteButton, self.demoButton] {
            let size = button.bounds.size
            button.frame = CGRect(x: floor(center - size.width / 2.0), y: y, width: size.width, height: size.height)
            y += size.height + spacing
        }
    }

    // MARK: What it is asked

    override func viewDidAppear(_ animated: Bool) {
        super.viewDidAppear(animated)

        // Back from the scanner it already listens.
        guard self.observers.isEmpty else {
            return
        }
        let store = ComputerStore.shared
        // Why no computer is left.
        store.$notice
            .receive(on: DispatchQueue.main)
            .sink { [weak self] notice in
                if let notice {
                    self?.tell(notice)
                }
            }
            .store(in: &self.observers)
        // A pairing link the person opened. Anybody can write one, so the
        // person is asked before the phone sends anything to its addresses.
        store.$opened
            .receive(on: DispatchQueue.main)
            .sink { [weak self] opened in
                if let self, let opened {
                    ComputerStore.shared.opened = nil
                    self.ask(opened)
                }
            }
            .store(in: &self.observers)
    }

    private func ask(_ text: String) {
        guard let link = try? PairingLink(text) else {
            return
        }
        self.show(textAlertController(context: self.context, title: PairingLink.questionTitle, text: link.question(ComputerStore.shared.computers), actions: [
            TextAlertAction(type: .genericAction, title: self.presentationData.strings.Common_Cancel, action: {}),
            TextAlertAction(type: .defaultAction, title: self.say("Connect", "连接"), action: { [weak self] in
                self?.pair(text)
            }),
        ]))
    }

    private func scan() {
        DeviceAccess.authorizeAccess(to: .camera(.qrCode), presentationData: self.presentationData, present: { [weak self] controller, arguments in
            controller.presentationArguments = arguments
            self?.show(controller)
        }, openSettings: { [weak self] in
            self?.openSettings()
        }, { [weak self] granted in
            guard let self, granted, self.navigationController?.topViewController === self else {
                return
            }
            // Any code is taken: one that is no pairing link is told so.
            let scanner = QrCodeScanScreen(context: self.context, subject: .customValidated(info: self.presentationData.strings.AuthSessions_AddDevice_ScanInstallInfo, validate: { _ in true }))
            scanner.completion = { [weak self, weak scanner] code in
                scanner?.dismiss()
                if let code {
                    self?.pair(code)
                }
            }
            (self.navigationController as? NavigationController)?.pushViewController(scanner)
        })
    }

    @objc private func pastePressed() {
        if let text = UIPasteboard.general.string {
            self.pair(text)
        }
    }

    @objc private func demoPressed() {
        ComputerStore.shared.enterDemoMode()
    }

    /// Once it is paired, `PairingCover` takes this screen away.
    private func pair(_ link: String) {
        guard !self.busy else {
            return
        }
        self.busy = true
        let progress = OverlayStatusController(theme: self.presentationData.theme, type: .loading(cancelled: nil))
        self.show(progress)
        Task { @MainActor in
            var problem: Error?
            do {
                try await ComputerStore.shared.pair(link: link)
            } catch {
                problem = error
            }
            self.busy = false
            progress.dismiss()
            if let problem {
                self.tell(problem.localizedDescription, of: problem as? PairingError, link: link)
            }
        }
    }

    /// Says it with Telegram's alert, and offers what may help.
    private func tell(_ text: String, of problem: PairingError? = nil, link: String = "") {
        var actions: [TextAlertAction] = []
        if problem?.canRetry == true {
            actions.append(TextAlertAction(type: .defaultAction, title: self.say("Try Again", "重试"), action: { [weak self] in
                self?.pair(link)
            }))
        }
        if problem?.needsLocalNetwork == true {
            actions.append(TextAlertAction(type: .genericAction, title: self.presentationData.strings.AccessDenied_Settings, action: { [weak self] in
                self?.openSettings()
            }))
        }
        actions.append(TextAlertAction(type: actions.isEmpty ? .defaultAction : .genericAction, title: self.presentationData.strings.Common_OK, action: {}))
        // Side by side the way on is the last one, below each other the first.
        let isStack = actions.count > 2
        self.show(textAlertController(context: self.context, title: nil, text: text, actions: isStack ? actions : actions.reversed(), actionLayout: isStack ? .vertical : .horizontal))
    }

    private func show(_ controller: ViewController) {
        self.context.sharedContext.mainWindow?.present(controller, on: .root)
    }

    private func openSettings() {
        self.context.sharedContext.applicationBindings.openSettings()
    }

    private func say(_ english: String, _ chinese: String) -> String {
        return AppLanguage.isChinese ? chinese : english
    }
}
