import Foundation

/// A link of a reply that may name a file of the computer, as the web client
/// reads it (`apps/web/lib/files/prose-file-paths.ts`).
struct TelegramFileLink: Equatable {
    /// The path to ask the computer about.
    let path: String
    /// It can be nothing else. A bare `plan.md` or `v1.2/plan.md` is written
    /// like `example.com/plan`: it is a file once the computer says so.
    let isCertain: Bool

    init?(_ url: String) {
        let raw = url.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !raw.isEmpty, !raw.hasPrefix("#"), !raw.hasPrefix("//"), let decoded = raw.removingPercentEncoding else {
            return nil
        }
        var path = decoded
        if path.hasPrefix("file://") {
            path.removeFirst("file://".count)
        }
        if Self.has(path, #"^/[A-Za-z]:[\\/]"#) {
            path.removeFirst()
        }
        // The place in the file, as editors write it.
        path = path.replacingOccurrences(of: #":\d+(?::\d+)?$"#, with: "", options: .regularExpression)
            .replacingOccurrences(of: #"#L\d+(?:-L?\d+)?$"#, with: "", options: .regularExpression)
        guard Self.isPath(path) else {
            return nil
        }
        self.path = path
        // An address has a dot before its first slash.
        self.isCertain = Self.has(raw, #"^(?:file://|/|~/|\.\.?/|[A-Za-z]:(?:[\\/]|%5[Cc])|[^./]+/)"#)
    }

    /// A folder separator, or a name with an extension, and nothing a path does not have.
    private static func isPath(_ path: String) -> Bool {
        let hasDrive = self.has(path, #"^[A-Za-z]:[\\/]"#)
        guard path.count <= 1024, !self.has(path, #"[\x00-\x1f\x7f<>|"`*?$={};]"#),
              hasDrive || !self.has(path, #"^[A-Za-z][A-Za-z0-9+.-]*:"#), !path.hasSuffix("/"), !hasDrive || !path.hasSuffix("\\") else {
            return false
        }
        let parts = path.split(whereSeparator: { $0 == "/" || hasDrive && $0 == "\\" })
        guard let name = parts.last, name != ".", name != ".." else {
            return false
        }
        if path.contains("/") || hasDrive {
            return !self.has(path, #"\s{2,}|^\s|\s$"#)
        }
        return self.has(path, #"^\S.*\.[A-Za-z0-9]{1,8}$"#)
    }

    private static func has(_ text: String, _ pattern: String) -> Bool {
        return text.range(of: pattern, options: .regularExpression) != nil
    }

    var name: String {
        return self.path.split(whereSeparator: { $0 == "/" || $0 == "\\" }).last.map(String.init) ?? self.path
    }
}

extension TelegramWorld {
    enum LinkedFile {
        case file(name: String, data: Data)
        /// The computer does not know such a file, and the link can be an address.
        case notAFile
        case refused(String)
    }

    /// Gives the file a link in a chat names: the computer finds it from the
    /// chat's folder, and only among the files the chat can read.
    func file(_ link: TelegramFileLink, in chat: Chat, completion: @escaping (LinkedFile) -> Void) {
        let zh = AppLanguage.isChinese
        let session = chat.id
        guard self.connected else {
            completion(link.isCertain ? .refused(zh ? "\(self.computer.displayName) 没有连接，无法打开“\(link.name)”。" : "\(self.computer.displayName) is not connected, so “\(link.name)” cannot be opened.") : .notAFile)
            return
        }
        var question = URLComponents()
        question.queryItems = [URLQueryItem(name: "path", value: link.path), URLQueryItem(name: "session_id", value: session)]
        // A plus in a query is read as a space.
        let query = (question.percentEncodedQuery ?? "").replacingOccurrences(of: "+", with: "%2B")
        self.connection.http("/api/file-paths?" + query, timeout: link.isCertain ? 20 : 5) { [weak self] value in
            guard let self, let path = ((value as? [String: Any])?["files"] as? [String: Any])?[link.path] as? String else {
                completion(link.isCertain ? .refused(zh ? "电脑上找不到“\(link.name)”，或者这个对话无权读取它。" : "“\(link.name)” is not on the computer any more, or this chat may not read it.") : .notAFile)
                return
            }
            self.connection.bytes(of: path, session: session, offset: 0, limit: Self.linkedFileLimit) { found in
                guard let found else {
                    completion(.refused(zh ? "无法从电脑读取“\(link.name)”。" : "“\(link.name)” could not be read from the computer."))
                    return
                }
                guard Int64(found.data.count) == found.total else {
                    completion(.refused(zh ? "“\(link.name)”太大，无法在手机上打开。" : "“\(link.name)” is too large to open on the phone."))
                    return
                }
                completion(.file(name: link.name, data: found.data))
            }
        }
    }

    private static let linkedFileLimit = 64 << 20
}
