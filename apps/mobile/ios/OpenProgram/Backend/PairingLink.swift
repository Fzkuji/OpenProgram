import Foundation

/// Why a computer was not paired, in the words the person reads.
enum PairingError: LocalizedError {
    case notALink
    case refused
    /// None of these addresses answered as an OpenProgram.
    case unreachable([String])
    /// The phone's Keychain did not take the credential.
    case notStored

    /// The same link may do later.
    var canRetry: Bool {
        if case .unreachable = self {
            return true
        }
        return false
    }

    /// iOS lets an app reach the local network once the person allowed it.
    var needsLocalNetwork: Bool {
        if case let .unreachable(addresses) = self {
            return addresses.contains(where: ComputerReach.isLocal)
        }
        return false
    }

    var errorDescription: String? {
        let zh = AppLanguage.isChinese
        switch self {
        case .notALink:
            return zh ? "这不是 OpenProgram 的配对码。请在电脑上打开 设置 → 设备 → 添加设备 → 手机或平板。" : "This is not an OpenProgram pairing code. On the computer open Settings → Devices → Add device → Phone or tablet."
        case .refused:
            return zh ? "这个码已过期或已用过，请在电脑上重新生成。" : "This code has expired or was already used. Show a new one on the computer."
        case let .unreachable(addresses):
            let list = AppLanguage.list(addresses.map { $0.replacingOccurrences(of: "http://", with: "").replacingOccurrences(of: "https://", with: "") })
            var text = zh
                ? "\(list) 没有回应。请确认电脑上的 OpenProgram 正在运行、两台设备在同一网络，或在电脑上开启“任何地方”。电脑的防火墙也可能拦截了连接。"
                : "\(list) did not answer. Check that OpenProgram is running on the computer and that both devices are on the same network, or turn on Anywhere on the computer. A firewall on the computer may also block the connection."
            if self.needsLocalNetwork {
                text += zh ? "手机的系统设置中还需要允许 OpenProgram 访问“本地网络”。" : " OpenProgram also needs Local Network turned on in the phone's Settings."
            }
            return text
        case .notStored:
            return zh ? "手机没能保存这台电脑的凭证。请解锁手机后，用电脑上新的配对码重试。" : "The phone could not store the computer's credential. Unlock the phone and try again with a new code from the computer."
        }
    }
}

/// The link of a pairing code: `<origin>/#pair=<code>&via=<origin>…`, or that
/// one inside `https://openprogram.io/pair.html#link=…`, which a phone's camera
/// opens the app with. No other address is a pairing link.
struct PairingLink {
    /// As origins, in the order the link names them.
    let addresses: [String]
    let code: String

    init(_ text: String) throws {
        guard var url = URL(string: text.trimmingCharacters(in: .whitespacesAndNewlines)) else {
            throw PairingError.notALink
        }
        // Unwrap exactly once. Never use the download site as a redemption endpoint.
        if url.host?.lowercased() == "openprogram.io", url.path == "/pair.html" {
            guard url.scheme == "https", url.port == nil, url.user == nil, url.password == nil, url.query == nil,
                  let fragment = URLComponents(url: url, resolvingAgainstBaseURL: false)?.percentEncodedFragment,
                  fragment.hasPrefix("link="),
                  let raw = String(fragment.dropFirst(5)).removingPercentEncoding,
                  let direct = URL(string: raw) else { throw PairingError.notALink }
            url = direct
        }
        guard url.path.isEmpty || url.path == "/", url.query == nil, let first = Self.origin(of: url),
              let fragment = URLComponents(url: url, resolvingAgainstBaseURL: false)?.percentEncodedFragment
        else { throw PairingError.notALink }
        let fields = fragment.split(separator: "&")
        guard let pair = fields.first(where: { $0.hasPrefix("pair=") }),
              let code = String(pair.dropFirst(5)).removingPercentEncoding, !code.isEmpty else {
            throw PairingError.notALink
        }
        var addresses = [first]
        for via in fields where via.hasPrefix("via=") {
            if let value = String(via.dropFirst(4)).removingPercentEncoding,
               let url = URL(string: value), let extra = Self.origin(of: url), !addresses.contains(extra) {
                addresses.append(extra)
            }
        }
        self.addresses = addresses
        self.code = code
    }

    private static func origin(of url: URL) -> String? {
        guard let scheme = url.scheme?.lowercased(), scheme == "http" || scheme == "https",
              url.user == nil, url.password == nil,
              let host = url.host, !host.isEmpty, host.lowercased() != "openprogram.io" else { return nil }
        let formattedHost = host.contains(":") && !host.hasPrefix("[") ? "[\(host)]" : host
        return url.port.map { "\(scheme)://\(formattedHost):\($0)" } ?? "\(scheme)://\(formattedHost)"
    }

    /// What the person reads before the phone sends anything to the link's
    /// addresses: which they are, and whether they are a computer's the phone has.
    func question(_ computers: [Computer]) -> String {
        let zh = AppLanguage.isChinese
        var lines = self.addresses
        if let known = computers.first(where: { !Set($0.addresses).isDisjoint(with: self.addresses) }) {
            lines.append(zh ? "手机将与 \(known.displayName) 重新配对。" : "The phone pairs with \(known.displayName) again.")
        }
        return lines.joined(separator: "\n")
    }

    static var questionTitle: String {
        return AppLanguage.isChinese ? "连接到这台电脑？" : "Connect to this computer?"
    }
}
