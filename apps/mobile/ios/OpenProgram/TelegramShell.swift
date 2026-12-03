import UIKit
import Display
import ComponentFlow
import TabBarComponent
import TelegramPresentationData

/// The app's home as Telegram's (TelegramKit: Telegram iOS's interface
/// code): its tab bar over every tab's first page, and the Projects tab as
/// its chat list. It lies over the web view; where it shows nothing the
/// touches reach the page below. The page says where it is (`route`), and
/// a tab or a row tells the page where to go (`openprogram-mobile-navigate`).
final class TelegramShell: UIView {
    enum Tab: String, CaseIterable {
        case agents
        case chats
        case settings

        var path: String {
            switch self {
            case .agents: return "/agents"
            case .chats: return "/chats"
            case .settings: return "/settings"
            }
        }
    }

    /// Where the page is.
    var route: String = "/chats" {
        didSet { if route != oldValue { update(transition: .immediate) } }
    }
    /// Asks the page to go somewhere; `replace` for a tab, which takes the page's place.
    var navigate: (String, Bool) -> Void = { _, _ in }

    private let home = UIView()
    private let tabBar = ComponentView<Empty>()
    private var items: [Tab: UITabBarItem] = [:]
    private var isSearchActive = false
    private var theme: PresentationTheme
    private let strings = PresentationStrings()

    override init(frame: CGRect) {
        theme = TelegramShell.theme(dark: UITraitCollection.current.userInterfaceStyle == .dark)
        super.init(frame: frame)
        // Telegram's tabs, as TelegramRootController makes them: Contacts,
        // Chats and Settings, here Agents, Projects and Settings.
        items[.agents] = UITabBarItem(title: "Agents", image: UIImage(bundleImageName: "Chat List/Tabs/IconContacts")?.withRenderingMode(.alwaysTemplate), tag: 0)
        items[.chats] = UITabBarItem(title: "Projects", image: UIImage(bundleImageName: "Chat List/Tabs/IconChats")?.withRenderingMode(.alwaysTemplate), tag: 1)
        items[.settings] = UITabBarItem(title: "Settings", image: UIImage(bundleImageName: "Chat List/Tabs/IconSettings")?.withRenderingMode(.alwaysTemplate), tag: 2)
        addSubview(home)
        registerForTraitChanges([UITraitUserInterfaceStyle.self]) { (self: TelegramShell, _) in
            self.theme = TelegramShell.theme(dark: self.traitCollection.userInterfaceStyle == .dark)
            self.update(transition: .immediate)
        }
    }

    required init?(coder: NSCoder) { fatalError() }

    /// Telegram's default themes: Day Classic, and Night for dark mode.
    private static func theme(dark: Bool) -> PresentationTheme {
        return dark
            ? makeDefaultDarkPresentationTheme(preview: false)
            : makeDefaultDayPresentationTheme(serviceBackgroundColor: nil, day: false, preview: false)
    }

    /// The tab whose first page the page is on, if any.
    private var tab: Tab? {
        let path = URLComponents(string: route)?.path ?? route
        let query = URLComponents(string: route)?.queryItems ?? []
        switch path {
        case "/", "/chats": return query.isEmpty ? .chats : nil
        case "/agents": return .agents
        case "/settings": return .settings
        default: return nil
        }
    }

    override func layoutSubviews() {
        super.layoutSubviews()
        update(transition: .immediate)
    }

    override func hitTest(_ point: CGPoint, with event: UIEvent?) -> UIView? {
        let view = super.hitTest(point, with: event)
        return view === self ? nil : view
    }

    private func update(transition: ComponentTransition) {
        let size = bounds.size
        guard size.width > 0 else { return }
        let tab = self.tab

        home.isHidden = tab != .chats
        home.frame = bounds
        home.backgroundColor = theme.list.plainBackgroundColor

        // TabBarControllerNode.updateImpl, for a phone in portrait: iOS 27's
        // system layout, floated 21pt from the sides and at least 21pt
        // above the bottom edge.
        let bottomInset = safeAreaInsets.bottom
        let tabBarBottomInset = max(21.0, bottomInset - 13.0)
        let tabBarSideInset: CGFloat = 21.0
        let order: [Tab] = [.agents, .chats, .settings]
        let tabBarSize = tabBar.update(
            transition: transition,
            component: AnyComponent(TabBarComponent(
                theme: theme,
                strings: strings,
                items: order.map { item in
                    TabBarComponent.Item(
                        content: .tabBarItem(items[item]!),
                        action: { [weak self] _ in
                            guard let self, item != self.tab else { return }
                            self.navigate(item.path, true)
                        },
                        doubleTapAction: nil,
                        contextAction: nil
                    )
                },
                search: tab == .chats ? TabBarComponent.Search(
                    isActive: isSearchActive,
                    activate: { [weak self] in
                        self?.isSearchActive = true
                        self?.update(transition: .spring(duration: 0.4))
                    },
                    deactivate: { [weak self] in
                        self?.isSearchActive = false
                        self?.update(transition: .spring(duration: 0.4))
                    }
                ) : nil,
                selectedId: tab.flatMap { items[$0] }.map { AnyHashable(ObjectIdentifier($0)) },
                outerInsets: UIEdgeInsets(top: 0.0, left: tabBarSideInset, bottom: tabBarBottomInset, right: tabBarSideInset),
                axis: .horizontal,
                isCompact: false,
                usesSystemLayout: true
            )),
            environment: {},
            containerSize: CGSize(width: size.width - tabBarSideInset * 2.0, height: 100.0)
        )
        if let view = tabBar.view {
            if view.superview == nil { addSubview(view) }
            view.isHidden = tab == nil
            let centeredX = floor((size.width - tabBarSize.width) * 0.5 * UIScreenScale + 0.5) / UIScreenScale
            transition.setFrame(view: view, frame: CGRect(origin: CGPoint(x: centeredX, y: size.height - tabBarSize.height - tabBarBottomInset), size: tabBarSize))
        }
    }
}
