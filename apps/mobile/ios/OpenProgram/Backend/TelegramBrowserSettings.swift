import Foundation
import TelegramApi

/// Settings > Privacy and Security > Open Links In: whether links open in the
/// app or in a browser, and the sites that open the other way. A datacenter
/// keeps this for an account; here the phone does.
extension TelegramServer {
    private struct BrowserSettings: Codable {
        struct Site: Codable {
            let domain: String
            let url: String

            var exception: Api.WebDomainException {
                return .webDomainException(.init(flags: 0, domain: self.domain, url: self.url, title: self.domain, favicon: nil))
            }
        }

        private static let key = "browser.v1"

        var opensOutside = false
        var outside: [Site] = []
        var inside: [Site] = []

        static var kept: BrowserSettings {
            return UserDefaults.standard.data(forKey: self.key).flatMap { try? JSONDecoder().decode(BrowserSettings.self, from: $0) } ?? BrowserSettings()
        }

        func keep() -> TelegramAnswer {
            UserDefaults.standard.set(try? JSONEncoder().encode(self), forKey: Self.key)
            return self.answer
        }

        var answer: TelegramAnswer {
            return .value(TelegramResponse.data(Api.account.WebBrowserSettings.webBrowserSettings(.init(flags: self.opensOutside ? bits(0) : 0, externalExceptions: self.outside.map(\.exception), inappExceptions: self.inside.map(\.exception), hash: 0))))
        }
    }

    func registerBrowserSettings() {
        self.on("account.getWebBrowserSettings") { _ in
            return BrowserSettings.kept.answer
        }
        self.on("account.updateWebBrowserSettings") { request in
            var settings = BrowserSettings.kept
            settings.opensOutside = request.flag(0)
            return settings.keep()
        }
        self.on("account.toggleWebBrowserSettingsException") { request in
            let text = request.string("url")
            guard let domain = (URL(string: text)?.host ?? URL(string: "https://" + text)?.host)?.lowercased() else {
                return .error(400, "URL_INVALID")
            }
            let site = BrowserSettings.Site(domain: domain, url: text)
            // Without the flag the site has no exception of either kind any more.
            var opensOutside: Bool?
            if case .boolTrue? = request["open_external_browser"] as? Api.Bool {
                opensOutside = true
            } else if request["open_external_browser"] != nil {
                opensOutside = false
            }
            let isRemoved = request.flag(1)
            var settings = BrowserSettings.kept
            if opensOutside != false {
                settings.outside.removeAll(where: { $0.domain == domain })
            }
            if opensOutside != true {
                settings.inside.removeAll(where: { $0.domain == domain })
            }
            if !isRemoved, let opensOutside {
                if opensOutside {
                    settings.outside.append(site)
                } else {
                    settings.inside.append(site)
                }
            }
            _ = settings.keep()
            let flags = (opensOutside == nil ? 0 : bits(0)) | (isRemoved ? bits(1) : 0)
            let update = Api.Update.updateWebBrowserException(.init(flags: flags, openExternalBrowser: opensOutside.map { $0 ? .boolTrue : .boolFalse }, exception: site.exception))
            return .value(TelegramResponse.data(Api.Updates.updates(.init(updates: [update], users: [], chats: [], date: Int32(Date().timeIntervalSince1970), seq: 0))))
        }
        self.on("account.deleteWebBrowserSettingsExceptions") { _ in
            var settings = BrowserSettings.kept
            settings.outside = []
            settings.inside = []
            return settings.keep()
        }
    }
}
