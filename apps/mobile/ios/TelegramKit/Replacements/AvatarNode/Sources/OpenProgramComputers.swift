import Foundation
import SwiftSignalKit
import TelegramCore

// OpenProgram's file, beside Telegram's (TelegramKit/Replacements/AvatarNode):
// this module is the one that the chat list, the topic strip, the chat and its
// input field all import.

/// Which computer a conversation is on, for Telegram's screens. They ask while
/// they lay out, on any thread, so the answers lie here ready; the app writes
/// them (`TelegramCatalogue`). Empty as long as one computer is paired.
public enum OpenProgramComputers {
    public struct Choice: Equatable {
        public let id: String
        public let name: String
        /// Under the name in the list of choices; empty for a connected computer.
        public let detail: String

        public init(id: String, name: String, detail: String) {
            self.id = id
            self.name = name
            self.detail = detail
        }
    }

    /// The panel above the input field: which computer runs a new conversation.
    public struct Line: Equatable {
        public let title: String
        public let text: String
        public let choices: [Choice]
        public let chosen: String?

        public init(title: String, text: String, choices: [Choice] = [], chosen: String? = nil) {
            self.title = title
            self.text = text
            self.choices = choices
            self.chosen = chosen
        }
    }

    /// A project, or an agent, whose conversations a list shows.
    public struct Peer: Equatable {
        /// All providers for VoiceOver, and the single provider of an unshared row.
        public var name: String?
        public var source: String?
        /// By topic: the name of the conversation's computer.
        public var names: [Int64: String]
        /// By topic: what stands under the title of the open conversation, as
        /// that its computer is not connected.
        public var subtitles: [Int64: String]
        /// The panel of a new conversation.
        public var newLine: Line?
        /// The computers' tabs, by the folder's number, that have an unread
        /// conversation of the peer.
        public var unread: Set<Int32>

        public init(name: String? = nil, source: String? = nil, names: [Int64: String] = [:], subtitles: [Int64: String] = [:], newLine: Line? = nil, unread: Set<Int32> = []) {
            self.name = name
            self.source = source
            self.names = names
            self.subtitles = subtitles
            self.newLine = newLine
            self.unread = unread
        }
    }

    /// The person chose the computer a new conversation of the peer runs on.
    public static var choose: ((EnginePeer.Id, String) -> Void)?
    /// A chat is on the screen (true) or has left it; its topic, if it has one.
    public static var shown: ((EnginePeer.Id, Int64?, Bool) -> Void)?
    /// A link was tapped in a chat, by its topic. True when it may name a file
    /// of the chat's computer, which is opened then; `done` says once that this
    /// is over, and whether the link is one for Telegram to open after all.
    public static var openFile: ((_ peer: EnginePeer.Id, _ topic: Int64?, _ url: String, _ done: @escaping (_ isAddress: Bool) -> Void) -> Bool)?

    private static let lock = NSLock()
    private static var peers: [EnginePeer.Id: Peer] = [:]
    private static var revision = 0
    private static let revisions = ValuePromise<Int>(0, ignoreRepeated: true)

    /// A new value each time an answer has changed.
    public static var changed: Signal<Int, NoError> {
        return self.revisions.get()
    }

    /// Topic ownership may arrive after Telegram has already delivered the list.
    public static func topicSources(_ id: EnginePeer.Id) -> Signal<[Int64: String], NoError> {
        return self.changed
        |> map { _ in self.peer(id)?.names ?? [:] }
        |> distinctUntilChanged
    }

    public static func update(_ peers: [EnginePeer.Id: Peer]) {
        self.lock.lock()
        let isNew = self.peers != peers
        self.peers = peers
        if isNew {
            self.revision += 1
        }
        let revision = self.revision
        self.lock.unlock()
        if isNew {
            self.revisions.set(revision)
        }
    }

    private static func peer(_ id: EnginePeer.Id) -> Peer? {
        self.lock.lock()
        defer { self.lock.unlock() }
        return self.peers[id]
    }

    /// The computer a conversation is on, and with no topic those a project
    /// is on; nil as long as one computer is paired.
    public static func name(_ id: EnginePeer.Id, topic: Int64?) -> String? {
        guard let topic else {
            return self.peer(id)?.name
        }
        return self.peer(id)?.names[topic]
    }

    /// Keep the message readable. Preserve the suffix that distinguishes same-name computers.
    public static func source(_ id: EnginePeer.Id, topic: Int64?, title: String?) -> String? {
        guard let peer = self.peer(id),
              let name = topic.map({ peer.names[$0] }) ?? peer.source,
              !name.isEmpty, title?.hasSuffix(" · " + name) != true else { return nil }
        return self.shortName(name)
    }

    public static func shortName(_ name: String) -> String {
        return name.count <= 16 ? name : String(name.prefix(9)) + "…" + name.suffix(6)
    }

    /// Expose the distinguishing part near the start of a narrow tab. Work on
    /// distinct computers only, once per set of identically titled topics.
    public static func topicNames(_ names: Set<String>) -> [String: String] {
        // Short names already fit on the two native lines, including numbers.
        func visible(_ name: String) -> Substring { name.prefix(name.count <= 8 ? 8 : 4) }
        var labels = Dictionary(uniqueKeysWithValues: names.map { ($0, shortName($0)) })
        let groups = Dictionary(grouping: names, by: visible)
        guard groups.count < names.count else { return labels }
        for group in groups.values where group.count > 1 {
            let common = group.dropFirst().reduce(group[0]) { $0.commonPrefix(with: $1) }
            let offset = common.count
            for name in group where name != common {
                let tail = name.dropFirst(offset).drop(while: { $0.isWhitespace })
                labels[name] = String(name.prefix(2)) + "…" + tail.prefix(13)
            }
        }
        // A chosen name can itself look numbered. If aliases still collide,
        // number the whole group in name order, regardless of topic order.
        if Set(labels.values.map { $0.prefix(4) }).count < names.count {
            for (index, name) in names.sorted().enumerated() {
                labels[name] = String(index + 1) + " · " + shortName(name)
            }
        }
        return labels
    }

    /// Move an existing source marker to the front instead of adding it twice.
    public static func topicTitle(_ title: String, computer: String, label: String) -> String {
        var text = title
        for marker in [computer, shortName(computer), label] {
            if text == marker { return label }
            if text.hasPrefix(marker + " · ") {
                text.removeFirst(marker.count + 3)
                break
            }
            if text.hasSuffix(" · " + marker) {
                text.removeLast(marker.count + 3)
                break
            }
        }
        return text.isEmpty ? label : label + " · " + text
    }

    public static func subtitle(_ id: EnginePeer.Id, topic: Int64?) -> String? {
        return topic.flatMap { self.peer(id)?.subtitles[$0] }
    }

    /// Whether an unread project counts in a computer's tab: one of its unread
    /// conversations is on that computer.
    public static func isUnread(_ id: EnginePeer.Id, in folder: Int32) -> Bool {
        return self.peer(id).map { $0.unread.contains(folder) } ?? true
    }

    /// The panel of a new conversation: with no topic, or the one that stands
    /// for a new one.
    public static func line(_ id: EnginePeer.Id, topic: Int64?) -> Line? {
        guard topic == nil || topic == EngineMessage.newTopicThreadId else {
            return nil
        }
        return self.peer(id)?.newLine
    }
}
