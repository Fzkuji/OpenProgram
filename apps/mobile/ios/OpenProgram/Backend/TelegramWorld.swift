import CryptoKit
import Foundation
import TelegramApi

/// What one paired computer holds, kept the way the server answers from it:
/// projects (Telegram's forums), their chats (topics), a chat's turns
/// (messages) and the agents (users). It begins with what the phone kept of
/// the computer (`TelegramKept`), reads the computer's lists when the
/// connection opens, a chat's turns when Telegram first asks for them, and
/// follows the frames the computer sends after.
///
/// `TelegramCatalogue` puts the computers together. Nothing here is another
/// computer's, so what a computer sends or fails to send changes only itself.
final class TelegramWorld {
    struct Project {
        let id: String
        var name: String
        var channel: Int64
        var isDefault: Bool
        var path = ""
        /// What it has in common with the same project of another computer:
        /// empty when nothing, nil for a Worker that does not say.
        var sameAs: String?
    }

    struct Agent {
        let id: String
        var name: String
        var about: String
        var user: Int64
        var alwaysOn: Bool = false
        var avatarKind: String?
        var avatarShape: String?
        var avatarColor: String?
        var avatarFile: String?

        /// The person gave it a picture: one they uploaded, or a character
        /// they chose. The computer keeps neither for an agent without.
        private var hasPicture: Bool {
            switch self.avatarKind {
            case "upload":
                return self.avatarFile?.isEmpty == false
            case "bot":
                return self.avatarShape?.isEmpty == false
            default:
                return false
            }
        }

        /// The colours of a character, as Telegram's peer colours.
        private static let characterColors: [String: Int32] = ["red": 0, "orange": 1, "yellow": 1, "violet": 2, "green": 3, "teal": 4, "blue": 5, "pink": 6]

        /// Its peer colour: of its name, and of what stands behind its
        /// letters or its character. The one Telegram gives a peer without a
        /// colour, unless the person chose the character's.
        var color: Int32 {
            return (self.avatarKind == "bot" && self.hasPicture ? self.avatarColor.flatMap { Self.characterColors[$0] } : nil) ?? Int32(self.user.magnitude % 7)
        }

        /// The number of its profile photo: another picture has another. Nil:
        /// it has none, and Telegram draws the letters of its name.
        var photo: Int64? {
            guard self.hasPicture else {
                return nil
            }
            var hash: UInt64 = 0xcbf2_9ce4_8422_2325
            for byte in ["2", String(self.user), self.avatarKind ?? "", self.avatarShape ?? "", self.avatarColor ?? "", self.avatarFile ?? ""].joined(separator: "\n").utf8 {
                hash = (hash ^ UInt64(byte)) &* 0x0000_0100_0000_01b3
            }
            return Int64(hash & UInt64(Int64.max)) | 1
        }
    }

    struct AudioAttachment: Equatable {
        let attachmentId: String
        let path: String
        let filename: String
        let kind: String
        let durationMs: Int?
        let status: String
        let text: String
        let language: String
        let engine: String
        let model: String
        let errorCode: String?
        let errorMessage: String?
        let service: String
        let updatedAt: Double

        init?(_ item: [String: Any]) {
            guard let id = item["attachmentId"] as? String, !id.isEmpty else {
                return nil
            }
            let tx = item["transcription"] as? [String: Any] ?? [:]
            self.attachmentId = id
            self.path = item["path"] as? String ?? ""
            self.filename = item["filename"] as? String ?? "audio"
            self.kind = item["kind"] as? String ?? "audio"
            self.durationMs = item["durationMs"] as? Int
            self.status = tx["status"] as? String ?? "pending"
            self.text = tx["text"] as? String ?? ""
            self.language = tx["language"] as? String ?? "auto"
            self.engine = tx["engine"] as? String ?? ""
            self.model = tx["model"] as? String ?? ""
            self.errorCode = tx["errorCode"] as? String
            self.errorMessage = tx["errorMessage"] as? String
            self.service = tx["service"] as? String ?? ""
            self.updatedAt = (tx["updatedAt"] as? Double) ?? 0
        }

        var isTerminal: Bool {
            return !["pending", "transcribing"].contains(self.status)
        }

        /// Deterministic positive Int64 identifier for Telegram transcription updates.
        var transcriptionId: Int64 {
            var hash: UInt64 = 0xcbf2_9ce4_8422_2325
            for byte in self.attachmentId.utf8 {
                hash = (hash ^ UInt64(byte)) &* 0x0000_0100_0000_01b3
            }
            return Int64(hash & UInt64(Int64.max)) | 1
        }

        /// Flags and text for `Api.Update.updateTranscribedAudio` / `Api.messages.TranscribedAudio`,
        /// or nil when transcription was intentionally skipped (e.g. `path_only`).
        var telegramDisplay: (flags: Int32, text: String)? {
            switch self.status {
            case "pending", "transcribing":
                return (bits(0), self.text)
            case "completed":
                return (0, self.text)
            case "silent":
                return (0, AppLanguage.isChinese ? "（未检测到语音）" : "(No speech detected)")
            case "blocked_by_privacy":
                let fallback = AppLanguage.isChinese
                    ? "云端转写已被隐私策略阻止，请在电脑端“设置 → 语音”授权或改用本机模型。"
                    : "Cloud transcription is blocked by privacy policy. Authorize in Settings → Voice or use the local model."
                return (0, self.errorMessage?.isEmpty == false ? self.errorMessage! : fallback)
            case "failed":
                let fallback = AppLanguage.isChinese ? "语音转写失败。" : "Audio transcription failed."
                return (0, self.errorMessage?.isEmpty == false ? self.errorMessage! : fallback)
            case "cancelled":
                return (0, AppLanguage.isChinese ? "语音转写已取消。" : "Audio transcription cancelled.")
            default:
                return nil
            }
        }
    }

    struct Row {
        var id: String
        var role: String
        var kind: String
        var content: String { didSet { self.made = Made() } }
        var date: Int32
        var blocks: [[String: Any]] { didSet { self.made = Made() } }
        var running: Bool { didSet { self.made = Made() } }
        /// The files it carries; `content` is its words without them.
        var files: [TelegramFile] = []
        /// The person wrote it to the turn while that ran.
        var isSteer = false
        /// Structured audio metadata and transcription state projected by the server.
        var audioAttachments: [AudioAttachment] = []
        /// What it was made of; nil for one that is not the computer's.
        var source: Source?
        private(set) var made = Made()

        /// The same turn's row, and shown in the same way, is the same row.
        struct Source: Equatable {
            let version: Int
            let isStale: Bool
            let isStopped: Bool
        }

        /// What Telegram is given for the row, made when it is first needed
        /// and kept as long as the row stays as it is.
        final class Made {
            /// By what the person chose to see of it, at its place in the chat.
            var context: TelegramRich.ThinkingContext?
            var mark: Mark?
            var formatted: TelegramRich.Formatted?
        }

        /// `steps` is nil for a row of words alone (`TelegramRich.steps`).
        struct Mark {
            let steps: Int?
            let whole: Int
        }
    }

    /// Why a reply failed: the computer's sentence, which ends the words of
    /// the reply, and the raw error, which only the reply's page shows, folded.
    struct ReplyFailure {
        let text: String
        let detail: String

        /// `said` is nil for an error that has only its raw text, and for every one of a computer up to 1.16.1.
        init(_ said: String?, detail: String) {
            self.text = "⚠️ " + (said ?? (AppLanguage.isChinese ? Wire.unsaidFailure.messageZh : Wire.unsaidFailure.message))
            self.detail = detail.trimmingCharacters(in: .whitespacesAndNewlines)
        }

        var block: [String: Any] {
            return ["type": "failure", "text": self.text, "detail": self.detail]
        }
    }

    final class Chat {
        /// The computer it is on.
        let world: TelegramWorld
        var id: String
        var machineID: String?
        /// Begun on the phone and not sent to yet: the computer does not have it.
        var local = false
        /// Telegram's number of the message a chat begun on the phone was
        /// begun by; 0 for one made by hand. Telegram sends the message again
        /// after the app was closed, and it belongs in the same chat.
        var begunBy: Int64 = 0
        /// Something was sent in it, or is to be.
        var written = false
        /// Its turns are from before this connection: the ones the phone
        /// kept, or those a lost connection left behind.
        var stale = false
        /// "… is typing" is shown in it.
        var typing = false
        /// Waiting for `set_session_project` + `projects_list` to confirm its project binding.
        var projectBindPending = false
        /// The computer took the chat and has not listed it yet; this is the
        /// request of the first list that has to have it, once there is one.
        var listing: String?
        var title: String
        /// What the person wrote last in it.
        var preview: String
        /// The list's words that were compared with the last message the phone kept.
        var compared: [Side: Last] = [:]
        /// What was said last in it, and whether the person said it; nil from
        /// a Worker that gives only what the person wrote.
        var last: Last?
        var updated: Int32
        var created: Int32
        var pinned: Bool
        var unread: Bool {
            didSet {
                self.isRecounted = self.isRecounted || self.unread != oldValue
            }
        }
        /// The unread chats of the rows it is in are others than Telegram was told.
        var isRecounted = false
        /// The computer's own time of what is unread; nil from a Worker that gives none.
        var unreadAt: Double?
        var agent: String
        var project: String
        var channel: Int64 = 0 {
            didSet {
                if self.channel != oldValue {
                    self.world.catalogue.chatsChanged()
                }
            }
        }
        var topic: Int32 = 0
        /// Its topic in the chat with its agent; 0 when it has none.
        var direct: Int32 = 0
        /// Where Telegram has something unread of it.
        var news: Set<Side> = []
        /// The computer says it is read with nothing running in it, and
        /// Telegram is not told of that yet.
        var readThere = false
        /// Where the person last read it or wrote in it. A chat is shown in
        /// its project and with its agent, and a message new in it is told
        /// of once: here.
        var facing: Side = .forum
        /// Where Telegram has asked for its turns: elsewhere it is still the
        /// one line of a chat not read yet.
        var shown: Set<Side> = []
        /// Up to where Telegram was told that what the person wrote is read.
        var taken: [Side: Int32] = [:]
        /// The messages Telegram holds from an earlier run of the app and was
        /// told anew: this app may write them otherwise than that one did.
        var renewed: [Side: Set<Int32>] = [:]
        /// The title is the first words of its first message, until the computer names it.
        var untitled = false
        /// Its turns as the computer has them.
        let transcript = TelegramTranscript()
        /// What is shown of them, by their place in the chat, and behind them
        /// the turn a message begins that the computer does not have yet.
        var turns: [Int: [Row]] = [:]
        /// The places of turns that changed and are not shown so yet.
        var changed: Set<Int> = []
        var changedPending = false
        /// Telegram asked for its turns, or it is on the screen: the computer
        /// sends what changes in it, until it is left.
        var opened = false
        var onScreen = false
        /// What was asked for of tool results, by `TelegramToolResult.key`:
        /// the turns read again keep it.
        var results: [String: TelegramToolResult] = [:]
        /// The sub-agents whose conversation is opened, by `TelegramSubAgent.key`.
        var agents: [String: TelegramSubAgent] = [:]
        var agentsPending = false
        /// How many turns the chat has; nil until its newest turns are read.
        var total: Int?
        var reading: [(Bool) -> Void] = []
        /// Which wait for a connection its reading is in (`waitForConnection`).
        var wait = 0
        /// Why its turns could not be read; shown until they are.
        var failure: TelegramLoadFailure?
        /// Telegram was answered with a failure in place of the turns, and
        /// asks for them no more: it is told each of them (`readAgain`).
        var isOwed = false
        /// Its turns were let go, and Telegram still has their messages.
        var released: Released?
        /// Messages of turns before the first one held are Telegram's from
        /// before the turns were let go, or before a read gave only later ones.
        /// Telegram does not ask for what lies between: it is told (`readBack`).
        var isCut = false
        /// What Telegram holds of this chat: each message's mark by its id.
        var told: [Int32: Int] = [:]
        /// The same of the chat with its agent, and the agent it is.
        var toldDirect: [Int32: Int] = [:]
        var toldAgent: Int64 = 0
        /// The turn a message of this phone's began, until the computer has it.
        var live: Int?
        /// Live transcription updates received via WebSocket, keyed by `attachmentId`.
        var liveAudioAttachments: [String: AudioAttachment] = [:]
        /// Attachment IDs with an active on-demand `POST .../transcribe` request in flight.
        var transcribingAttachments: Set<String> = []
        /// Last pushed `updateTranscribedAudio` payload per `"\(side):\(peer):\(telegramMsgId)"`.
        var pushedTranscriptions: [String: (flags: Int32, text: String)] = [:]

        func clearPushedTranscriptions(for side: Side, ids: [Int32]? = nil) {
            let prefix = "\(side):"
            guard let ids else {
                self.pushedTranscriptions = self.pushedTranscriptions.filter { !$0.key.hasPrefix(prefix) }
                return
            }
            let suffixes = Set(ids.map { ":\($0)" })
            self.pushedTranscriptions = self.pushedTranscriptions.filter { key, _ in
                guard key.hasPrefix(prefix) else {
                    return true
                }
                return !suffixes.contains(where: { key.hasSuffix($0) })
            }
        }
        /// That message, as the computer names it in the turn.
        var liveRequest: String?
        /// Messages with files whose place at the computer is being read:
        /// Telegram gets the chat's changes after them.
        var filing = 0
        /// Whether the computer currently holds an active run slot for this chat.
        var runActive = false
        /// The number of the last thing the computer said of its runs.
        var runSeq = 0
        /// Messages the computer does not have yet: it is not connected, or
        /// one before them has no answer. A Worker that keeps no waiting
        /// messages is sent them once the chat's turn is over.
        var queuedSends: [QueuedSend] = []
        /// The messages that wait at the computer, whoever sent them, in their
        /// order there, and the number of that list.
        var waiting: [Wire.WaitingMessage] = []
        var waitingRevision = 0
        /// What Telegram holds of them on each side, by their marks (`TelegramWaiting.swift`).
        var toldWaiting: [Side: [Int32: Int]] = [:]
        /// The branch of the chat its turns were read on: a message is sent
        /// to that one, and the computer refuses it if another is selected.
        var branch: String? {
            didSet {
                if oldValue != self.branch {
                    self.world.endPermissionChoice(in: self, switched: true)
                }
            }
        }
        var permissionRequest: String?
        var permissionIdentified = false
        var permissionGeneration = 0
        var refreshing = false
        var refreshAgain = false
        /// The passage being written: Telegram's id for its draft, and its text so far.
        var draft: Int64?
        var draftText = ""
        let drafted = TelegramRich.Draft()
        var draftPending = false
        /// Which passage of which reply the draft is.
        var passage: String?
        /// How often the draft was given to Telegram.
        var draftSaid = 0
        /// The run answering in this chat, as the computer names it.
        var execution: (id: String, version: Int)?
        /// Stop was pressed before the computer had said which run it is.
        var stopWanted = false
        /// The reply the person stopped: all of it is in its message.
        var stopped: String?
        /// Open or recently resolved approvals and questions.
        var waits: [TelegramWaitItem] = []
        /// Turn settings for this chat (`session_loaded` + live updates).
        var settings = ChatSettings() {
            didSet {
                if self.topic != 0, TelegramGlance.Settings(self.settings) != TelegramGlance.Settings(oldValue) {
                    TelegramGlance.say(self)
                }
            }
        }
        /// What the computer said of its worktrees, those of all branches.
        var worktrees: [String: Any] = [:]
        struct Last: Equatable {
            let text: String
            let isOut: Bool

            init?(_ item: [String: Any]?) {
                guard let item, let text = AppLanguage.read(item, "text") else {
                    return nil
                }
                self.text = text
                self.isOut = item["role"] as? String == "user"
            }
        }

        /// Why a turn failed, shown while the computer has no reply for it.
        var lastError: (turn: Int, failure: ReplyFailure, date: Int32)?
        /// What the last read gave beside the turns, for the page kept.
        var head: [String: Any] = [:]

        /// What the person chose of a chat the computer does not have yet.
        var choices: [TelegramChoice] = []
        /// What was chosen and the computer has not answered.
        var choosing: [TelegramChoice.Kind: TelegramChoice.Pending] = [:]

        /// What stands for the turns that were let go.
        struct Released {
            /// The last message the person wrote and the last of all, by where they are shown.
            let last: [Side: [Entry]]
            /// When it was written in since, by the computer's list.
            var later: Int32?
        }

        /// Whether its turns are here, for Telegram on that side.
        func isRead(_ side: Side) -> Bool {
            return self.total != nil && self.released == nil && self.shown.contains(side)
        }

        struct ChatSettings: Equatable {
            var provider: String = ""
            var model: String = ""
            var harness: String = ""
            var thinkingEffort: String = "default"
            /// "" until the computer says it.
            var permissionMode: String = ""
            var permissionVersion: Int = 0
            var webSearch: Bool = false
            var fastMode: Bool = false
            var sandboxEnabled: Bool = false
            var sandboxAvailable: Bool = true
            var unattended: Bool = false
            /// Nil while it is not read, and for a folder in no git repository.
            var worktree: TelegramWorktree?
        }

        init(world: TelegramWorld, id: String, title: String, preview: String, updated: Int32, created: Int32, pinned: Bool, unread: Bool, agent: String, project: String) {
            self.world = world
            self.id = id
            self.title = title
            self.preview = preview
            self.updated = updated
            self.created = created
            self.pinned = pinned
            self.unread = unread
            self.agent = agent
            self.project = project
        }
    }

    /// Its name and addresses may change, not which one it is.
    var computer: Computer
    unowned let catalogue: TelegramCatalogue
    let queue: DispatchQueue
    let connection: ComputerConnection
    let files: TelegramFiles
    let thinkingTranslations = TelegramThinkingTranslationStore()
    private let kept: TelegramKept
    private var identity: TelegramIdentity { return self.catalogue.identity }

    private(set) var projects: [Project] = []
    var chats: [String: Chat] = [:] { didSet { self.catalogue.chatsChanged() } }
    private(set) var agents: [Agent] = []
    private var rawProjects: [[String: Any]]?
    /// What the projects held are known by, and up to where the list of chats
    /// is the computer's: it answers with what changed after that.
    private var projectsDigest: String?
    private var listStamp: String?
    /// The computer's rows of its chats, by id, with the fields of `rowFields`.
    private var rawSessions: [String: [String: Any]]?
    private var rawAgents: [[String: Any]] = []
    /// The list of chats that is asked for, and whether it is needed again.
    private var listRequest: String?
    private var listsAgain = false
    /// Whether the computer has said on this connection which chats run.
    private var runsRead = false
    /// The conversations the computer was last told it is to send the text of.
    private var toldShown: Set<String>?
    /// Whether the computer's agents are read: they author the messages and
    /// are the contacts, so nothing is answered before them.
    private var agentsRead = false
    /// Whether the lists held are the computer's own, on this connection.
    private var projectsRead = false
    private var sessionsRead = false
    /// The list of chats is this connection's, not the one kept.
    var isListed: Bool { return self.connected && self.sessionsRead }
    /// The chats the computer was told are read, and has not listed since.
    private var toldRead = Set<String>()
    /// The changes of chats that were sent on this connection.
    private var sentChanges = Set<String>()
    private var pendingLoads: [String: String] = [:]
    private var pendingRequests: [String: (String, Any) -> Void] = [:]
    /// What waits for the next frame of a type (`requestByType`).
    private struct Awaited {
        let id: UUID
        let isAnswer: (Any) -> Bool
        let completion: (Any?) -> Void
    }
    private var awaited: [String: [Awaited]] = [:]
    /// When each read was asked for, for the server's log.
    private var asked: [String: Date] = [:]
    private var pages: [String: (Bool) -> Void] = [:]
    private var refreshes = Set<String>()
    private var waits = 0
    /// Counts the connections, to tell what belongs to an earlier one.
    var connections = 0
    struct QueuedSend {
        let side: Side
        let text: String
        let files: [TelegramUpload]
        let random: Int64
        var target: TelegramKept.SendTarget
        /// When it began to wait; 0 for one that had been on its way.
        var since: Int32 = 0
        let completion: ((ids: [Int32], date: Int32)?) -> Void
    }

    /// How long a message waits for a computer that is not connected. An old
    /// instruction is not carried out days later.
    static var waitLimit: TimeInterval = 24 * 3600

    /// A message on its way to the computer, and what its sender is told: the
    /// ids of its messages once it is in the chat, none when it was withdrawn,
    /// nil when it is not sent.
    private struct Send {
        let chat: Chat
        let side: Side
        let text: String
        let files: [TelegramUpload]
        let random: Int64
        /// The chat frame, without the files' bytes: `transmit` adds them.
        let frame: Wire.ChatCommand
        let target: TelegramKept.SendTarget
        let completion: ((ids: [Int32], date: Int32)?) -> Void
        /// It was marked as not sent, and the person sends it again: what the
        /// computer holds of it is started.
        var isAgain = false
        /// An earlier time it went out may have been taken: refusing this one
        /// does not say that nothing runs.
        var repeated: Bool
        /// The computer has it on its list of waiting messages, or had.
        var isKept = false
        /// The computer was told to start it, and has not answered.
        var isStarting = false
        /// How often it went out without an answer that tells what became of it.
        var attempts = 0
        /// The `request_id` it went out with last, on this connection. Each time
        /// has one of its own, so an error of an earlier one is not taken for it.
        var transmission: String?
        /// A connection ended before the computer answered it.
        var interrupted = false
        /// What a command the computer carried out itself answered.
        var commandAnswer: String?
    }

    /// Which message an answer is about: the chat it went to and the
    /// `client_request_id` it keeps when it is sent again. Telegram numbers
    /// messages within a chat, so two chats may have the same.
    private struct SendID: Hashable {
        let chat: String
        let request: String
    }

    /// Until the message is in the chat, or is not sent.
    private var sends: [SendID: Send] = [:]
    /// How often one message goes out before it is marked as not sent. A file
    /// the connection never lasts for would otherwise be sent without end.
    private static let attemptLimit = 3
    /// How long a message that left the list of waiting messages may take to
    /// become a row of the chat before the computer is asked about it.
    static var startTime: TimeInterval = 2

    /// What a message says, to know it when it is sent again.
    private struct SentContent: Hashable {
        let chat: String
        let text: String
        let files: [Data]
    }

    /// Request ids of the messages marked as not sent. The computer may have
    /// taken one all the same: under its id it does not run twice. On another
    /// branch the same words are another message.
    private var failedRequests: [SentContent: (target: TelegramKept.SendTarget, mayRun: Bool)] = [:]
    /// The reasons that leave open whether the computer has the message.
    private static let openEnds: Set<String> = ["unconfirmed", "connection_lost", "computer_changed"]
    /// Those the computer has ended: a message sent again needs another.
    private var spentRequests = Set<SendID>()
    /// What the connected Worker can do; nil until it has said so. A message
    /// waits for it, because it decides which request id the message gets.
    private var capabilities: Set<String>?

    /// An answer or decline the computer has not reported a result for.
    private struct WaitCommand {
        let wait: TelegramWaitItem
        let chat: Chat
        let summary: String
        /// As sent: repeated after a reconnect.
        let frame: [String: Any]
    }

    /// When the computer was connected last, in this run or an earlier one.
    private(set) var lastSeen: Int32?
    /// What the Worker says it can do, on this connection or the last one.
    private(set) var abilities: Set<String>?
    /// Computers are linked to this one, and its Worker cannot lead to them yet.
    private(set) var hidesLinked = false
    /// Computers it knows without being linked to them: no way leads there.
    private(set) var found: [(name: String, host: String?)] = []
    /// A chat of this computer is open on the phone, as the computer knows it.
    private var onScreen = false

    /// The search each part of Telegram's screens waits for (`search`).
    var searches: [String: Search] = [:]

    /// By command id.
    private var waitCommands: [String: WaitCommand] = [:]
    /// The files of each folder the person was shown, with their texts: asked about once while the app runs.
    private var reviewedFolders: [String: String] = [:]
    /// Cached computer defaults for new-chat composer controls (`/api/agent_settings`).
    var defaultSettings = Chat.ChatSettings()
    var defaultSettingsLoaded = false
    var defaultSettingsReading = false
    var defaultSettingsReloadPending = false
    var defaultSettingsWaiters: [() -> Void] = []
    private(set) var connected = false
    /// A chat without a name and without a word in it.
    static var unnamed: String {
        return AppLanguage.isChinese ? "新对话" : "New chat"
    }

    /// Its lists are put together: those kept, or the computer's own.
    private(set) var built = false
    private var ended = false
    static let localOnlyDictationKey = "openprogram.voice.localOnly"
    static let localOnlyByComputerKey = "openprogram.voice.localOnlyByComputer"
    private(set) var voiceLocalOnly = false

    private static func persistedLocalOnlyMap() -> [String: Bool] {
        return UserDefaults.standard.dictionary(forKey: Self.localOnlyByComputerKey) as? [String: Bool] ?? [:]
    }

    private static func writeLocalOnlyMap(_ map: [String: Bool]) {
        UserDefaults.standard.set(map, forKey: Self.localOnlyByComputerKey)
        UserDefaults.standard.set(map.values.contains(true), forKey: Self.localOnlyDictationKey)
    }

    func noteVoiceCloudPolicy(_ policy: String?) {
        guard let policy, !policy.isEmpty else {
            return
        }
        self.voiceLocalOnly = (policy == "local_only")
        var map = Self.persistedLocalOnlyMap()
        map[self.computer.id] = self.voiceLocalOnly
        for world in self.catalogue.worlds where world.voiceLocalOnly {
            map[world.computer.id] = true
        }
        Self.writeLocalOnlyMap(map)
    }

    init(computer: Computer, catalogue: TelegramCatalogue) {
        self.computer = computer
        self.catalogue = catalogue
        self.queue = catalogue.queue
        self.connection = ComputerConnection(queue: catalogue.queue)
        self.files = TelegramFiles(computer: computer.id)
        self.kept = TelegramKept(computer: computer.isDemo ? nil : computer.id)
        self.lastSeen = self.kept.connected
        self.voiceLocalOnly = Self.persistedLocalOnlyMap()[computer.id] ?? false
    }

    /// Takes what the phone kept of the computer. It is reached when
    /// `connection` is told where.
    func start() {
        self.connection.frames = Self.frames
        self.connection.connected = { [weak self] open in
            self?.connectionChanged(open)
            if let self, !open {
                self.catalogue.devices.left(self.computer.id)
            }
        }
        self.connection.bound = { [weak self] key in
            if let self {
                self.catalogue.devices.bound(self, key: key)
            }
        }
        self.connection.devices = { [weak self] type, data in
            if let self {
                self.catalogue.devices.heard(self, type, data)
            }
        }
        self.connection.announced = { [weak self] capabilities in
            self?.capabilitiesRead(capabilities)
        }
        self.connection.introduced = { [weak self] server in
            guard let self else {
                return
            }
            self.catalogue.introduced?(self, server)
            // Also of a Worker that cannot lead to them, to say so.
            if self.connection.target?.through == nil {
                self.connection.send(["action": "list_machines", "fields": ["items"]])
            }
        }
        self.connection.refused = { [weak self] token in
            guard let self else {
                return
            }
            self.catalogue.refused?(self, token)
        }
        self.connection.proved = { [weak self] route in
            guard let self else {
                return
            }
            self.catalogue.proved?(route.through ?? self.computer.id)
        }
        self.connection.absent = { [weak self] in
            guard let self, !self.connected else {
                return
            }
            for chat in self.chats.values where !chat.reading.isEmpty {
                self.finishReading(chat, self.failure(nil))
            }
            // Telegram is answered with what there is.
            self.catalogue.becomeReady()
        }
        self.connection.doubted = { [weak self] in
            self?.catalogue.connectionChanged()
        }
        self.connection.received = { [weak self] type, data, envelope in
            self?.received(type, data, envelope: envelope)
        }
        if self.isDemo {
            self.loadDemoData()
        } else if let lists = self.kept.lists() {
            self.rawProjects = lists.projects
            self.rawSessions = Self.byId(lists.sessions)
            self.projectsDigest = lists.digest
            self.listStamp = lists.stamp
            self.take(agents: lists.agents)
            self.rebuild()
        }
    }

    /// The phone does not have this computer any more. What it was asked and
    /// did not answer ends here.
    func end() {
        self.connected = false
        self.capabilities = nil
        self.resetDefaultSettingsRead()
        for request in Array(self.sends.keys) {
            if self.sends[request]?.commandAnswer != nil {
                self.ranCommand(request)
            } else if self.sends[request]?.isKept == true {
                // The computer starts it all the same.
                self.discard(request)
            } else {
                self.refuse(request, code: "computer_changed")
            }
        }
        self.failAllLoads()
        self.endAwaited()
        for chat in self.chats.values {
            self.endPermissionChoice(in: chat, switched: false)
            self.failQueuedSends(for: chat, code: "computer_changed")
            self.catalogue.gone?(chat)
        }
        self.ended = true
        self.voiceLocalOnly = false
        var map = Self.persistedLocalOnlyMap()
        map.removeValue(forKey: self.computer.id)
        for world in self.catalogue.worlds where world !== self && world.voiceLocalOnly {
            map[world.computer.id] = true
        }
        Self.writeLocalOnlyMap(map)
        self.catalogue.devices.left(self.computer.id)
        self.projects = []
        self.catalogue.projectsChanged()
        self.catalogue.ended(self)
        self.chats = [:]
        self.agents = []
        self.connection.end()
        self.catalogue.forgotten?(self.catalogue.worlds.filter { $0 !== self }.reduce(self.files.resources) { $0.subtracting($1.files.resources) })
        self.files.close()
        self.kept.finish()
    }

    /// What the demo shows, in place of a computer's lists. `asleep` since
    /// then; nil for a connected computer.
    func fill(asleep: Int32? = nil, projects: [Project], chats: [Chat], agents: [Agent]) {
        self.isAsleep = asleep != nil
        self.lastSeen = asleep
        self.agents = agents
        self.catalogue.agentsChanged()
        self.projects = projects
        for chat in chats {
            chat.last = Chat.Last(["text": chat.preview, "role": "assistant"])
        }
        self.chats = Dictionary(uniqueKeysWithValues: chats.map { ($0.id, $0) })
        self.catalogue.projectsChanged()
        self.opened()
        self.catalogue.connectionChanged()
        self.catalogue.becomeReady()
    }

    /// What the lists say first is what Telegram is given when it asks: none
    /// of it is news.
    private func opened() {
        self.built = true
        for chat in self.chats.values {
            for side in [Side.forum, .agent] where self.place(chat, side) != nil {
                _ = self.last(of: chat, side)
            }
        }
        self.catalogue.agentsJoined(self)
    }

    var isDemo: Bool {
        return self.computer.isDemo
    }

    func project(channel: Int64) -> Project? {
        return self.projects.first(where: { $0.channel == channel })
    }

    /// The demo shows a computer that is not connected.
    private var isAsleep = false
    /// The demo was opened in an earlier run of the app, and Telegram holds its messages.
    var isDemoAgain = false

    var isHere: Bool {
        return self.connected || (self.isDemo && !self.isAsleep)
    }

    private var goneTaken = false

    /// The numbers of the chats that went while the app was closed, by where
    /// they are counted; given once, when the computer's own lists are read:
    /// the lists the phone kept say nothing about that.
    func takeGone() -> [(space: Int64, ids: [Int32])] {
        guard self.built, self.projectsRead, self.sessionsRead, !self.goneTaken else {
            return []
        }
        self.goneTaken = true
        var result: [(space: Int64, ids: [Int32])] = []
        let prefix = TelegramIdentity.name(self.computer.id, "")
        for space in Set(self.projects.map(\.channel)).union([TelegramIdentity.account]) {
            for (name, ids) in self.identity.held(in: space) where name.hasPrefix(prefix) {
                let chat = self.chats[String(name.dropFirst(prefix.count))]
                if chat == nil || (space != TelegramIdentity.account && chat?.channel != space) {
                    result.append((space, ids.sorted()))
                    self.identity.release(in: space, chat: name)
                }
            }
        }
        return result
    }

    func agent(_ id: String) -> Agent? {
        return self.agents.first(where: { $0.id == id }) ?? self.agents.first
    }

    func agent(user: Int64) -> Agent? {
        return self.agents.first(where: { $0.user == user })
    }

    /// The project a chat begun with an agent alone is in.
    var defaultProject: Project? {
        return self.projects.first(where: \.isDefault) ?? self.projects.first
    }

    // MARK: The computer's frames

    /// The app may be ended while it is away: what is kept says when the
    /// computer was here last.
    func rest() {
        if self.connected {
            self.noteConnected()
        }
        self.leftChat()
        self.files.finish()
        self.kept.finish()
    }

    private func noteConnected() {
        self.lastSeen = TelegramWorld.now
        self.kept.connected(at: TelegramWorld.now)
    }

    private func connectionChanged(_ open: Bool) {
        if open || self.connected {
            self.noteConnected()
        }
        self.connected = open
        self.onScreen = false
        self.capabilities = nil
        self.resetDefaultSettingsRead()
        self.projectsRead = false
        self.sessionsRead = false
        self.toldRead = []
        self.sentChanges = []
        self.listRequest = nil
        self.listsAgain = false
        self.runsRead = false
        self.toldShown = nil
        self.chats.values.forEach { $0.projectBindPending = false }
        self.catalogue.connectionChanged()
        if !open {
            self.endAwaited()
            // The computer may have taken what was on its way: it stays so
            // until the next connection (`capabilitiesRead`).
            for request in Array(self.sends.keys) {
                self.sends[request]?.interrupted = true
                self.sends[request]?.transmission = nil
                if self.sends[request]?.commandAnswer != nil {
                    self.ranCommand(request)
                } else if let send = self.sends[request], send.attempts >= Self.attemptLimit {
                    self.refuse(request, code: "connection_lost")
                }
            }
            self.failAllLoads()
            for chat in self.chats.values {
                self.endPermissionChoice(in: chat, switched: false)
                // What came meanwhile is read on the next connection.
                chat.stale = chat.stale || chat.transcript.revision != nil || chat.runActive || chat.live != nil || !chat.waiting.isEmpty || self.hasSend(in: chat)
                chat.transcript.leave()
                self.leaveAgents(of: chat, closes: false)
                chat.runSeq = 0
                chat.execution = nil
                self.catalogue.working?(chat, false)
                chat.runActive = false
            }
        }
        guard open else {
            return
        }
        if let address = self.connection.target?.base {
            self.catalogue.reached?(self, address)
        }
        self.files.askAgain()
        self.resendWaitCommands()
        self.chats.values.forEach { self.readWaits(of: $0) }
        self.listProjects()
        self.listSessions()
        self.send(["action": "get_running_sessions"])
        for chat in self.chats.values {
            if !chat.reading.isEmpty {
                self.ask(chat)
            } else if chat.failure != nil || chat.isOwed {
                self.readAgain(chat)
            } else if chat.stale {
                self.refresh(chat)
            } else if chat.opened {
                self.follow(chat)
            }
        }
        self.connections += 1
        self.readAgents()
        if self.catalogue.hasOpenDraft(for: self) {
            self.readDefaultSettings(force: true) { [weak self] in
                if let self {
                    self.catalogue.refreshDraftGlances(for: self)
                }
            }
        }
    }

    private func resetDefaultSettingsRead() {
        self.defaultSettingsLoaded = false
        self.defaultSettingsReading = false
        self.defaultSettingsReloadPending = false
        let waiters = self.defaultSettingsWaiters
        self.defaultSettingsWaiters = []
        waiters.forEach { $0() }
    }

    /// Asks again while this connection lasts, at the pauses of a connection
    /// that fails: the lists stand meanwhile, with the agents there were.
    private func readAgents(attempt: Int = 0) {
        let connection = self.connections
        self.connection.http("/api/agents") { [weak self] value in
            guard let self, !self.ended, connection == self.connections else {
                return
            }
            if let list = (value as? [String: Any])?["agents"] as? [[String: Any]] {
                self.take(agents: list)
            } else {
                let pauses = ComputerConnection.retry.pauses
                self.queue.asyncAfter(deadline: .now() + pauses[min(attempt, pauses.count - 1)]) { [weak self] in
                    if let self, self.connected, connection == self.connections {
                        self.readAgents(attempt: attempt + 1)
                    }
                }
            }
            self.agentsRead = true
            self.keepLists()
            self.rebuild()
            if !self.agents.isEmpty {
                let nowSec = Int32(Date().timeIntervalSince1970)
                let statusUpdates: [Api.Update] = self.agents.map { agent in
                    return .updateUserStatus(.init(userId: agent.user, status: .userStatusEmpty))
                }
                self.catalogue.changed?(.updates(.init(updates: statusUpdates, users: self.catalogue.users, chats: [], date: nowSec, seq: 0)))
            }
        }
    }

    private func take(agents list: [[String: Any]]) {
        self.rawAgents = list
        self.agentsRead = true
        self.agents = list.compactMap { item in
            guard let id = item["id"] as? String else {
                return nil
            }
            let alwaysOn = ((item["always_on"] as? [String: Any])?["enabled"] as? Bool)
                ?? (item["always_on"] as? Bool)
                ?? false
            let avatar = item["avatar"] as? [String: Any]
            return Agent(
                id: id,
                name: (item["name"] as? String) ?? id,
                about: (item["description"] as? String) ?? "",
                user: self.identity.user(computer: self.computer.id, agent: id, isBuiltIn: item["builtin"] as? Bool == true),
                alwaysOn: alwaysOn,
                avatarKind: avatar?["kind"] as? String,
                avatarShape: avatar?["shape"] as? String,
                avatarColor: avatar?["color"] as? String,
                avatarFile: avatar?["file"] as? String
            )
        }
        self.catalogue.agentsChanged()
    }

    /// For the next run of the app.
    private func keepLists() {
        guard self.agentsRead, let projects = self.rawProjects, let sessions = self.rawSessions else {
            return
        }
        self.kept.keep(TelegramKept.Lists(projects: projects, sessions: Array(sessions.values), agents: self.rawAgents, digest: self.projectsDigest, stamp: self.listStamp))
    }

    /// The Worker of this connection has said what it can do. A message the
    /// last connection left unanswered is sent again under its id where that
    /// starts nothing twice; elsewhere it is not sent, for the person to decide.
    /// Of one the computer keeps, the list tells, which is read with the chat.
    private func capabilitiesRead(_ capabilities: Set<String>) {
        self.capabilities = capabilities
        self.abilities = capabilities
        for (request, send) in self.sends where !(send.isKept && self.keepsMessages(in: send.chat)) {
            self.sends[request]?.isKept = false
            if self.repeatsSends(send.chat) {
                TelegramServerLog.write("send again \(send.chat.id) req \(request.request.prefix(8))")
                self.transmit(request)
            } else {
                self.refuse(request, code: "connection_lost")
            }
        }
        self.drainAllQueuedSends()
        self.sendChanges()
    }

    private func askRunState(_ chat: Chat) {
        self.send(["action": "get_run_state", "session_id": chat.id])
    }

    private func runState(_ data: [String: Any]) {
        guard let session = data["session_id"] as? String, let chat = self.chats[session], self.isNews(data, of: chat) else {
            return
        }
        if data["run_active"] as? Bool == true {
            self.runs(chat, data["run_task"] as? [String: Any])
        } else if data["restart_undecided"] as? Bool == true {
            // The turn may go on: the Worker says so once it has decided.
            chat.runActive = true
        } else {
            // Its end was missed, or a load named a turn the restart had ended.
            self.runEnded(chat)
        }
    }

    /// Whether the computer said this of a chat's runs after what is known of them.
    private func isNews(_ data: [String: Any], of chat: Chat) -> Bool {
        guard let number = data["run_seq"] as? Int else {
            return true
        }
        guard number >= chat.runSeq else {
            return false
        }
        chat.runSeq = number
        return true
    }

    private func runs(_ chat: Chat, _ task: [String: Any]?) {
        chat.runActive = true
        if let id = task?["execution_id"] as? String, let version = task?["status_version"] as? Int {
            chat.execution = (id, version)
            if chat.stopWanted {
                self.stop(chat)
            }
        }
        self.catalogue.working?(chat, true)
    }

    /// Every chat that runs, as the computer says once per connection.
    private func running(_ sessions: [[String: Any]]) {
        self.runsRead = true
        let states = Dictionary(sessions.compactMap { state in (state["session_id"] as? String).map { ($0, state) } }, uniquingKeysWith: { $1 })
        for chat in Array(self.chats.values) {
            if let state = states[chat.id] {
                self.runState(state)
            } else if chat.runActive || chat.stopWanted {
                self.runEnded(chat)
            }
        }
    }

    /// No run is going in the chat, whether or not one was known.
    private func runEnded(_ chat: Chat) {
        let wasBusy = chat.runActive || chat.live != nil
        chat.runActive = false
        chat.execution = nil
        if !self.hasUnansweredSend(in: chat) {
            chat.stopWanted = false
        }
        self.catalogue.working?(chat, false)
        if wasBusy, chat.total != nil, chat.released == nil || chat.opened, chat.transcript.revision == nil || chat.live != nil {
            // The computer does not send what changes in it, or not all of it came.
            self.refresh(chat)
        }
        self.drainQueuedSend(for: chat)
    }

    /// Whether a send repeated with its id is known not to start a second
    /// turn. The Worker speaks for its own chats, not for those it passes on
    /// to another machine, whose projects are named `@<machine>/<id>`.
    private func repeatsSends(_ chat: Chat) -> Bool {
        return self.capabilities?.contains("repeat_send") == true && chat.machineID == nil && !chat.project.hasPrefix("@")
    }

    /// Whether the computer keeps a message that has to wait. Every message is
    /// then sent as it is written.
    func keepsMessages(in chat: Chat) -> Bool {
        return self.repeatsSends(chat) && self.capabilities?.contains("waiting_messages") == true
    }

    /// The frames read below and by the screens that ask by type
    /// (`requestByType`). A turn's own events are not among them: what it does
    /// comes as `transcript_update`, and its text as it is written.
    private static let frames = [
        "projects_list", "projects_changed", "sessions_list", "session_updated", "session_deleted", "sessions_batch_updated", "sessions_batch_deleted",
        "session_rename_result", "session_flags_result", "session_delete_result", "external_transcript_changed", "machines", "running_sessions", "run_state", "running_task", "running_task_clear",
        "chat_ack", "chat_waiting", "waiting_messages", "chat_response:error", "chat_response:local_command", "chat_response:stream_event:text", "chat_response:stream_event:thinking", "chat_response:audio_transcription_updated",
        "transcript_update", "transcript_gap", "view_closed", "session_loaded", "session_history_page", "error", "action_error", "operation_error",
        "question.asked", "question.replied", "question.rejected", "execution.command.updated", "execution.updated",
        "permission_changed", "sandbox_changed", "attended_changed", "provider_changed", "model_switched", "agent_settings_changed", "voice_policy_changed",
        "project_updated", "settings", "setting_result", "search_results",
        "session_worktrees", "worktree_status", "sub_agent_transcript",
        "my_devices", "my_devices_view", "machine_folder", "project_created",
    ]

    private func received(_ type: String, _ data: Any, envelope: [String: Any]) {
        if let data = data as? [String: Any], type != "chat_response" || (data["type"] as? String) != "stream_event" {
            TelegramServerLog.write("got \(type) \((data["type"] as? String) ?? "") \((data["session_id"] as? String) ?? "")")
        }
        // A list of rows has the id beside it.
        if let requestId = ((data as? [String: Any]) ?? envelope)["request_id"] as? String,
           let callback = self.pendingRequests.removeValue(forKey: requestId) {
            callback(type, data)
        }
        // Each request has its own answer, and the first asked is answered first.
        if let index = self.awaited[type]?.firstIndex(where: { $0.isAnswer(data) }), let first = self.awaited[type]?.remove(at: index) {
            first.completion(data)
        }
        switch type {
        case "projects_list":
            let answer = data as? [String: Any] ?? [:]
            if let list = (answer["projects"] as? [[String: Any]])?.filter({ !self.isForeign($0) }) {
                self.rawProjects = list
                self.projectsDigest = answer["digest"] as? String
                self.projectsRead = true
                self.keepLists()
                self.rebuild()
            } else if answer["unchanged"] as? Bool == true, !self.projectsRead {
                self.projectsRead = true
                self.listsRead()
            }
        case "sessions_list":
            if let list = (data as? [[String: Any]])?.filter({ !self.isForeign($0) }) {
                self.take(list: list, envelope)
            }
        case "running_sessions":
            self.running((data as? [String: Any])?["sessions"] as? [[String: Any]] ?? [])
        case "projects_changed":
            self.listProjects()
        case "external_transcript_changed":
            let notice = data as? [String: Any] ?? [:]
            var ids = Set(notice["session_ids"] as? [String] ?? [])
            if let id = notice["session_id"] as? String { ids.insert(id) }
            for id in ids {
                if let chat = self.chats[id], chat.opened {
                    if chat.total != nil { self.refresh(chat) }
                    else if !chat.reading.isEmpty { chat.refreshAgain = true }
                }
            }
            // The matching session_updated frame inserts newly imported chats,
            // and has those read again that are not open.
        case "machines":
            if let items = (data as? [String: Any])?["items"] as? [[String: Any]] {
                self.take(machines: items)
            }
        case "session_updated":
            let row = data as? [String: Any] ?? [:]
            if !self.isForeign(row, envelope) {
                self.take(rows: [row])
            }
        case "session_deleted":
            if let id = (data as? [String: Any])?["session_id"] as? String, !self.isForeign(envelope) {
                self.take(rows: [], removed: [id])
            }
        case "sessions_batch_updated":
            if let data = data as? [String: Any], let patch = data["patch"] as? [String: Any], !self.isForeign(envelope) {
                self.take(rows: (data["ids"] as? [String] ?? []).map { patch.merging(["id": $0]) { $1 } })
            }
        case "sessions_batch_deleted":
            if let data = data as? [String: Any], !self.isForeign(envelope) {
                self.take(rows: [], removed: data["session_ids"] as? [String] ?? [])
            }
        case "session_rename_result", "session_flags_result", "session_delete_result":
            if let data = data as? [String: Any] {
                self.answered(data)
            }
        case "transcript_update":
            if let data = data as? [String: Any], let session = data["session_id"] as? String, let chat = self.chats[session] {
                if data["view"] as? String ?? session == session {
                    self.show(chat, chat.transcript.take(update: data))
                } else if let agent = chat.agents.values.first(where: { $0.view == data["view"] as? String }) {
                    self.take(agent.transcript.take(update: data), of: agent, in: chat)
                }
            }
        case "view_closed":
            // The computer sends the changes of so many views at once and no more.
            if let data = data as? [String: Any], let session = data["session_id"] as? String, let chat = self.chats[session] {
                if data["view"] as? String ?? session == session {
                    chat.transcript.leave()
                    chat.opened = chat.onScreen
                } else {
                    chat.agents.values.first(where: { $0.view == data["view"] as? String })?.transcript.leave()
                }
            }
        case "chat_response":
            if let data = data as? [String: Any] {
                self.response(data)
            }
        case "voice_policy_changed":
            if let policy = (data as? [String: Any])?["cloud_policy"] as? String {
                self.noteVoiceCloudPolicy(policy)
            }
        case "running_task", "chat_ack":
            if type == "chat_ack", let data = data as? [String: Any], let session = data["session_id"] as? String, let request = self.sendNamed(by: data) {
                TelegramServerLog.write("chat_ack \(session) req \(request.request.prefix(8))")
                self.take(request, session: session, stored: (data["text"] as? String) ?? "", read: data["first_read"] as? [String: Any], msgId: data["msg_id"] as? String, audioAttachments: data["audioAttachments"] as? [[String: Any]])
            }
            if let data = data as? [String: Any], let session = data["session_id"] as? String, let chat = self.chats[session], self.isNews(data, of: chat) {
                self.runs(chat, data)
            }
        case "chat_waiting":
            if let data = data as? [String: Any], let request = self.sendNamed(by: data), let session = data["session_id"] as? String {
                self.computerKeeps(request, in: session, Wire.ChatWaiting(json: data).message)
            }
        case "waiting_messages":
            if let data = data as? [String: Any], let session = data["session_id"] as? String, let chat = self.chats[session] {
                self.take(waiting: Wire.WaitingMessages(json: data), of: chat)
            }
        case "running_task_clear":
            if let data = data as? [String: Any], let session = data["session_id"] as? String, let chat = self.chats[session], self.isNews(data, of: chat) {
                self.runEnded(chat)
            }
        case "execution.updated":
            // A run that waited for the person goes on without another
            // `running_task`, and ends without a clear.
            if let execution = (data as? [String: Any])?["execution"] as? [String: Any], let session = execution["session_id"] as? String, let chat = self.chats[session],
               let held = chat.execution, held.id == execution["execution_id"] as? String, let version = execution["status_version"] as? Int, version > held.version {
                chat.execution = (held.id, version)
                if execution["terminal_at"] is Double {
                    self.askRunState(chat)
                }
            }
        case "run_state":
            if let data = data as? [String: Any] {
                self.runState(data)
            }
        case "transcript_gap":
            if let sid = (data as? [String: Any])?["session_id"] as? String, let chat = self.chats[sid] {
                chat.agents.values.forEach { self.take(.missed, of: $0, in: chat) }
                if chat.transcript.revision != nil {
                    self.show(chat, .missed)
                }
            }
        case "session_loaded":
            if let data = data as? [String: Any] {
                self.loaded(data)
            }
        case "session_history_page":
            if let data = data as? [String: Any] {
                self.loaded(data)
            }
        case "error":
            self.notTaken(type, envelope)
            self.notChanged(envelope, code: envelope["error"] as? String)
            if envelope["data"] == nil, envelope["action"] as? String == "load_session", let request = envelope["request_id"] as? String {
                self.failLoad(request: request, code: envelope["error"] as? String)
            }
        case "action_error":
            self.notTaken(type, envelope)
            self.notChanged(data as? [String: Any], code: (data as? [String: Any])?["code"] as? String)
        case "operation_error":
            self.notTaken(type, envelope)
            if let data = data as? [String: Any] {
                let code = (data["code"] as? String) ?? ""
                self.notChanged(data, code: code)
                let request = (data["request_id"] as? String) ?? ""
                TelegramServerLog.write("operation_error \(code) action=\((data["action"] as? String) ?? "") session=\((data["session_id"] as? String) ?? "") req=\(request)")
                if self.pendingLoads[request] != nil {
                    self.failLoad(request: request, code: code)
                }
            }
        case "question.asked":
            if let dict = data as? [String: Any] {
                self.handleWaitAsked(dict)
            }
        case "question.replied":
            if let dict = data as? [String: Any], let waitId = dict["id"] as? String {
                let zh = AppLanguage.isChinese
                self.handleWaitEnded(id: waitId, source: dict, summary: zh ? "已在电脑端处理" : "Answered on computer")
            }
        case "question.rejected":
            if let dict = data as? [String: Any], let waitId = dict["id"] as? String {
                let zh = AppLanguage.isChinese
                self.handleWaitEnded(id: waitId, source: dict, summary: zh ? "已取消" : "Cancelled")
            }
        case "execution.command.updated":
            if let command = ((data as? [String: Any])?["command"] as? [String: Any]).map(Wire.CommandState.init) {
                self.handleWaitCommandResult(command)
            }
        case "permission_changed":
            if self.connected, let dict = data as? [String: Any], dict["error"] == nil,
               let sid = dict["session_id"] as? String, let chat = self.chats[sid], !chat.local {
                self.takePermission(dict, in: chat)
            }
        case "sandbox_changed":
            if let dict = data as? [String: Any], dict["error"] == nil,
               let sid = dict["session_id"] as? String, let chat = self.chats[sid] {
                if let enabled = (dict["sandbox"] as? Bool) ?? (dict["sandbox_enabled"] as? Bool) {
                    chat.settings.sandboxEnabled = enabled
                }
                if let available = dict["sandbox_available"] as? Bool {
                    chat.settings.sandboxAvailable = available
                }
                self.showChoosing(in: chat)
            }
        case "attended_changed":
            if let dict = data as? [String: Any], let sid = dict["session_id"] as? String, let chat = self.chats[sid],
               let attended = dict["attended"] as? Bool {
                chat.settings.unattended = !attended
                self.pendingRequests.removeValue(forKey: Self.attendedRequest(sid))?(type, dict)
                self.showChoosing(in: chat)
            }
        case "provider_changed", "model_switched":
            if let dict = data as? [String: Any], let sid = dict["session_id"] as? String, let chat = self.chats[sid] {
                self.applyProviderInfo(dict, to: chat)
                self.showChoosing(in: chat)
            }
        case "worktree_status":
            if let session = (data as? [String: Any])?["parent_session"] as? String, let chat = self.chats[session], chat.onScreen {
                self.readWorktrees(of: chat)
            }
        case "agent_settings_changed":
            let dict = data as? [String: Any]
            if let sid = dict?["session_id"] as? String, !sid.isEmpty {
                if let chat = self.chats[sid], !chat.local, chat.onScreen || chat.opened {
                    self.readSettings(of: chat, changed: {})
                }
            } else {
                self.defaultSettingsLoaded = false
                self.readDefaultSettings(force: true) { [weak self] in
                    if let self {
                        self.catalogue.refreshDraftGlances(for: self)
                    }
                }
                for chat in self.chats.values where !chat.local && (chat.onScreen || chat.opened) {
                    self.readSettings(of: chat, changed: {})
                }
            }
        default:
            break
        }
    }

    /// What Telegram shows of a chat's row in the computer's list.
    private struct Shown: Equatable {
        let title: String
        let preview: String
        let last: Chat.Last?
        let updated: Int32
        let created: Int32
        let pinned: Bool
        let unread: Bool
        let author: Int64?

        init(_ chat: Chat, author: Int64?) {
            self.title = chat.title
            self.preview = chat.preview
            self.last = chat.last
            self.updated = chat.updated
            self.created = chat.created
            self.pinned = chat.pinned
            self.unread = chat.unread
            self.author = author
        }
    }

    /// The agents each chat was last shown under, by the agent it names.
    private var authors: [String: Int64] = [:]
    /// Which project each chat is in, from the list of projects.
    private struct Owners {
        /// The forums of the projects shown.
        var channels: [String: Int64] = [:]
        var names: [String: String] = [:]
        /// Every project, the hidden ones too, and the one of a chat in none.
        var known: Set<String> = []
        var home: String?
        /// By chat, from a Worker whose rows do not name the project.
        var named: [String: String] = [:]
    }

    private var owners = Owners()

    /// What the list says anew, for Telegram and the computer.
    private struct News {
        var added = false
        var gone: [Chat] = []
        var retitled: [Chat] = []
        var repinned: [Chat] = []
        var changed: [Chat] = []
        var grown: [Chat] = []
        var nowRead: [String] = []
    }

    /// The fields of a chat's row that are read here; the computer sends these.
    static let rowFields = ["id", "title", "preview", "last", "status", "created_at", "updated_at", "archived", "pinned", "unread", "unread_at", "agent_id", "harness", "machine_id", "project", "project_id"]
    private static let projectFields = ["id", "name", "path", "is_default", "hidden", "same_as", "machine_id"]

    private static func byId(_ rows: [[String: Any]]) -> [String: [String: Any]] {
        return rows.reduce(into: [:]) { found, row in
            if let id = row["id"] as? String, row["archived"] as? Bool != true {
                found[id] = row.filter { self.rowFields.contains($0.key) }
            }
        }
    }

    /// Takes an answer to `listSessions`, or the newest chats when many changed at once.
    private func take(list: [[String: Any]], _ envelope: [String: Any]) {
        let request = envelope["request_id"] as? String
        let isAnswer = request != nil && request == self.listRequest
        if let request {
            for chat in self.chats.values where chat.listing == request {
                chat.listing = nil
            }
        }
        if isAnswer {
            self.listRequest = nil
            self.listStamp = envelope["stamp"] as? String
        }
        let isFirst = !self.sessionsRead
        if envelope["changes"] as? Bool == true {
            self.sessionsRead = true
            self.take(rows: list, removed: envelope["removed"] as? [String] ?? [])
            // A chat the computer took is among them, or is gone.
            self.apply(self.chats.values.filter { !$0.local && self.rawSessions?[$0.id] == nil }.map(\.id))
            self.keepLists()
        } else if envelope["has_more"] as? Bool == true || envelope["append"] as? Bool == true {
            self.take(rows: list)
            if self.listStamp != nil {
                // Some of what changed may not be among the newest.
                self.listSessions()
            }
        } else {
            self.rawSessions = Self.byId(list)
            self.sessionsRead = true
            self.keepLists()
            self.rebuild()
        }
        if isFirst, self.sessionsRead {
            self.listsRead()
            self.sendChanges()
        }
        if isAnswer, self.listsAgain {
            self.listsAgain = false
            self.listSessions()
        }
    }

    /// The lists held are the computer's own now, without a change that would have said so.
    private func listsRead() {
        if self.projectsRead, self.sessionsRead, !self.goneTaken || !self.kept.reads.isEmpty {
            self.rebuild()
        }
    }

    /// Takes the rows that changed, each whole or in part, and what the
    /// computer has no longer. Nothing is done for any other chat.
    private func take(rows: [[String: Any]], removed: [String] = []) {
        guard self.rawSessions != nil else {
            // The list that is on its way has them.
            return
        }
        var changed: [String] = []
        for row in rows {
            guard let id = row["id"] as? String else {
                continue
            }
            let fields = row.filter { Self.rowFields.contains($0.key) }
            if fields["archived"] as? Bool == true {
                self.settle(.archived, of: id)
                if self.rawSessions?.removeValue(forKey: id) != nil {
                    changed.append(id)
                }
            } else if let held = self.rawSessions?[id] {
                let next = held.merging(fields) { $1 }
                if !(next as NSDictionary).isEqual(to: held) {
                    self.rawSessions?[id] = next
                    changed.append(id)
                }
            } else if fields["title"] is String, fields["updated_at"] is Double {
                self.rawSessions?[id] = fields
                changed.append(id)
            } else if fields.count > 1 {
                // A part of a row that is not held: of a chat taken out of the
                // archive, or of one in it where a reply ended.
                self.listSessions()
            }
        }
        for id in removed {
            self.settle(.deleted, of: id)
            self.chats[id]?.listing = nil
            if self.rawSessions?.removeValue(forKey: id) != nil || self.chats[id] != nil {
                changed.append(id)
            }
        }
        if !changed.isEmpty {
            self.keepLists()
            self.apply(changed)
        }
    }

    /// Shows the chats with these ids as the list has them now.
    private func apply(_ ids: [String]) {
        guard !self.ended, self.built, self.rawSessions != nil else {
            self.rebuild()
            return
        }
        var news = News()
        for id in ids {
            let before = self.chats[id]
            if let chat = self.rawSessions?[id].flatMap({ self.listed($0, &news) }) {
                self.chats[id] = chat
            } else if let before, !before.local, before.listing == nil {
                self.chats[id] = nil
                news.gone.append(before)
            }
        }
        self.tell(news)
    }

    /// The chat of a row of the list, as the row has it now; nil when it is
    /// not shown.
    private func listed(_ item: [String: Any], _ news: inout News, authors: [String: Int64]? = nil) -> Chat? {
        guard let id = item["id"] as? String, (item["archived"] as? Bool) != true, self.kept.change(.deleted, of: id) == nil, self.kept.change(.archived, of: id) == nil else {
            return nil
        }
        let held = self.chats[id]
        var named = self.owners.named[id]
        if item.keys.contains("project_id") {
            named = (item["project_id"] as? String).flatMap { self.owners.known.contains($0) ? $0 : nil }
        }
        if let held {
            if let named, named == held.project {
                held.projectBindPending = false
            } else if self.owners.channels[held.project] != nil {
                let name = item["project"] as? String ?? ""
                if held.projectBindPending || held.live != nil || self.hasSend(in: held)
                    || (named == nil && (name.isEmpty || self.owners.names[held.project] == name)) {
                    // One list is ahead of the other for a chat begun a moment
                    // ago: it stays in its project.
                    named = held.project
                }
            }
        }
        guard let project = named ?? self.owners.home, let channel = self.owners.channels[project] else {
            return nil
        }
        let preview = TelegramMarkers.line((item["preview"] as? String) ?? "")
        var title = (item["title"] as? String) ?? ""
        if title.isEmpty || title == "New conversation" || title == "Untitled" {
            title = preview.isEmpty ? Self.unnamed : String(preview.prefix(60))
        }
        let created = Int32((item["created_at"] as? Double) ?? 0)
        let updated = Int32((item["updated_at"] as? Double) ?? Double(created))
        var chat = held ?? Chat(world: self, id: id, title: title, preview: preview, updated: updated, created: created, pinned: false, unread: false, agent: "", project: project)
        let owner = (item["machine_id"] as? String).flatMap { $0.isEmpty || $0 == "local" ? nil : $0 }
        if chat.channel != 0 && (chat.channel != channel || chat.machineID != owner) {
            // Moved to another project: there it is a chat Telegram has not seen.
            TelegramServerLog.write("moved \(id)")
            self.failQueuedSends(for: chat)
            self.discardKept(in: chat)
            self.leave(chat)
            self.catalogue.gone?(chat)
            chat = Chat(world: self, id: id, title: title, preview: preview, updated: updated, created: created, pinned: false, unread: false, agent: "", project: project)
        }
        let isNew = chat.channel == 0
        let before = Shown(chat, author: (authors ?? self.authors)[chat.agent])
        let isWritten = !preview.isEmpty && preview != chat.preview
        let isLater = updated > chat.updated
        var pinned = (item["pinned"] as? Bool) ?? false
        // What was changed here and is not the computer's yet stands: a list
        // read meanwhile still has what was before it.
        if let change = self.pending(.title, of: id, isMade: { $0.title == title }) {
            title = change.title ?? title
        }
        if let change = self.pending(.pinned, of: id, isMade: { $0.pinned == pinned }) {
            pinned = change.pinned ?? pinned
        }
        if !isNew && chat.title != title {
            news.retitled.append(chat)
        }
        if !isNew && chat.pinned != pinned {
            news.repinned.append(chat)
        }
        chat.title = title
        chat.preview = preview
        chat.last = Chat.Last(item["last"] as? [String: Any])
        chat.updated = chat.live != nil ? max(chat.updated, updated) : updated
        chat.created = created
        chat.pinned = pinned
        if isLater {
            chat.released?.later = updated
        }
        chat.unread = (item["unread"] as? Bool) ?? false
        chat.unreadAt = chat.unread ? item["unread_at"] as? Double : nil
        if let second = self.kept.reads[id] {
            let isUnseen: Bool
            if let time = chat.unreadAt, let seen = self.kept.seen(id) {
                isUnseen = time > seen
            } else {
                isUnseen = updated > second
            }
            if !chat.unread || isUnseen {
                self.kept.read(id, upTo: nil)
            } else {
                // Read here, and the computer's list is from before it knew.
                chat.unread = false
                if self.connected, self.sessionsRead, self.toldRead.insert(id).inserted {
                    news.nowRead.append(id)
                }
            }
        }
        let agent = (item["agent_id"] as? String) ?? ""
        if !isNew && chat.agent != agent {
            TelegramServerLog.write("agent of \(id.suffix(6)): \(chat.agent) -> \(agent)")
        }
        chat.agent = agent
        if let harness = item["harness"] as? String {
            chat.settings.harness = harness
        }
        chat.project = project
        chat.machineID = owner
        chat.channel = channel
        if isNew {
            // A chat the computer gives no beginning for is numbered by when it was last written to.
            let begun = created != 0 ? created : updated
            chat.topic = self.identity.topic(in: channel, of: TelegramIdentity.name(self.computer.id, id), begun: begun)
            chat.direct = self.identity.topic(in: TelegramIdentity.account, of: TelegramIdentity.name(self.computer.id, id), begun: begun)
            TelegramGlance.say(chat)
            news.added = true
        }
        if self.authors[agent] == nil {
            self.authors[agent] = self.agent(agent)?.user
        }
        chat.readThere = !chat.news.isEmpty && !chat.unread && chat.live == nil && !chat.runActive && item["status"] as? String != "running"
        if isNew || chat.readThere || Shown(chat, author: self.authors[agent]) != before {
            news.changed.append(chat)
        }
        // The computer does not send what changes in a chat that is not open.
        // While it runs its end is waited for, not each thing it does.
        if !isNew, isWritten || isLater && !chat.runActive, chat.total != nil, chat.released == nil, chat.live == nil, chat.transcript.revision == nil {
            news.grown.append(chat)
        }
        chat.listing = nil
        return chat
    }

    /// Tells Telegram what the list says anew, and the computer what was read here.
    private func tell(_ news: News) {
        for chat in news.gone {
            TelegramServerLog.write("gone \(chat.id)")
            self.failQueuedSends(for: chat, code: "chat_gone")
            self.discardKept(in: chat)
            self.kept.forget(chat.id)
            self.catalogue.gone?(chat)
        }
        for chat in news.retitled {
            self.catalogue.retitled?(chat)
        }
        for chat in news.repinned {
            self.catalogue.repinned?(chat)
        }
        for chat in news.changed {
            self.catalogue.touched?(chat)
        }
        if self.connected {
            for chat in news.grown {
                self.refresh(chat)
            }
        }
        if news.added || !news.gone.isEmpty {
            self.catalogue.remark()
        }
        if !news.nowRead.isEmpty {
            // Without a chat on screen: the person may be in another by now.
            var frame: [String: Any] = ["action": "mark_sessions_read", "session_ids": news.nowRead]
            let times = news.nowRead.reduce(into: [String: Double]()) { $0[$1] = self.kept.seen($1) }
            if self.capabilities?.contains("read_up_to") == true, !times.isEmpty {
                frame["read_up_to"] = times
            }
            self.send(frame)
        }
    }

    /// Puts the lists together: at the start, and when the projects, the
    /// agents or the whole list of chats are others.
    func rebuild() {
        guard !self.ended, self.agentsRead, let rawProjects = self.rawProjects, let rawSessions = self.rawSessions else {
            return
        }
        var listed: [(item: [String: Any], id: String, isDefault: Bool)] = []
        var owners = Owners()
        for item in rawProjects {
            guard let id = item["id"] as? String else {
                continue
            }
            let isDefault = (item["is_default"] as? Bool) ?? false
            if isDefault {
                owners.home = id
            }
            for session in (item["session_ids"] as? [String]) ?? [] {
                owners.named[session] = id
            }
            let isKnown = !owners.known.insert(id).inserted
            if (item["hidden"] as? Bool) != true && !isKnown {
                listed.append((item, id, isDefault))
            }
        }
        owners.channels = self.catalogue.forums(of: self, listed.map { ($0.id, $0.item["same_as"] as? String) })
        self.projects = listed.compactMap { listed in
            owners.channels[listed.id].map { Project(id: listed.id, name: (listed.item["name"] as? String) ?? "", channel: $0, isDefault: listed.isDefault, path: (listed.item["path"] as? String) ?? "", sameAs: listed.item["same_as"] as? String) }
        }
        owners.names = Dictionary(self.projects.map { ($0.id, $0.name) }, uniquingKeysWith: { first, _ in first })
        self.owners = owners
        var news = News()
        var chats: [String: Chat] = [:]
        let authors = self.authors
        self.authors = [:]
        // In one order at every start: chats begun in the same second are numbered by it.
        for (_, item) in rawSessions.sorted(by: { $0.key < $1.key }) {
            if let chat = self.listed(item, &news, authors: authors) {
                chats[chat.id] = chat
            }
        }
        let before = self.chats
        for (id, chat) in before where (chat.local || chat.listing != nil) && chats[id] == nil {
            if let channel = owners.channels[chat.project], channel != chat.channel {
                // Its project is in another row now.
                self.catalogue.gone?(chat)
                self.place(begun: chat, in: channel, isLocal: chat.local)
                news.changed.append(chat)
            }
            chats[id] = chat
        }
        if !self.built {
            for begun in self.kept.begun {
                if let chat = chats[begun.id] {
                    // The computer has it, and Telegram may have no answer yet.
                    chat.begunBy = begun.message
                } else if let channel = owners.channels[begun.project] {
                    let chat = Chat(world: self, id: begun.id, title: begun.title, preview: "", updated: begun.created, created: begun.created, pinned: false, unread: false, agent: begun.agent, project: begun.project)
                    chat.untitled = begun.untitled
                    self.restore(begun.choices ?? [], in: chat)
                    chat.begunBy = begun.message
                    chat.written = begun.message != 0
                    self.place(begun: chat, in: channel)
                    chats[chat.id] = chat
                }
            }
        }
        self.chats = chats
        self.catalogue.projectsChanged()
        if self.built {
            news.gone = before.filter { chats[$0.key] == nil }.map(\.value)
            self.tell(news)
        } else {
            self.opened()
        }
        self.catalogue.becomeReady()
        if self.projectsRead && self.sessionsRead && !self.goneTaken {
            self.catalogue.listed?()
        }
        if self.connected {
            self.drainAllQueuedSends()
        }
    }

    /// A chat begun on the phone has its place before the computer has it.
    private func place(begun chat: Chat, in channel: Int64, isLocal: Bool = true) {
        let name = TelegramIdentity.name(self.computer.id, chat.id)
        chat.channel = channel
        chat.topic = self.identity.topic(in: channel, of: name, begun: chat.created)
        chat.direct = self.identity.topic(in: TelegramIdentity.account, of: name, begun: chat.created)
        TelegramGlance.say(chat)
        chat.shown = [.forum, .agent]
        chat.total = chat.total ?? 0
        chat.local = isLocal
    }

    /// The person has seen a chat up to now. The computer is told at once,
    /// or with its next lists, and it is kept until those say so too: a
    /// reply written after it stays unread.
    func markRead(_ chat: Chat) {
        chat.unread = false
        guard !self.isDemo, !chat.local else {
            return
        }
        self.kept.read(chat.id, upTo: chat.updated, seen: chat.unreadAt)
        if self.connected {
            self.toldRead.insert(chat.id)
            self.onScreen = true
            var frame: [String: Any] = ["action": "mark_session_read", "session_id": chat.id]
            if self.capabilities?.contains("read_up_to") == true, let time = chat.unreadAt {
                // A reply written since then stays unread.
                frame["read_up_to"] = time
            }
            self.connection.send(frame)
        }
        chat.unreadAt = nil
    }

    /// No chat of this computer is on the screen any more: replies from now
    /// on are unread.
    func leftChat() {
        if self.onScreen, self.connected, self.capabilities?.contains("read_up_to") == true {
            self.connection.send(["action": "mark_session_read"])
        }
        self.onScreen = false
    }

    // MARK: A chat's turns

    private func scheduleLoadTimeout(_ request: String, session: String) {
        self.queue.asyncAfter(deadline: .now() + 20.0) { [weak self] in
            guard let self, self.pendingLoads[request] != nil else {
                return
            }
            TelegramServerLog.write("load timeout \(session) req \(request.prefix(8))")
            self.failLoad(request: request)
        }
    }

    /// `code` is the computer's reason; nil: it did not answer.
    private func failLoad(request: String, code: String? = nil) {
        let session = self.pendingLoads.removeValue(forKey: request)
        self.asked.removeValue(forKey: request)
        if session != nil {
            // One that waited for a connection is not wanted any more.
            self.connection.withdraw(request)
        }
        let wasRefresh = self.refreshes.remove(request) != nil
        let page = self.pages.removeValue(forKey: request)
        if wasRefresh {
            if let session, let chat = self.chats[session] {
                chat.refreshing = false
                chat.refreshAgain = false
                self.drainQueuedSend(for: chat)
            }
            return
        }
        if let page {
            page(false)
            return
        }
        if let chat = session.flatMap({ self.chats[$0] }) {
            self.finishReading(chat, self.failure(code))
        }
    }

    /// Why a chat of this computer cannot be read.
    private func failure(_ code: String?) -> TelegramLoadFailure {
        if code == nil, let absence = self.catalogue.absence(of: self, seen: false) {
            return TelegramLoadFailure(absence: absence)
        }
        return TelegramLoadFailure(code: code, by: self.catalogue.name(of: self))
    }

    /// The connection is over, and with it what was asked on it. A chat being
    /// read is asked for again on the next one, unless there is none.
    private func failAllLoads() {
        for (request, session) in self.pendingLoads {
            if let chat = self.chats[session], !chat.reading.isEmpty, self.pages[request] == nil, !self.refreshes.contains(request) {
                self.pendingLoads[request] = nil
                self.waitForConnection(chat)
            } else {
                self.failLoad(request: request)
            }
        }
        for chat in self.chats.values {
            chat.refreshing = false
            chat.refreshAgain = false
        }
        let leftoverPages = Array(self.pages.values)
        self.pages.removeAll()
        for page in leftoverPages {
            page(false)
        }
        self.refreshes.removeAll()
        self.asked.removeAll()
        self.pendingLoads.removeAll()
    }

    /// Gives a chat's newest turns once they are held: read from the computer,
    /// or those of before. `side` is where Telegram asks for them.
    func read(_ chat: Chat, _ side: Side = .forum, completion: @escaping (Bool) -> Void) {
        let asked = chat.shown.insert(side).inserted
        chat.opened = true
        self.connection.wanted()
        if chat.total != nil && chat.released == nil {
            if asked {
                // Read for the other place already: here they are in the answer.
                _ = self.last(of: chat, side)
            }
            completion(true)
            self.follow(chat)
            return
        }
        if !self.connected, chat.reading.isEmpty, self.showKept(chat) {
            completion(true)
            return
        }
        chat.reading.append(completion)
        guard chat.reading.count == 1 else {
            return
        }
        if self.connected {
            self.ask(chat)
        } else {
            self.waitForConnection(chat)
        }
    }

    /// The next connection asks for the chat (`connectionChanged`). Where none
    /// comes about, `absent` ends the wait, and otherwise the time does.
    private func waitForConnection(_ chat: Chat) {
        self.waits += 1
        let wait = self.waits
        chat.wait = wait
        self.queue.asyncAfter(deadline: .now() + 20) { [weak self, weak chat] in
            guard let self, let chat, chat.wait == wait, !self.connected, !chat.reading.isEmpty else {
                return
            }
            self.finishReading(chat, self.failure(nil))
        }
    }

    /// Reads a chat again that could not be read. Telegram has been answered
    /// for it: it does not ask for the turns, so it is given all of them.
    func readAgain(_ chat: Chat, completion: @escaping () -> Void = {}) {
        guard chat.failure != nil || chat.isOwed else {
            completion()
            return
        }
        self.read(chat, chat.shown.first ?? .forum) { [weak self, weak chat] found in
            guard let self, let chat, found, chat.total != nil else {
                completion()
                return
            }
            self.read(chat, backTo: 0) { [weak self, weak chat] found in
                if let self, let chat {
                    self.touch(chat)
                    if found, chat.released == nil, !chat.refreshing || !chat.transcript.turns.isEmpty {
                        chat.isOwed = chat.filing != 0
                    }
                }
                completion()
            }
        }
    }

    /// The fields of a read beside the turns that are read here; the computer
    /// sends these.
    private static let headFields = ["active_branch_id", "settings", "provider_info", "run_active", "run_task", "run_seq", "restart_undecided", "waiting_messages"]
    /// Those that say how the chat is and not what is in it: they are not kept for the next run of the app.
    private static let runFields: Set<String> = ["run_active", "run_task", "run_seq", "restart_undecided", "waiting_messages"]
    /// How many of a chat's newest turns are kept for the next run of the app.
    private static let pageTurns = 20

    /// Asks for a chat's newest turns: those that changed, when it can be said
    /// what is held.
    private func ask(_ chat: Chat, whole: Bool = false, _ more: [String: Any] = [:]) {
        let request = UUID().uuidString.lowercased()
        self.pendingLoads[request] = chat.id
        self.asked[request] = Date()
        if chat.total != nil && chat.reading.isEmpty {
            chat.refreshing = true
            self.refreshes.insert(request)
        }
        self.scheduleLoadTimeout(request, session: chat.id)
        var frame: [String: Any] = ["action": "load_session", "session_id": chat.id, "request_id": request, "history_version": 3, "fields": Self.headFields]
        frame["since"] = whole ? nil : chat.transcript.position
        self.send(frame.merging(more) { $1 })
    }

    /// Has the computer send what changes in a chat that is open.
    private func follow(_ chat: Chat) {
        if self.connected, chat.total != nil, !chat.local, !chat.refreshing, chat.transcript.revision == nil {
            self.refresh(chat, external: false)
        }
    }

    /// How many of the chats that were left keep their turns in memory.
    private static let held = 10
    /// The chats that were left, the last one at the end.
    private var left: [String] = []

    /// Lets the turns of the chats go that were left before the last `count`.
    /// Telegram has their messages and shows them; what changed in one since
    /// is read when it is opened (`follow`, `readBack`).
    private func release(beyond count: Int = TelegramWorld.held) {
        for id in self.left.dropLast(count) {
            guard let chat = self.chats[id], !chat.opened else {
                self.left.removeAll(where: { $0 == id })
                continue
            }
            if !chat.local, !chat.runActive, !chat.refreshing, !chat.changedPending, chat.live == nil, chat.filing == 0, chat.reading.isEmpty,
               chat.queuedSends.isEmpty, chat.waits.isEmpty, !self.hasSend(in: chat) {
                self.left.removeAll(where: { $0 == id })
                self.release(chat)
            }
        }
    }

    private func release(_ chat: Chat) {
        // Telegram is told all there is first.
        self.catalogue.touched?(chat)
        var last: [Side: [Entry]] = [:]
        for side in chat.shown where self.place(chat, side) != nil {
            let entries = self.messages(of: chat, side).dropFirst()
            let ids = [entries.last(where: \.out)?.id, entries.last?.id]
            last[side] = entries.filter { ids.contains($0.id) }.map(\.made)
        }
        chat.released = Chat.Released(last: last)
        chat.isCut = true
        chat.transcript.clear()
        chat.turns = [:]
        chat.changed = []
        chat.results = [:]
        chat.agents = [:]
    }

    /// The phone is short of memory: only what is on the screen stays.
    func free() {
        self.release(beyond: 0)
    }

    /// Whether a message Telegram has is of a turn before those held here:
    /// that it is not among them says nothing.
    func isBefore(_ chat: Chat, _ side: Side, _ id: Int32) -> Bool {
        return self.turn(of: id, in: chat, side).map { $0 < chat.transcript.first } ?? false
    }

    /// The turn of a message Telegram has from before the chat's turns were let go.
    private func turn(of id: Int32, in chat: Chat, _ side: Side) -> Int? {
        guard chat.isCut, let sequence = self.place(chat, side)?.sequence else {
            return nil
        }
        switch self.identity.spot(in: sequence, id: id)?.spot {
        case let .row(turn, _), let .part(turn, _, _):
            return turn
        default:
            return nil
        }
    }

    /// The newest turns of a chat are here, and not all before them back to
    /// those Telegram has messages of. It asks for none of these, so they are
    /// read too while the person looks at it.
    private func readBack(_ chat: Chat) {
        guard chat.isCut, chat.released == nil, chat.onScreen else {
            return
        }
        let oldest = chat.shown.flatMap { side in chat[keyPath: side.told].keys.compactMap { self.turn(of: $0, in: chat, side) } }.min()
        self.read(chat, backTo: oldest ?? chat.transcript.first) { [weak self, weak chat] found in
            if let self, let chat, found, chat.released == nil {
                chat.isCut = chat.filing != 0
                self.touch(chat)
            }
        }
    }

    /// Nothing of the chat is shown any more: what changes in it is read when
    /// the list says so, or when its run ends.
    private func leave(_ chat: Chat) {
        chat.opened = false
        self.left.removeAll(where: { $0 == chat.id })
        if chat.total != nil, chat.released == nil {
            self.left.append(chat.id)
            self.release()
        }
        self.leaveAgents(of: chat, closes: true)
        guard chat.transcript.revision != nil else {
            return
        }
        chat.transcript.leave()
        self.endDraft(chat)
        self.send(["action": "close_view", "session_id": chat.id, "view": chat.id])
    }

    /// A chat came on the screen or left it. Those Telegram read before and
    /// does not show are not followed any more.
    func onScreen(_ chat: Chat, _ visible: Bool) {
        chat.onScreen = visible
        if visible {
            chat.opened = true
            self.follow(chat)
            self.readWorktrees(of: chat)
            if !chat.refreshing {
                self.readBack(chat)
            }
            self.readAgain(chat)
        }
    }

    func leaveOthers() {
        for chat in self.chats.values where chat.opened && !chat.onScreen && !self.hasUnansweredSend(in: chat) {
            self.leave(chat)
        }
    }

    /// Sends a frame, saying which chats are open when that has changed: the
    /// computer sends the text of these as it is written, and of no other.
    private func send(_ frame: [String: Any]) {
        let shown = Set(self.chats.values.lazy.filter { $0.opened && !$0.local }.map(\.id))
        var frame = frame
        if self.connected, shown != self.toldShown {
            self.toldShown = shown
            frame["shown"] = shown.sorted()
        }
        self.connection.send(frame)
    }

    /// Shows the page the phone kept of a chat. The computer's own takes its
    /// place on the next connection (`stale`).
    private func showKept(_ chat: Chat) -> Bool {
        guard !chat.local, let page = self.kept.page(of: chat.id) else {
            return false
        }
        chat.stale = true
        chat.head = page.filter { Self.headFields.contains($0.key) }
        self.take(head: page, of: chat)
        let released = chat.released
        chat.released = nil
        self.show(chat, chat.transcript.take(read: page) ?? [])
        self.noteHanded(chat, but: released)
        self.learn(chat) { [weak self, weak chat] in
            if let chat {
                self?.catalogue.touched?(chat)
            }
        }
        return true
    }

    /// A row of the page the phone kept of a chat, which is not shown for it.
    func keptRow(of chat: Chat, turn: Int, index: Int) -> Row? {
        if self.isDemo {
            let rows = chat.turns[turn] ?? []
            return rows.indices.contains(index) ? rows[index] : nil
        }
        guard let page = self.kept.page(of: chat.id) else {
            return nil
        }
        let transcript = TelegramTranscript()
        _ = transcript.take(read: page)
        let rows = transcript.turn(at: turn)?.rows.compactMap { self.row($0, Row.Source(version: $0.version, isStale: false, isStopped: false), of: chat) } ?? []
        return rows.indices.first(where: { Self.spot(of: $0, in: rows) == index }).map { rows[$0] }
    }

    /// What a row is numbered by in its turn. A steer stands before the reply,
    /// which has a number already and gets one after it: Telegram shows
    /// messages in the order of their numbers.
    static func spot(of index: Int, in rows: [Row]) -> Int {
        return index + 100 * rows[...index].filter(\.isSteer).count
    }

    private func take(head data: [String: Any], of chat: Chat) {
        chat.branch = data["active_branch_id"] as? String
        self.applySettings(data["settings"] as? [String: Any], to: chat)
        self.applyProviderInfo(data["provider_info"] as? [String: Any], to: chat)
        if let harness = (data["settings"] as? [String: Any])?["harness"] as? String {
            chat.settings.harness = harness
        }
        self.showChoosing(in: chat)
        self.showWorktree(of: chat)
        if chat.onScreen {
            self.readWorktrees(of: chat)
        }
    }

    /// Keeps the chat as it is now for the next run of the app.
    private func keepPage(_ chat: Chat) {
        self.kept.keep(page: chat.head.merging(chat.transcript.page(Self.pageTurns)) { $1 }, of: chat.id)
    }

    /// Reads the turns before the oldest one held, down to `turn`.
    func read(_ chat: Chat, backTo turn: Int, completion: @escaping (Bool) -> Void) {
        let oldest = chat.transcript.first
        guard oldest > max(0, turn), let cursor = chat.transcript.turns.first?.id else {
            completion(true)
            return
        }
        let request = UUID().uuidString.lowercased()
        self.pendingLoads[request] = chat.id
        self.pages[request] = { [weak self, weak chat] found in
            guard let self, let chat, found, chat.transcript.first < oldest else {
                completion(found)
                return
            }
            self.read(chat, backTo: turn, completion: completion)
        }
        self.scheduleLoadTimeout(request, session: chat.id)
        self.send(["action": "load_session", "session_id": chat.id, "request_id": request, "history_version": 3, "history_before": cursor])
    }

    private func loaded(_ data: [String: Any]) {
        let request = data["request_id"] as? String
        guard let id = data["id"] as? String, let chat = self.chats[id] else {
            if let request {
                self.failLoad(request: request)
            }
            return
        }
        // Late replies to a timed-out or superseded page cannot bind
        // to the new branch.
        guard let request, self.pendingLoads.removeValue(forKey: request) == id else {
            return
        }
        if let asked = self.asked.removeValue(forKey: request) {
            TelegramServerLog.write("read \(id) in \(Int(Date().timeIntervalSince(asked) * 1000)) ms")
        }
        if let page = self.pages.removeValue(forKey: request) {
            self.show(chat, chat.transcript.take(page: data))
            self.learning(chat) { [weak self, weak chat] in
                if let self, let chat {
                    // Turns read because Telegram asked for them are given in the answer, and it is told the others.
                    self.handed(chat)
                    if chat.isCut {
                        self.touch(chat)
                    }
                    page(true)
                }
            }
            return
        }
        let refresh = self.refreshes.remove(request) != nil
        let released = chat.released
        chat.head = data.filter { Self.headFields.contains($0.key) && !Self.runFields.contains($0.key) }
        self.take(head: data, of: chat)
        guard self.taken(chat, read: data) else {
            // It names what is not held any more.
            chat.refreshing = false
            self.ask(chat, whole: true)
            return
        }
        if let waiting = data["waiting_messages"] as? [String: Any] {
            self.take(waiting: Wire.WaitingMessages(json: waiting), of: chat)
        }
        if self.isNews(data, of: chat), let active = data["run_active"] as? Bool {
            if active {
                self.runs(chat, data["run_task"] as? [String: Any])
            } else {
                chat.runActive = data["restart_undecided"] as? Bool == true
                chat.execution = nil
                if !self.hasUnansweredSend(in: chat) {
                    chat.stopWanted = false
                }
                self.catalogue.working?(chat, false)
                if let live = chat.live {
                    // The computer took it and runs nothing: this read has all there is of it.
                    chat.live = nil
                    self.show(chat, [live])
                }
            }
        }
        if !chat.opened {
            // It was read once, for what changed meanwhile.
            self.leave(chat)
        }
        self.learning(chat) { [weak self, weak chat] in
            guard let self, let chat else {
                return
            }
            if refresh {
                chat.refreshing = false
                self.touch(chat)
            } else {
                self.handed(chat, but: released)
                self.finishReading(chat, nil)
            }
            self.readBack(chat)
            self.followAgents(of: chat)
            if chat.refreshAgain {
                chat.refreshAgain = false
                self.refresh(chat)
            } else {
                self.drainQueuedSend(for: chat)
            }
        }
    }

    /// Takes a read of the newest turns; false when it goes on from something
    /// that is not held.
    private func taken(_ chat: Chat, read data: [String: Any]) -> Bool {
        let (first, end) = (chat.transcript.first, chat.transcript.end)
        guard let changed = chat.transcript.take(read: data) else {
            return false
        }
        if chat.transcript.first != first {
            // Another branch, or turns further on: a page asked for before is of neither.
            for (key, _) in self.pendingLoads where self.pendingLoads[key] == chat.id && self.pages[key] != nil {
                self.failLoad(request: key)
            }
            if first < end, first < chat.transcript.first {
                chat.isCut = true
            }
        }
        chat.stale = false
        chat.released = nil
        // What a command answered stands until the chat is read again.
        let local = chat.turns.keys.filter { $0 >= chat.transcript.end && $0 != chat.live }
        self.show(chat, changed.union(local))
        self.keepPage(chat)
        return true
    }

    /// A message is given with its files, so what Telegram is told of them is
    /// learned before the turns are; the wait is bounded, so slow attachment
    /// probes never stall opening a topic.
    private func learning(_ chat: Chat, _ finish: @escaping () -> Void) {
        var completed = false
        let once = {
            if !completed {
                completed = true
                finish()
            }
        }
        self.queue.asyncAfter(deadline: .now() + 1.5, execute: once)
        self.learn(chat) { [weak self, weak chat] in
            if completed, let chat {
                self?.touch(chat)
            }
            once()
        }
    }

    /// Telegram has the chat's turns from the answer it waits for. Of one
    /// that was let go it has the messages, and is told what is another.
    private func handed(_ chat: Chat, but released: Chat.Released? = nil) {
        self.noteHanded(chat, but: released)
        if released == nil {
            self.write(chat)
        } else {
            self.touch(chat)
        }
    }

    private func noteHanded(_ chat: Chat, but released: Chat.Released?) {
        for side in chat.shown where self.place(chat, side) != nil && released?.last[side] == nil {
            _ = self.last(of: chat, side)
        }
    }

    // MARK: What changed in a chat's turns

    /// Shows what a frame did to a chat's turns: a step at once, a passage or
    /// a thought as often as an eye follows, not once a token.
    private func show(_ chat: Chat, _ change: TelegramTranscript.Change) {
        switch change {
        case .none:
            break
        case .missed:
            chat.transcript.leave()
            self.refresh(chat)
        case let .rows(places):
            self.show(chat, places)
            self.learnNew(chat, places)
            if places.contains(chat.transcript.end - 1), chat.transcript.turns.last?.rows.contains(where: \.isOpen) == false {
                self.keepPage(chat)
            }
        case .text(_, thinking: false):
            guard !chat.draftPending else {
                return
            }
            chat.draftPending = true
            self.queue.asyncAfter(deadline: .now() + 0.1) { [weak self, weak chat] in
                if let self, let chat {
                    chat.draftPending = false
                    self.write(chat)
                }
            }
        case let .text(turn, thinking: true):
            chat.changed.insert(turn)
            guard !chat.changedPending else {
                return
            }
            chat.changedPending = true
            self.queue.asyncAfter(deadline: .now() + 0.35) { [weak self, weak chat] in
                if let self, let chat {
                    chat.changedPending = false
                    if !chat.changed.isEmpty {
                        self.show(chat, chat.changed)
                        self.touch(chat)
                    }
                }
            }
        }
    }

    /// What an agent writes is shown as often as an eye follows.
    func agentsChanged(in chat: Chat) {
        guard !chat.agentsPending else {
            return
        }
        chat.agentsPending = true
        self.queue.asyncAfter(deadline: .now() + 0.35) { [weak self, weak chat] in
            if let self, let chat {
                chat.agentsPending = false
                self.showAgents(of: chat)
                self.touch(chat)
            }
        }
    }

    /// Learns the files of turns that are new before Telegram is given them.
    private func learnNew(_ chat: Chat, _ places: Set<Int>) {
        let files = places.flatMap { chat.turns[$0] ?? [] }.flatMap(\.files)
        if files.isEmpty {
            self.touch(chat)
        } else {
            self.files.learn(files, session: chat.id, connection: self.connection) { [weak self, weak chat] in
                if let self, let chat {
                    self.touch(chat)
                }
            }
        }
    }

    /// Tells Telegram what changed in a chat's messages, and then what is
    /// being written: a passage that ended is in its message before its draft goes.
    private func touch(_ chat: Chat) {
        guard chat.filing == 0 else {
            return
        }
        self.catalogue.touched?(chat)
        self.pushAudioTranscriptions(chat)
        self.write(chat)
    }

    /// Makes what is shown of the turns at these places.
    private func show(_ chat: Chat, _ places: Set<Int>) {
        self.placeLive(chat)
        for place in places.union(chat.changed) {
            guard let turn = chat.transcript.turn(at: place) else {
                if place != chat.live {
                    chat.turns[place] = nil
                }
                continue
            }
            let rows = self.rows(of: turn, at: place, in: chat)
            chat.turns[place] = self.withError(rows, at: place, of: chat)
            if let written = rows.map(\.date).max(), written > chat.updated {
                chat.updated = written
            }
        }
        chat.changed = []
        chat.total = max(chat.transcript.end, (chat.turns.keys.max() ?? -1) + 1)
        self.settle(chat)
    }

    /// The rows of a turn; those that are as they were stay.
    private func rows(of turn: TelegramTranscript.Turn, at place: Int, in chat: Chat) -> [Row] {
        let held = Dictionary((chat.turns[place] ?? []).map { ($0.id, $0) }, uniquingKeysWith: { $1 })
        return self.withResults(turn.rows.compactMap { row in
            let source = Row.Source(version: row.version, isStale: chat.stale, isStopped: chat.stopped == row.id)
            return held[row.id].flatMap { $0.source == source ? $0 : nil } ?? self.row(row, source, of: chat)
        }, of: chat)
    }

    /// The turn a message of this phone began has the place behind those of
    /// the computer until it is one of them.
    private func placeLive(_ chat: Chat) {
        guard let live = chat.live else {
            return
        }
        let words = chat.turns[live]?.first?.content
        let own = chat.transcript.turns.suffix(Self.pageTurns).lastIndex { turn in
            let isSame = turn.request == nil && turn.rows.first?.role == "user" && turn.rows.first?.content.value == words
            return turn.request == chat.liveRequest && turn.request != nil || isSame && chat.transcript.first + (chat.transcript.turns.firstIndex { $0.id == turn.id } ?? 0) >= live
        }
        if own != nil {
            chat.live = nil
            chat.changed.insert(live)
            return
        }
        let next = chat.transcript.end
        guard live < next else {
            return
        }
        // The computer took it, and names it in a turn that is still to come.
        chat.live = nil
        chat.changed.insert(live)
    }

    /// Why a turn failed stands where its reply would, until there is one.
    private func withError(_ rows: [Row], at place: Int, of chat: Chat) -> [Row] {
        guard let error = chat.lastError, error.turn == place, !rows.contains(where: { $0.role == "assistant" && !($0.content.isEmpty && $0.blocks.isEmpty) }) else {
            return rows
        }
        return rows + [Row(id: "error", role: "assistant", kind: "assistant", content: error.failure.text, date: error.date, blocks: [error.failure.block], running: false)]
    }

    /// A row as Telegram is given it. The passage a reply is at is in its draft
    /// and not in its message, unless the person stopped the reply.
    func row(_ row: TelegramTranscript.Row, _ source: Row.Source, of chat: Chat) -> Row? {
        let kind = (row.fields["rowKind"] as? String) ?? row.role
        guard row.role == "user" || row.role == "assistant", kind == "user" || kind == "assistant" else {
            return nil
        }
        // Of a page kept, or read last before the connection was lost, it is
        // not known whether it still runs.
        let runs = row.isOpen && !source.isStale
        var blocks = row.blocks
        var words = row.content.value
        if runs, !source.isStopped, row.writing != nil, let last = blocks.popLast()?.text {
            words = row.content.prefix(max(0, row.content.length - last.length)).trimmingCharacters(in: .whitespacesAndNewlines)
        }
        let written = TelegramMarkers.split(words)
        var shown = blocks.map { block -> [String: Any] in
            var item = block.json
            if runs, block.type == "tool", item["result"] == nil || item["result"] is NSNull {
                item["running"] = true
            } else if !written.files.isEmpty, block.type == "text", let text = block.text {
                // A reply's words are in its blocks as well.
                item["text"] = TelegramMarkers.split(text.value).text
            }
            return item
        }
        shown = Self.withAgents(shown, of: row, runs: runs)
        var text = written.text
        // The computer says why a reply failed beside what it says.
        if row.role == "assistant", row.fields["status"] as? String == "error" {
            let failure = ReplyFailure(AppLanguage.read(row.fields, "errorHeadline"), detail: row.fields["errorDetail"] as? String ?? "")
            // A page is made of the blocks, or of the words where no block has any.
            if !text.isEmpty, !shown.contains(where: { $0["type"] as? String == "text" && ($0["text"] as? String)?.isEmpty == false }) {
                shown.append(["type": "text", "text": text])
            }
            shown.append(failure.block)
            text = text.isEmpty ? failure.text : text + "\n\n" + failure.text
        }
        let rawAudio = (row.fields["audioAttachments"] as? [[String: Any]] ?? []).compactMap(AudioAttachment.init)
        let audioAttachments = rawAudio.map { parsed -> AudioAttachment in
            if let live = chat.liveAudioAttachments[parsed.attachmentId],
               Self.shouldReplaceAudio(parsed, with: live) {
                return live
            }
            return parsed
        }
        return Row(id: row.id, role: row.role, kind: kind, content: text, date: Int32((row.fields["timestamp"] as? Double) ?? 0), blocks: shown, running: runs && row.fields["status"] as? String != "paused", files: written.files, isSteer: row.fields["steering"] as? Bool == true, audioAttachments: audioAttachments, source: source)
    }

    /// Keeps Telegram's draft at the passage being written; a passage that
    /// ended, or whose reply the person stopped, has none.
    private func write(_ chat: Chat) {
        guard !self.isDemo, chat.filing == 0 else {
            return
        }
        let row = chat.transcript.revision == nil ? nil : chat.transcript.turns.suffix(2).flatMap(\.rows).last { $0.writing != nil }
        guard let row, let writing = row.writing, chat.stopped != row.id else {
            if chat.transcript.revision != nil || !chat.runActive {
                self.endDraft(chat)
            }
            return
        }
        let passage = "\(row.id)|\(writing.block)"
        if chat.passage != passage {
            self.endDraft(chat)
            chat.passage = passage
            chat.draft = Int64.random(in: 1 ... Int64.max)
        }
        if chat.draftText != writing.text {
            chat.draftText = writing.text
            self.sayDraft(chat)
        }
    }

    /// Whether the reply whose passage is being written has a message already.
    func hasMessage(ofDraftIn chat: Chat) -> Bool {
        guard let reply = chat.passage?.split(separator: "|").first else {
            return false
        }
        return chat.turns.values.contains { rows in
            rows.contains { $0.id == reply && !($0.content.isEmpty && $0.files.isEmpty && TelegramRich.steps($0.blocks, running: $0.running, thinkingOverrides: [:]) == nil) }
        }
    }

    /// Telegram drops a draft that it hears nothing of for 20 seconds.
    private static let draftLasts = 15.0

    private func sayDraft(_ chat: Chat) {
        guard let id = chat.draft else {
            return
        }
        chat.draftSaid += 1
        let said = chat.draftSaid
        self.catalogue.streamed?(chat, id)
        self.queue.asyncAfter(deadline: .now() + Self.draftLasts) { [weak self, weak chat] in
            if let self, let chat, chat.draftSaid == said, self.connected {
                self.sayDraft(chat)
            }
        }
    }

    /// Learns what Telegram is told of the files a chat's turns carry.
    private func learn(_ chat: Chat, completion: @escaping () -> Void) {
        var files: [TelegramFile] = []
        for rows in chat.turns.values {
            for row in rows where !row.files.isEmpty {
                files += row.files
            }
        }
        if files.isEmpty {
            completion()
        } else {
            self.files.learn(files, session: chat.id, connection: self.connection, completion: completion)
        }
    }

    /// The chat's turns are read, or cannot be: `failure`. Then it is shown as it was, if the phone has that.
    private func finishReading(_ chat: Chat, _ failure: TelegramLoadFailure?) {
        let found = failure == nil || ((chat.total == nil || chat.released != nil) && !chat.reading.isEmpty && self.showKept(chat))
        let before = chat.failure
        chat.failure = found || chat.total != nil ? nil : failure
        if chat.failure != nil {
            chat.isOwed = true
        }
        let reading = chat.reading
        chat.reading = []
        for completion in reading {
            completion(found)
        }
        if let before, chat.failure != nil, chat.failure != before {
            self.catalogue.touched?(chat)
        }
    }

    // MARK: Live

    private static var now: Int32 {
        return Int32(Date().timeIntervalSince1970)
    }

    /// Asks for what changed in the computer's list of chats, or for all of it
    /// when none is held. It has every chat it took by now, so an answer
    /// without one of them means that it is gone.
    private func listSessions() {
        guard self.listRequest == nil else {
            self.listsAgain = true
            return
        }
        let request = UUID().uuidString.lowercased()
        self.listRequest = request
        for chat in self.chats.values where chat.listing != nil {
            chat.listing = request
        }
        self.send(["action": "list_sessions", "history_version": 3, "request_id": request, "local_only": true, "include_archived": false,
                   "fields": Self.rowFields, "since": self.rawSessions == nil ? "" : self.listStamp ?? ""])
    }

    /// The computer's own only: the phone has the others' from themselves.
    private func listProjects() {
        var frame: [String: Any] = ["action": "list_projects", "session_id": "", "local_only": true, "fields": Self.projectFields]
        frame["known"] = self.rawProjects == nil ? nil : self.projectsDigest
        self.send(frame)
    }

    /// Whether what a frame tells is of another computer linked to this one.
    /// A Worker that leads to those tells of them as well.
    private func isForeign(_ row: [String: Any], _ envelope: [String: Any] = [:]) -> Bool {
        guard self.abilities?.contains("machine_passage") == true, let machine = (row["machine_id"] ?? envelope["machine_id"]) as? String else {
            return false
        }
        return !machine.isEmpty && machine != "local"
    }

    /// The computers linked to this one, from its list of machines.
    private func take(machines items: [[String: Any]]) {
        var found: [(name: String, host: String?)] = []
        let linked = items.compactMap { item -> ComputerList.Machine? in
            guard let id = item["id"] as? String, item["enabled"] as? Bool != false,
                  (item["connection"] as? [String: Any])?["kind"] as? String == "openprogram" else {
                return nil
            }
            if item["discovered"] as? Bool == true {
                found.append((name: (item["name"] as? String) ?? id, host: item["host_id"] as? String))
                return nil
            }
            return ComputerList.Machine(id: id, name: (item["name"] as? String) ?? id, host: item["host_id"] as? String, system: item["system"] as? String)
        }
        let leads = self.abilities?.contains("machine_passage") == true
        self.hidesLinked = !leads && !linked.isEmpty
        self.found = found
        if self.connection.target?.through == nil {
            self.catalogue.linked?(self, leads ? linked : [])
        }
    }

    /// Keeps on the computer which projects of others its project is the same
    /// as. `completion` gets the reason when it did not.
    func decide(_ project: String, sameAs choice: String, completion: @escaping (String?) -> Void) {
        if self.isDemo {
            return
        }
        self.requestByType(["action": "update_project", "project_id": project, "patch": ["same_as_choice": choice]], expecting: "project_updated") { data in
            let answer = data as? [String: Any]
            completion(answer?["ok"] as? Bool == true ? nil : answer.flatMap { AppLanguage.reason($0) } ?? "")
        }
    }

    /// Reads what changed in a chat's newest turns and tells Telegram.
    ///
    /// `external`: the computer said that they changed. Otherwise the person
    /// opened the chat, and the computer looks whether its own app, as of an
    /// imported chat, has more.
    func refresh(_ chat: Chat, external: Bool = true) {
        if self.isDemo || chat.total == nil {
            return
        }
        if chat.refreshing {
            chat.refreshAgain = true
            return
        }
        self.ask(chat, external ? ["external_refresh": true] : [:])
    }

    /// Settings can be opened before the first transcript page is available.
    func refreshPermissionTarget(_ chat: Chat) {
        if chat.total != nil {
            self.refresh(chat, external: false)
        } else if self.connected && !self.pendingLoads.values.contains(chat.id) {
            self.ask(chat)
        }
    }

    /// A turn begins with what the person wrote; of a message with files, where
    /// the computer keeps them is still to come (`keep`).
    private func begin(_ chat: Chat, _ side: Side, text: String, files: Int = 0) -> (turn: Int, ids: [Int32], date: Int32) {
        let now = TelegramWorld.now
        let newest = self.catalogue.newest
        let date = newest > now && newest <= now + 120 ? newest + 1 : max(now, chat.updated)
        let before = max(self.top(of: chat, side), self.catalogue.highest(beside: chat, side))
        let turn = chat.total ?? 0
        chat.lastError = nil
        let written = TelegramMarkers.split(files == 0 ? text : "")
        if let live = chat.live {
            chat.changed.insert(live)
        }
        chat.turns[turn] = [Row(id: "", role: "user", kind: "user", content: written.text, date: date, blocks: [], running: false, files: written.files)]
        chat.total = turn + 1
        chat.live = turn
        chat.liveRequest = nil
        chat.updated = max(chat.updated, date)
        var ids = [self.number(chat, side, .row(turn: turn, row: 0), at: date, after: before)]
        for part in 1 ..< max(1, files) {
            ids.append(self.number(chat, side, .part(turn: turn, row: 0, part: part), at: date, after: ids[ids.count - 1]))
        }
        if files == 0 {
            chat[keyPath: side.told][ids[0]] = TelegramRich.mark(text)
        }
        return (turn, ids, date)
    }

    /// Whether a message of this phone is on its way in the chat, those that wait at the computer too.
    private func hasSend(in chat: Chat) -> Bool {
        return self.sends.values.contains(where: { $0.chat === chat })
    }

    /// Whether the computer has not said yet that it has the last message. The
    /// next one goes out after that, so that they stay in order.
    private func hasUnansweredSend(in chat: Chat) -> Bool {
        return self.sends.values.contains(where: { $0.chat === chat && !$0.isKept })
    }

    /// Sends a message of the person's to a chat whose turns are read. The
    /// ids given once the computer has taken it are the ones its row will
    /// have when the chat is read again, one for each file past the first;
    /// nil says the computer did not take it.
    ///
    /// A message with files is not one until the computer has kept them:
    /// where it keeps a file is what Telegram knows the file by.
    /// It goes out at once. While the chat's branch is busy the computer keeps
    /// it (`computerKeeps`), and words go into the turn that runs. `random` is
    /// Telegram's own number of the message, 0 for one without.
    func send(_ chat: Chat, _ side: Side = .forum, text: String, files: [TelegramUpload] = [], random: Int64 = 0, completion: @escaping ((ids: [Int32], date: Int32)?) -> Void) {
        chat.written = true
        self.keepBegun(chat)
        let branch = chat.local ? nil : chat.branch.flatMap { $0.isEmpty ? nil : $0 }
        let target = self.kept.sendTarget(random, in: chat.id) ?? TelegramKept.SendTarget(branch: branch, request: nil)
        let item = QueuedSend(side: side, text: text, files: files, random: random, target: target, completion: completion)
        if chat.queuedSends.isEmpty, self.canSend(in: chat) {
            self.dispatch(chat, item)
        } else {
            self.enqueue(chat, item)
        }
    }

    private func canSend(in chat: Chat) -> Bool {
        return !self.mustWait && !chat.refreshing && !self.hasUnansweredSend(in: chat)
            && (self.keepsMessages(in: chat) || !chat.runActive && chat.live == nil)
    }

    private func enqueue(_ chat: Chat, _ item: QueuedSend) {
        var item = item
        if item.random != 0, item.target.isKept != true {
            item.since = self.kept.waits(item.random, since: TelegramWorld.now)
        } else if item.random == 0 {
            item.since = TelegramWorld.now
        }
        let isRepeated = !chat.local && (self.mustWait || self.repeatsSends(chat))
        self.kept.remember(isRepeated ? item.target : nil, for: item.random, in: chat.id)
        chat.queuedSends.append(item)
        if item.since != 0 {
            self.endWaiting(in: chat, at: item.since)
        }
        self.catalogue.remark()
        TelegramServerLog.write("queued send \(chat.id.suffix(6)) queue=\(chat.queuedSends.count) connected=\(self.connected)")
    }

    // MARK: Messages the computer keeps

    /// The computer has a message on its list of waiting messages and starts it
    /// itself. Telegram shows it as on its way until its row is in the chat.
    private func computerKeeps(_ request: SendID, in session: String, _ message: Wire.WaitingMessage?) {
        guard var send = self.sends.removeValue(forKey: request) else {
            return
        }
        let chat = send.chat
        if !chat.local && send.frame.projectId != nil {
            self.kept.took(chat.id)
        }
        self.adopt(chat, as: session)
        let id = SendID(chat: chat.id, request: request.request)
        (send.isKept, send.transmission, send.attempts) = (true, nil, 0)
        self.sends[id] = send
        var target = send.target
        target.isKept = true
        self.kept.remember(target, for: send.random, in: chat.id)
        if let message, message.state == "held" {
            self.held(id, message)
        } else if !chat.waiting.contains(where: { $0.id == id.request }) {
            // It may have started since.
            self.lookFor(id)
        }
        self.drainQueuedSend(for: chat)
    }

    /// Takes the list of a chat's waiting messages, whoever sent them.
    private func take(waiting list: Wire.WaitingMessages, of chat: Chat) {
        guard let messages = list.messages, let revision = list.revision, revision >= chat.waitingRevision else {
            return
        }
        chat.waitingRevision = revision
        chat.waiting = messages.filter { $0.id != nil }
        for request in self.sends.filter({ $0.value.chat === chat }).keys {
            let message = chat.waiting.first(where: { $0.id == request.request })
            if message == nil {
                if self.sends[request]?.isKept == true {
                    self.lookFor(request)
                }
            } else if self.sends[request]?.isKept == false {
                self.computerKeeps(request, in: chat.id, message)
            } else if let message, message.state == "held" {
                self.held(request, message)
            }
        }
        self.catalogue.waitingChanged?(chat)
    }

    /// The computer does not start it before the person says so: Telegram marks
    /// it as not sent, and sending it again starts it.
    private func held(_ request: SendID, _ message: Wire.WaitingMessage) {
        guard let send = self.sends[request], !send.isStarting else {
            return
        }
        if send.isAgain {
            self.sends[request]?.isAgain = false
            self.sends[request]?.isStarting = true
            self.change(waiting: request.request, of: send.chat, to: "start") { [weak self] _ in
                self?.sends[request]?.isStarting = false
            }
            return
        }
        self.sends[request] = nil
        self.failedRequests[Self.content(of: send.chat, text: send.text, files: send.files)] = (send.target, true)
        self.settleFiles(of: send)
        send.completion(nil)
        if let note = message.note, !note.isEmpty {
            self.tellNotSent(code: message.code ?? "", detail: note)
        }
    }

    /// The message that waits for the person with these words, as after the app
    /// was closed: sending them again starts it.
    private func heldMessage(like item: QueuedSend, in chat: Chat) -> Wire.WaitingMessage? {
        return chat.waiting.first { message in
            guard message.state == "held", message.files?.map({ $0.name ?? "" }) ?? [] == item.files.map(\.name) else {
                return false
            }
            return TelegramMarkers.split(message.text ?? "").text == item.text.trimmingCharacters(in: .whitespacesAndNewlines)
        }
    }

    /// A message that is not on the list any more has started, or was withdrawn
    /// on another device. The first shows in the chat; the answer to a repeat
    /// under its id tells which it is where the chat does not.
    private func lookFor(_ request: SendID) {
        guard let chat = self.sends[request]?.chat else {
            return
        }
        if chat.transcript.revision == nil {
            self.refresh(chat)
        }
        self.queue.asyncAfter(deadline: .now() + Self.startTime) { [weak self] in
            guard let self, let send = self.sends[request], send.isKept, send.transmission == nil, send.commandAnswer == nil,
                  self.keepsMessages(in: send.chat), !send.chat.waiting.contains(where: { $0.id == request.request }) else {
                return
            }
            self.transmit(request)
        }
    }

    /// The row of a message in the chat, by the id it was sent under.
    private func row(of request: String, in chat: Chat) -> TelegramTranscript.Row? {
        return chat.transcript.turns.reversed().lazy.flatMap(\.rows).first(where: { $0.role == "user" && $0.fields["clientRequestId"] as? String == request })
    }

    /// Ends the sends whose messages are rows of the chat by now.
    private func settle(_ chat: Chat) {
        for (request, send) in self.sends where send.chat === chat && !chat.local {
            guard let row = self.row(of: request.request, in: chat) else {
                continue
            }
            self.sends[request] = nil
            self.kept.answered(request.request, in: request.chat)
            let finish = { [weak self] in
                guard let self else {
                    return
                }
                send.completion(self.numbers(of: row, in: chat, send.side) ?? ([], TelegramWorld.now))
                self.queue.async { [weak self] in
                    self?.drainQueuedSend(for: chat)
                }
            }
            if send.files.isEmpty {
                finish()
                continue
            }
            chat.filing += 1
            self.keep(send, written: TelegramMarkers.split(row.content.value)) { [weak self] in
                finish()
                chat.filing -= 1
                self?.touch(chat)
            }
        }
    }

    private func numbers(of row: TelegramTranscript.Row, in chat: Chat, _ side: Side) -> (ids: [Int32], date: Int32)? {
        let entries = self.messages(of: chat, side).filter { $0.row?.id == row.id }
        return entries.isEmpty ? nil : (entries.map(\.id), Int32((row.fields["timestamp"] as? Double) ?? Double(TelegramWorld.now)))
    }

    /// The message was withdrawn on another device: it leaves the chat.
    private func discard(_ request: SendID) {
        guard let send = self.sends.removeValue(forKey: request) else {
            return
        }
        self.kept.answered(request.request, in: request.chat)
        self.settleFiles(of: send)
        send.completion(([], TelegramWorld.now))
        self.drainQueuedSend(for: send.chat)
    }

    private func discardKept(in chat: Chat) {
        self.sends.filter { $0.value.chat === chat && $0.value.isKept }.keys.forEach(self.discard)
    }

    private func settleFiles(of send: Send) {
        for sent in send.files {
            self.files.settle(sent.facts, session: send.chat.id)
        }
    }

    /// An earlier version of the app sent the message into the turn that ran,
    /// and was ended before it had the answer.
    private func takeBack(_ command: String, of chat: Chat, _ item: QueuedSend) {
        self.connection.http("/api/execution/command/\(command)/withdraw?conversation_session_id=\(chat.id)", method: "POST") { [weak self] value in
            guard let self else {
                return
            }
            let answer = value as? [String: Any]
            let status = (answer?["command"] as? [String: Any])?["status"] as? String
            var item = item
            guard status != nil || answer?["error"] as? String == "not_found" else {
                self.enqueue(chat, item)
                self.queue.asyncAfter(deadline: .now() + 5) { [weak self] in
                    self?.drainQueuedSend(for: chat)
                }
                return
            }
            item.target = TelegramKept.SendTarget(branch: item.target.branch, request: nil)
            guard let status, ["accepted", "applying", "applied"].contains(status) else {
                self.dispatch(chat, item)
                return
            }
            // It is in that turn, whose row has the command's id. It is not repeated: the computer knows no message by it.
            let request = SendID(chat: chat.id, request: command)
            self.sends[request] = Send(chat: chat, side: item.side, text: item.text, files: item.files, random: item.random,
                                       frame: Wire.ChatCommand(text: item.text, sessionId: chat.id), target: item.target, completion: item.completion, repeated: true, isKept: true, transmission: command)
            self.settle(chat)
            self.refresh(chat)
            self.queue.asyncAfter(deadline: .now() + 5) { [weak self] in
                self?.refuse(request, code: "unconfirmed")
            }
        }
    }

    /// Nothing can be sent to the computer now.
    private var mustWait: Bool {
        return self.isDemo ? self.isAsleep : self.capabilities == nil
    }

    /// A message that has waited for as long as it may is marked as not sent,
    /// also while the computer stays away.
    private func endWaiting(in chat: Chat, at since: Int32) {
        let end = Date(timeIntervalSince1970: Double(since) + Self.waitLimit)
        self.queue.asyncAfter(wallDeadline: .now() + max(0, end.timeIntervalSinceNow)) { [weak self, weak chat] in
            if let self, let chat {
                self.failOverdue(in: chat)
            }
        }
    }

    private func isOverdue(_ item: QueuedSend) -> Bool {
        return item.since != 0 && Date().timeIntervalSince1970 >= Double(item.since) + Self.waitLimit
    }

    private func failOverdue(in chat: Chat) {
        let overdue = chat.queuedSends.filter(self.isOverdue)
        guard !overdue.isEmpty else {
            return
        }
        chat.queuedSends.removeAll(where: self.isOverdue)
        self.catalogue.remark()
        for item in overdue {
            self.kept.waited(item.random)
            self.kept.remember(nil, for: item.random, in: chat.id)
            item.completion(nil)
        }
        self.tellNotSent(code: "waited_too_long", detail: "")
    }

    /// The person deleted a message that Telegram knows by `random`, while it
    /// waits. One that is on its way is the computer's to answer.
    func withdraw(_ random: Int64) {
        if random != 0, let (request, send) = self.sends.first(where: { $0.value.random == random }) {
            guard send.isKept || self.keepsMessages(in: send.chat) && !send.chat.local else {
                return
            }
            // Too late for one that has started: it is a message of the chat then.
            self.sends[request] = nil
            self.settleFiles(of: send)
            self.kept.remember(nil, for: random, in: send.chat.id)
            self.send(Wire.WaitingMessageCommand(sessionId: send.chat.id, id: request.request, requestId: UUID().uuidString.lowercased(), do: "withdraw").json)
            self.drainQueuedSend(for: send.chat)
            return
        }
        for chat in self.chats.values {
            guard let at = chat.queuedSends.firstIndex(where: { $0.random == random }) else {
                continue
            }
            chat.queuedSends.remove(at: at)
            self.catalogue.remark()
            self.kept.waited(random)
            self.kept.remember(nil, for: random, in: chat.id)
            if chat.local, chat.queuedSends.isEmpty, chat.begunBy == random {
                // It was all there was of the chat it began.
                self.delete(chat)
            }
            return
        }
    }

    /// How many messages wait for the computer.
    var waitingMessages: Int {
        return self.chats.values.reduce(0) { $0 + $1.queuedSends.count }
    }

    private func dispatch(_ chat: Chat, _ item: QueuedSend) {
        if let command = item.target.steer {
            self.takeBack(command, of: chat, item)
            return
        }
        let (text, files, random, target) = (item.text, item.files, item.random, item.target)
        let repeatable = self.repeatsSends(chat)
        if target.request != nil && !repeatable {
            // A different Worker cannot safely answer for the previous one.
            item.completion(nil)
            self.tellNotSent(code: "unconfirmed", detail: "")
            self.drainQueuedSend(for: chat)
            return
        }
        if !chat.runActive {
            chat.stopWanted = false
        }
        // The same message again after it was marked as not sent keeps its id,
        // and so does one Telegram sends again because the app was ended first.
        let failed = self.failedRequests.isEmpty ? nil : self.failedRequests.removeValue(forKey: Self.content(of: chat, text: text, files: files))
        var known = random == 0 ? nil : "ios-" + String(UInt64(bitPattern: random), radix: 16)
        if let given = known, self.spentRequests.contains(SendID(chat: chat.id, request: given)) {
            known = nil
        }
        var branch = target.branch
        var opening = target.opening
        let held = target.request == nil ? self.heldMessage(like: item, in: chat) : nil
        if let original = target.request {
            known = original
        } else if let held {
            known = held.id
            branch = held.branchId
        } else if let failed, failed.target.branch == nil || branch == nil || failed.target.branch == branch {
            known = failed.target.request
            branch = failed.target.branch
            opening = failed.target.opening
        }
        let request = (repeatable ? known : nil) ?? UUID().uuidString.lowercased()
        var frame = Wire.ChatCommand(text: text, sessionId: chat.id, clientRequestId: request, permissionMode: "inherit")
        // A listed chat can still have a pending first message. Replay its
        // original settings without applying them to the listed chat.
        if opening == nil && chat.local {
            opening = .init(project: chat.project, agent: chat.agent, choices: chat.choices)
        } else if opening == nil && repeatable && target.request == nil && chat.begunBy == random {
            // Older clients kept only the draft with its Telegram number.
            opening = self.kept.opening(in: chat.id, for: random)
        }
        if let opening {
            frame.projectId = opening.project
            if !opening.agent.isEmpty {
                frame.agentId = opening.agent
            }
            Self.add(opening.choices, to: &frame)
        } else if repeatable {
            frame.expectedBranchId = branch
        }
        if self.keepsMessages(in: chat) {
            frame.wait = true
            if files.isEmpty && !text.hasPrefix("/") && !chat.stopWanted {
                frame.now = true
            }
        }
        for file in files {
            self.files.expect(file.facts, session: chat.id)
        }
        if self.isDemo {
            let begun = self.begin(chat, item.side, text: text, files: files.count)
            chat.runActive = true
            self.demoSend(chat, item.side, text: text, files: files, ids: begun.ids, date: begun.date, completion: item.completion)
            return
        }
        let sent = TelegramKept.SendTarget(branch: frame.expectedBranchId, request: repeatable ? request : nil, opening: opening, isKept: target.isKept)
        self.kept.remember(repeatable ? sent : nil, for: random, in: chat.id)
        let id = SendID(chat: chat.id, request: request)
        let isAgain = target.request == nil && (held != nil || request == failed?.target.request)
        self.sends[id] = Send(chat: chat, side: item.side, text: text, files: files, random: random, frame: frame, target: sent, completion: item.completion, isAgain: isAgain, repeated: target.request != nil || (isAgain && failed?.mayRun == true))
        // Its row may be here: the app was ended before Telegram had the answer.
        self.settle(chat)
        guard self.sends[id] != nil else {
            return
        }
        if let held {
            self.computerKeeps(id, in: chat.id, held)
            return
        }
        // The computer answers a message it has with what it took or why
        // not, in its own time: a chat's first file is one it sets a folder
        // up for. Until then the message is on its way, as Telegram shows
        // it, whatever becomes of the connection (`capabilitiesRead`).
        self.transmit(id)
    }

    private func transmit(_ request: SendID) {
        guard let send = self.sends[request] else {
            return
        }
        let transmission = UUID().uuidString.lowercased()
        self.sends[request]?.attempts += 1
        self.sends[request]?.repeated = send.repeated || send.interrupted || send.isKept || send.transmission != nil
        self.sends[request]?.transmission = transmission
        var frame = send.frame
        frame.requestId = transmission
        frame.client = Wire.ClientIdentity(name: "ios")
        if !send.files.isEmpty {
            // Images go as image attachments; voice notes and audio files carry explicit audio metadata; other files stay documents.
            frame.attachments = send.files.map { file in
                let shown = ["image/jpeg", "image/png", "image/webp", "image/gif"].contains(file.facts.type)
                let fileKind = file.facts.kind(named: file.name)
                let isVoice = fileKind == .voice
                let isAudio = isVoice || file.facts.type.hasPrefix("audio/")
                let wireType = shown ? "image" : (isAudio ? "audio" : "document")
                let durationMs = isAudio ? file.facts.seconds.map { Int($0) * 1000 } : nil
                return Wire.Attachment(
                    data: file.data.base64EncodedString(),
                    type: wireType,
                    mediaType: file.facts.type,
                    filename: file.name,
                    voice: isAudio ? isVoice : nil,
                    durationMs: durationMs
                )
            }
        }
        self.send(frame.json)
    }

    /// Unless the computer answers it, or the connection ends, before then.
    private func transmitAgain(_ request: SendID, after seconds: Double) {
        guard let transmission = self.sends[request]?.transmission else {
            return
        }
        self.queue.asyncAfter(deadline: .now() + seconds) { [weak self] in
            guard let self, self.sends[request]?.transmission == transmission else {
                return
            }
            self.transmit(request)
        }
    }

    /// The message a receipt names, while it waits for one.
    private func sendNamed(by data: [String: Any]) -> SendID? {
        guard let request = data["client_request_id"] as? String, let session = data["session_id"] as? String else {
            return nil
        }
        let id = SendID(chat: session, request: request)
        if self.sends[id] != nil {
            return id
        }
        // A chat begun on the phone may get an id of the computer's.
        return self.chats[session] != nil ? nil : self.sends.first { $0.key.request == request && $0.value.chat.local }?.key
    }

    /// An error that says a message was not taken, or not what became of it.
    /// The rule of `openprogram/interfaces/send_refusal.py`: it counts for the
    /// one transmission it names by action, chat and `request_id`. An error
    /// that lacks or contradicts one of them ends no message.
    private func notTaken(_ type: String, _ envelope: [String: Any]) {
        let fields: [String: Any]
        let code: String
        if type == "error" {
            let refusal = Wire.AccessRefusal(json: envelope)
            guard envelope["data"] == nil, refusal.error == "forbidden" else {
                return
            }
            fields = envelope
            code = "forbidden"
        } else {
            fields = (envelope["data"] as? [String: Any]) ?? [:]
            code = (fields["code"] as? String) ?? ""
        }
        guard fields["action"] as? String == "chat", let session = fields["session_id"] as? String, let transmission = fields["request_id"] as? String,
              let request = self.sends.first(where: { $0.key.chat == session && $0.value.transmission == transmission })?.key,
              fields["client_request_id"] == nil || fields["client_request_id"] as? String == request.request else {
            return
        }
        if Wire.sendRefusals[code] != nil, self.sends[request]?.repeated == false {
            // The computer's own words name rights and chats: they are not shown.
            self.refuse(request, code: code)
        } else if let send = self.sends[request], self.repeatsSends(send.chat), send.attempts < Self.attemptLimit {
            // Its turn may be running. Under its id it does not run twice, and
            // the answer to it tells.
            self.transmitAgain(request, after: 1)
        } else {
            self.refuse(request, code: "unconfirmed")
        }
    }

    /// Files by their bytes: Telegram may name the same file anew.
    private static func content(of chat: Chat, text: String, files: [TelegramUpload]) -> SentContent {
        return SentContent(chat: chat.id, text: text, files: files.map { Data(SHA256.hash(data: $0.data)) })
    }

    /// The computer has the message, in the chat it calls `session`. `stored`
    /// is its text as kept there; nil when the answer does not give it. `read`
    /// is the first read of a chat the computer sends the changes of from now on.
    private func take(_ request: SendID, session: String, stored: String?, read: [String: Any]? = nil, msgId: String? = nil, audioAttachments: [[String: Any]]? = nil) {
        guard let send = self.sends.removeValue(forKey: request) else {
            return
        }
        let chat = send.chat
        self.kept.answered(request.request, in: request.chat)
        let wasLocal = chat.local
        if !wasLocal && send.frame.projectId != nil {
            self.kept.took(chat.id)
        }
        self.adopt(chat, as: session)
        let begun = self.begin(chat, send.side, text: send.text, files: send.files.count)
        chat.liveRequest = request.request
        chat.runActive = chat.runActive || !send.isKept
        chat.filing += send.files.isEmpty ? 0 : 1
        let parsedAudio = (audioAttachments ?? []).compactMap(AudioAttachment.init)
        if !parsedAudio.isEmpty {
            for att in parsedAudio {
                let held = chat.liveAudioAttachments[att.attachmentId]
                if Self.shouldReplaceAudio(held, with: att) {
                    chat.liveAudioAttachments[att.attachmentId] = att
                }
            }
            if chat.turns[begun.turn]?.isEmpty == false {
                if let msgId, !msgId.isEmpty {
                    chat.turns[begun.turn]?[0].id = msgId
                }
                chat.turns[begun.turn]?[0].audioAttachments = parsedAudio.map { chat.liveAudioAttachments[$0.attachmentId] ?? $0 }
            }
        } else if let msgId, !msgId.isEmpty, chat.turns[begun.turn]?.isEmpty == false {
            chat.turns[begun.turn]?[0].id = msgId
        }
        let finish = { [weak self] in
            guard let self else {
                return
            }
            send.completion(self.row(of: request.request, in: chat).flatMap { self.numbers(of: $0, in: chat, send.side) } ?? (begun.ids, begun.date))
            chat.filing -= send.files.isEmpty ? 0 : 1
            self.touch(chat)
            if wasLocal || send.isKept || chat.transcript.revision == nil {
                // Its settings are not in the answer, or its turns are not.
                self.refresh(chat)
            } else if !chat.opened {
                self.leave(chat)
            }
        }
        if let read {
            _ = self.taken(chat, read: read)
        }
        if send.files.isEmpty {
            finish()
        } else if let stored {
            self.keep(send, at: begun.turn, written: TelegramMarkers.split(stored), completion: finish)
        } else {
            self.readStored(send, at: begun.turn, completion: finish)
        }
    }

    /// Reads where the computer keeps the files of a message it took earlier:
    /// the answer to a repeated send says only that it has it.
    private func readStored(_ send: Send, at turn: Int, completion: @escaping () -> Void) {
        self.request(["action": "load_session", "session_id": send.chat.id, "history_version": 3, "fields": [String]()]) { [weak self] _, data in
            let read = TelegramTranscript()
            _ = read.take(read: data)
            let words = send.text.trimmingCharacters(in: .whitespacesAndNewlines)
            let found = read.turns.flatMap(\.rows).filter { $0.role == "user" }.map { TelegramMarkers.split($0.content.value) }
                .last(where: { $0.files.count == send.files.count && $0.text == words })
            // With no such row the files are given by name until the chat is read.
            self?.keep(send, at: turn, written: found ?? (send.text, send.files.map { TelegramFile(name: $0.name, path: "") }), completion: completion)
        }
    }

    /// The computer answered that it will not start the message now.
    private func declined(_ request: SendID, code: String, detail: String, retryAfter: Double) {
        guard let send = self.sends[request] else {
            return
        }
        switch code {
        case "request_admitted" where send.isKept:
            // It has started: its row is in the chat, or in the turn it went into.
            self.refresh(send.chat)
            self.queue.asyncAfter(deadline: .now() + Self.startTime) { [weak self] in
                if self?.sends[request]?.transmission != nil {
                    self?.take(request, session: send.chat.id, stored: nil)
                }
            }
        case "request_admitted":
            // It took the message on an earlier attempt.
            self.take(request, session: send.chat.id, stored: nil)
        case "request_withdrawn" where send.isAgain:
            // The person sends it once more: it is another message.
            self.sends[request] = nil
            self.spentRequests.insert(request)
            self.settleFiles(of: send)
            self.queueAgain(send, TelegramKept.SendTarget(branch: send.target.branch, request: nil, opening: send.target.opening))
            self.drainQueuedSend(for: send.chat)
        case "request_withdrawn":
            self.discard(request)
        case "request_pending":
            // It has the message and is still at it: asking again is no attempt.
            self.sends[request]?.attempts -= 1
            self.transmitAgain(request, after: retryAfter)
        case "run_active" where self.keepsMessages(in: send.chat):
            // The chat's first message is still being taken in.
            self.sends[request]?.attempts -= 1
            self.transmitAgain(request, after: 2)
        case "run_active":
            self.sends[request] = nil
            self.settleFiles(of: send)
            send.chat.runActive = true
            self.queueAgain(send, send.target)
            // The end of the turn is told. It is asked for as well: the computer may have been busy with something it tells no end of.
            self.queue.asyncAfter(deadline: .now() + 2) { [weak self] in
                if let self, self.connected, send.chat.runActive, !send.chat.queuedSends.isEmpty {
                    self.askRunState(send.chat)
                }
            }
        default:
            self.refuse(request, code: code, detail: detail)
        }
    }

    /// The message goes out again before those written after it.
    private func queueAgain(_ send: Send, _ target: TelegramKept.SendTarget) {
        send.chat.queuedSends.insert(QueuedSend(side: send.side, text: send.text, files: send.files, random: send.random, target: target, completion: send.completion), at: 0)
        self.catalogue.remark()
        TelegramServerLog.write("queued again \(send.chat.id.suffix(6)) queue=\(send.chat.queuedSends.count)")
    }

    /// A command the computer carried out itself: no turn runs and none is
    /// kept, so its answer stands until the chat is read again.
    private func ranCommand(_ request: SendID) {
        guard let send = self.sends[request], let answer = send.commandAnswer else {
            return
        }
        self.sends[request] = nil
        self.kept.answered(request.request, in: request.chat)
        let chat = send.chat
        let begun = self.begin(chat, send.side, text: send.text)
        chat.live = nil
        self.settleFiles(of: send)
        send.completion((begun.ids, begun.date))
        chat.turns[begun.turn]?.append(Row(id: "command_" + request.request, role: "assistant", kind: "assistant", content: answer, date: TelegramWorld.now, blocks: [], running: false))
        self.catalogue.touched?(chat)
        self.drainQueuedSend(for: chat)
    }

    /// The computer kept a message's files: its text as stored names where,
    /// in the order they were sent, so what the phone knows of each file is
    /// known of the computer's.
    private func keep(_ send: Send, at turn: Int? = nil, written: (text: String, files: [TelegramFile]), completion: @escaping () -> Void) {
        let chat = send.chat
        if let turn, chat.live == turn, chat.turns[turn]?.isEmpty == false {
            chat.turns[turn]?[0].content = written.text
            chat.turns[turn]?[0].files = written.files
        }
        if written.files.count == send.files.count {
            for (file, sent) in zip(written.files, send.files) where !file.path.isEmpty {
                self.files.know(file.path, sent.facts)
            }
        }
        self.settleFiles(of: send)
        self.files.learn(written.files.filter { !$0.path.isEmpty }, session: chat.id, connection: self.connection, completion: completion)
    }

    /// A message the computer did not take, or may not have: the
    /// person is told why. Not told with no `code`.
    private func refuse(_ request: SendID, code: String?, detail: String = "") {
        guard let send = self.sends.removeValue(forKey: request) else {
            return
        }
        TelegramServerLog.write("not sent \(send.chat.id) req \(request.request.prefix(8)) \(code ?? "")")
        let chat = send.chat
        if let code {
            if code == "send_not_saved" || code == "request_conflict" {
                // Nothing will ever run under this id.
                self.spentRequests.insert(request)
                self.kept.answered(request.request, in: request.chat)
            } else {
                self.failedRequests[Self.content(of: chat, text: send.text, files: send.files)] = (send.target, send.repeated || Self.openEnds.contains(code))
            }
        }
        self.settleFiles(of: send)
        send.completion(nil)
        if let code {
            self.tellNotSent(code: code, detail: detail)
        }
        if (send.interrupted || code == "branch_config_conflict") && self.connected && !chat.local {
            // Turns missed while the message held the chat, or the message itself.
            self.refresh(chat)
        }
        if code != "worker_stopping" {
            // It would refuse the next one as well: that one waits for the next connection.
            self.drainQueuedSend(for: chat)
        }
    }

    /// Telegram marks a message as not sent without a reason: the reason is
    /// shown as the alert a datacenter can have it show.
    private func tellNotSent(code: String, detail: String) {
        let text = self.reasonNotSent(code: code, detail: detail)
        self.catalogue.changed?(.updates(.init(updates: [.updateServiceNotification(.init(flags: bits(0), inboxDate: nil, type: "MESSAGE_NOT_SENT", message: text, media: .messageMediaEmpty, entities: []))], users: [], chats: [], date: TelegramWorld.now, seq: 0)))
    }

    func reasonNotSent(code: String, detail: String) -> String {
        let zh = AppLanguage.isChinese
        if let refusal = Wire.sendRefusals[code] {
            return zh ? refusal.messageZh : refusal.message
        }
        let reason: String
        switch code {
        case "unconfirmed":
            return zh ? "电脑可能已经收到这条消息，但尚未确认。请先核对会话再重发。" : "The computer may have received the message without confirming it. Check the conversation before resending."
        case "connection_lost":
            return zh ? "确认前连接已断开。电脑可能已经收到这条消息，请先核对会话再重发。" : "The connection was lost before confirmation. The computer may have received the message. Check the conversation before resending."
        case "computer_changed":
            return zh ? "确认前这台电脑已从手机移除。电脑可能已经收到这条消息。" : "The computer was removed before confirmation. It may have received the message."
        case "branch_config_conflict":
            reason = zh ? "原分支已切换或删除。请重新加载会话，确认分支后再发送。" : "The original branch changed or was deleted. Reload the conversation and check the branch before sending again."
        case "waited_too_long":
            reason = zh ? "\(self.computer.displayName) 已有 24 小时没有连接。可以重新发送。" : "\(self.computer.displayName) was not connected for 24 hours. You can send it again."
        case "attachment_refused" where zh:
            reason = "电脑没有收下附件（\(detail)）。"
        case "send_not_saved":
            reason = zh ? "电脑没有保存它，请重新发送。" : "The computer did not save it. Send it again."
        case "chat_gone":
            reason = zh ? "这个对话已在别处归档或删除。" : "The conversation was archived or deleted elsewhere."
        case "session_deleted":
            reason = zh ? "这个对话已被删除。" : "The conversation was deleted."
        case "disk_full":
            reason = zh ? "电脑的磁盘已满。请先在电脑上释放空间，然后重新发送。" : "The disk of the computer is full. Free some space on it, then send it again."
        default:
            reason = !detail.isEmpty ? detail : (zh ? "电脑拒绝了这条消息（\(code)）。" : "The computer refused it (\(code)).")
        }
        return (zh ? "消息未发送：" : "Message not sent. ") + reason
    }

    /// Sends the next message that waits on the phone, where one can go out.
    func drainQueuedSend(for chat: Chat) {
        guard self.chats[chat.id] === chat, !chat.queuedSends.isEmpty, self.canSend(in: chat) else {
            return
        }
        self.failOverdue(in: chat)
        guard !chat.queuedSends.isEmpty else {
            return
        }
        let next = chat.queuedSends.removeFirst()
        self.catalogue.remark()
        self.kept.waited(next.random)
        self.dispatch(chat, next)
    }

    private func drainAllQueuedSends() {
        for chat in Array(self.chats.values) {
            self.drainQueuedSend(for: chat)
        }
    }

    private func failQueuedSends(for chat: Chat, code: String? = nil) {
        let pending = chat.queuedSends
        guard !pending.isEmpty else {
            return
        }
        chat.queuedSends = []
        for item in pending {
            self.kept.waited(item.random)
            self.kept.remember(nil, for: item.random, in: chat.id)
            item.completion(nil)
        }
        if let code {
            self.tellNotSent(code: code, detail: "")
        }
    }

    /// A chat begun on the phone: the computer has it once its first message is sent.
    /// `message` is Telegram's number of the message it is begun by, if any.
    func create(in project: Project, title: String, agent: Agent? = nil, untitled: Bool = false, message: Int64 = 0) -> Chat {
        let now = TelegramWorld.now
        let chat = Chat(world: self, id: "local_" + UUID().uuidString.lowercased(), title: title, preview: "", updated: now, created: now, pinned: false, unread: false, agent: agent?.id ?? "", project: project.id)
        chat.untitled = untitled
        chat.begunBy = message
        self.place(begun: chat, in: project.channel)
        self.chats[chat.id] = chat
        self.keepBegun(chat)
        self.catalogue.remark()
        return chat
    }

    /// A chat the computer does not have yet is there after the app was
    /// closed, once something is in it, or the person named it or chose how it runs.
    func keepBegun(_ chat: Chat) {
        guard chat.local, chat.written || !chat.untitled || !chat.choices.isEmpty else {
            return
        }
        self.kept.begin(TelegramKept.Begun(id: chat.id, title: chat.title, project: chat.project, agent: chat.agent, created: chat.created, untitled: chat.untitled, message: chat.begunBy, choices: chat.choices))
    }

    /// The computer took a chat begun on the phone: it goes by the computer's
    /// id, in the project and under the title it was begun with.
    private func adopt(_ chat: Chat, as session: String) {
        guard chat.local else {
            return
        }
        chat.local = false
        chat.projectBindPending = true
        self.kept.took(chat.id)
        if session != chat.id {
            self.chats[chat.id] = nil
            for space in [chat.channel, TelegramIdentity.account] {
                self.identity.rename(in: space, chat: TelegramIdentity.name(self.computer.id, chat.id), to: TelegramIdentity.name(self.computer.id, session))
            }
            chat.id = session
            self.chats[session] = chat
        }
        // Its row comes when the computer lists it.
        chat.listing = ""
        self.send(["action": "set_session_project", "session_id": session, "project_id": chat.project])
        if !chat.title.isEmpty && !chat.untitled {
            self.change(chat, .title, title: chat.title)
        }
        self.chooseRest(of: chat)
    }

    func rename(_ chat: Chat, title: String) {
        // As the computer keeps it.
        chat.title = title.trimmingCharacters(in: .whitespacesAndNewlines)
        self.keepBegun(chat)
        self.change(chat, .title, title: chat.title)
    }

    func pin(_ chat: Chat, _ pinned: Bool) {
        chat.pinned = pinned
        self.change(chat, .pinned, pinned: pinned)
    }

    func delete(_ chat: Chat) {
        self.remove(chat, .deleted)
    }

    /// The chat leaves the phone, and is in the computer's archive (`archived`).
    func archive(_ chat: Chat) {
        let zh = AppLanguage.isChinese
        guard !self.isDemo, !chat.local else {
            self.catalogue.tell(self.isDemo ? (zh ? "演示模式下不能归档对话。" : "Chats cannot be archived in demo mode.")
                : (zh ? "电脑还没有这个对话，请稍后再归档。" : "The computer does not have this chat yet. Archive it later."))
            return
        }
        // They would leave the phone with the chat, unsent.
        guard chat.queuedSends.isEmpty, !self.hasUnansweredSend(in: chat) else {
            self.catalogue.tell(zh ? "这个对话还有没发出的消息，请等它们发出后再归档。" : "Messages of this chat have not been sent yet. Archive it once they are.")
            return
        }
        self.remove(chat, .archived)
    }

    private func remove(_ chat: Chat, _ kind: TelegramKept.Change.Kind) {
        self.failQueuedSends(for: chat)
        self.discardKept(in: chat)
        chat.runActive = false
        // Sent again on the next connection, it would begin the chat anew.
        for request in self.sends.filter({ $0.value.chat === chat }).keys {
            self.refuse(request, code: nil)
        }
        self.chats[chat.id] = nil
        // In the archive it has what was changed of it before.
        let others = kind == .archived ? self.kept.changes.filter { $0.chat == chat.id } : []
        self.kept.forget(chat.id)
        others.forEach(self.kept.keep)
        self.catalogue.gone?(chat)
        self.change(chat, kind)
    }

    // MARK: Changes the computer has not confirmed

    /// Keeps what the person changed until the computer answers. It is sent
    /// now, or once the computer is connected and has said what it holds.
    private func change(_ chat: Chat, _ kind: TelegramKept.Change.Kind, title: String? = nil, pinned: Bool? = nil) {
        guard !self.isDemo, !chat.local else {
            return
        }
        let change = TelegramKept.Change(id: UUID().uuidString.lowercased(), chat: chat.id, kind: kind, title: title, pinned: pinned)
        self.kept.keep(change)
        if self.takesChanges {
            self.send(change)
        }
    }

    private var takesChanges: Bool {
        return self.connected && self.sessionsRead && self.capabilities != nil
    }

    /// Sends what an earlier connection left without an answer, but not what
    /// the computer's list shows as made already.
    private func sendChanges() {
        guard self.takesChanges, let rows = self.rawSessions else {
            return
        }
        for change in self.kept.changes where !self.sentChanges.contains(change.id) {
            let row = rows[change.chat]
            let isMade: Bool
            switch change.kind {
            case .title:
                isMade = row?["title"] as? String == change.title
            case .pinned:
                isMade = (row?["pinned"] as? Bool ?? false) == change.pinned
            case .deleted, .archived:
                isMade = row == nil
            }
            if isMade || row == nil && self.chats[change.chat]?.listing == nil {
                self.kept.settled(change)
            } else {
                self.send(change)
            }
        }
    }

    private func send(_ change: TelegramKept.Change) {
        self.sentChanges.insert(change.id)
        var frame: [String: Any] = ["session_id": change.chat, "request_id": change.id]
        switch change.kind {
        case .title:
            frame["action"] = "rename_session"
            frame["title"] = change.title ?? ""
        case .pinned:
            frame["action"] = "update_session_flags"
            frame["pinned"] = change.pinned ?? false
        case .deleted:
            frame["action"] = "delete_session"
        case .archived:
            frame["action"] = "update_session_flags"
            frame["archived"] = true
        }
        self.send(frame)
    }

    /// A change that still stands over what the computer's row says. A row
    /// that says the same after it was sent is the computer's answer, the
    /// only one an older Worker gives for a flag.
    private func pending(_ kind: TelegramKept.Change.Kind, of chat: String, isMade: (TelegramKept.Change) -> Bool) -> TelegramKept.Change? {
        guard let change = self.kept.change(kind, of: chat) else {
            return nil
        }
        if self.sentChanges.contains(change.id), isMade(change) {
            self.kept.settled(change)
            return nil
        }
        return change
    }

    private func settle(_ kind: TelegramKept.Change.Kind, of chat: String) {
        if let change = self.kept.change(kind, of: chat) {
            self.kept.settled(change)
        }
    }

    /// The computer's answer to a change.
    private func answered(_ data: [String: Any]) {
        guard let chat = data["session_id"] as? String, let request = data["request_id"] as? String else {
            return
        }
        if data["status"] as? String == "failed" {
            self.notChanged(data, code: data["code"] as? String)
            return
        }
        guard let change = self.kept.changes.first(where: { $0.id == request }) else {
            // It was changed again since: that one is on its way.
            return
        }
        self.kept.settled(change)
        switch change.kind {
        case .title:
            if let title = data["title"] as? String {
                self.rawSessions?[chat]?["title"] = title
            }
            self.apply([chat])
        case .pinned:
            if let pinned = (data["flags"] as? [String: Any])?["pinned"] as? Bool {
                self.rawSessions?[chat]?["pinned"] = pinned
            }
            self.apply([chat])
        case .deleted, .archived:
            self.rawSessions?[chat] = nil
        }
        self.keepLists()
    }

    /// The computer refused a change: what it holds is shown again, and why.
    private func notChanged(_ data: [String: Any]?, code: String?) {
        guard let request = data?["request_id"] as? String, let change = self.kept.changes.first(where: { $0.id == request }) else {
            return
        }
        if code == "worker_stopping" {
            // It restarts: the change is sent again on the next connection.
            return
        }
        let title = [.deleted, .archived].contains(change.kind) ? self.rawSessions?[change.chat]?["title"] as? String : self.chats[change.chat]?.title
        self.kept.settled(change)
        self.apply([change.chat])
        self.catalogue.tell(Self.refusal(of: change, title: title ?? "", code: code, by: self.catalogue.name(of: self)))
    }

    private static func refusal(of change: TelegramKept.Change, title: String, code: String?, by computer: String) -> String {
        let zh = AppLanguage.isChinese
        let what: String
        switch change.kind {
        case .title:
            what = zh ? "没有改名为“\(title)”" : "The chat was not renamed to “\(title)”"
        case .pinned:
            what = change.pinned == true ? (zh ? "“\(title)”没有置顶" : "“\(title)” was not pinned") : (zh ? "“\(title)”没有取消置顶" : "“\(title)” was not unpinned")
        case .deleted:
            what = zh ? "“\(title)”没有删除" : "“\(title)” was not deleted"
        case .archived:
            what = zh ? "“\(title)”没有归档" : "“\(title)” was not archived"
        }
        let why: String
        switch code {
        case "session_not_found":
            why = zh ? "\(computer) 上已没有这个对话" : "\(computer) does not have this chat any more"
        case "forbidden":
            why = zh ? "\(computer) 不允许这台手机这样做" : "\(computer) does not allow this phone to do that"
        default:
            why = zh ? "\(computer) 没能保存" : "\(computer) could not save it"
        }
        return zh ? "\(what)：\(why)。" : "\(what): \(why)."
    }

    func endDraft(_ chat: Chat) {
        chat.passage = nil
        guard let id = chat.draft else {
            return
        }
        chat.draft = nil
        chat.draftText = ""
        self.catalogue.streamEnded?(chat, id)
    }

    /// Stops the run answering in a chat. Before the computer has said which
    /// one it is, as after a lost connection, it is stopped as soon as it has.
    func stop(_ chat: Chat) {
        if self.isDemo {
            self.demoStop(chat)
            return
        }
        // The draft whose Stop was pressed is gone: its text goes on in the message.
        if let row = chat.transcript.turns.suffix(2).flatMap(\.rows).last(where: \.isOpen) {
            chat.stopped = row.id
            self.show(chat, [chat.transcript.end - 1])
            self.touch(chat)
        }
        guard self.connected, let execution = chat.execution else {
            chat.stopWanted = chat.runActive || self.hasUnansweredSend(in: chat) || !self.runsRead
            return
        }
        chat.stopWanted = false
        self.send(Wire.CancelCommand(commandId: UUID().uuidString.lowercased(), executionId: execution.id, expectedVersion: execution.version, payload: Wire.NoPayload()).json)
    }

    // MARK: Request / Response & Waits

    /// Sends a WS frame carrying a `request_id` and invokes `completion` when
    /// a matching frame arrives (or with `"timeout"` after `wait` seconds).
    func request(_ frame: [String: Any], wait: Double = 15.0, completion: @escaping (String, [String: Any]) -> Void) {
        let requestId = ((frame["request_id"] as? String) ?? UUID().uuidString).lowercased()
        var payload = frame
        payload["request_id"] = requestId
        var done = false
        self.pendingRequests[requestId] = { type, data in
            guard !done else { return }
            done = true
            completion(type, (data as? [String: Any]) ?? ["rows": data])
        }
        self.queue.asyncAfter(deadline: .now() + wait) { [weak self] in
            guard !done else { return }
            done = true
            self?.pendingRequests.removeValue(forKey: requestId)
            // Told that there is no answer, the person does not expect it to be sent later.
            self?.connection.withdraw(requestId)
            completion("timeout", [:])
        }
        self.connection.send(payload)
    }

    /// Sends a WS frame and invokes `completion` on the next frame of `type`
    /// that is its answer (for actions whose response frame does not echo
    /// `request_id`). With nil when the computer is not connected, goes away
    /// before it answers, or says nothing for 15s: nothing is sent later.
    func requestByType(_ frame: [String: Any], expecting type: String, where isAnswer: @escaping (Any) -> Bool = { _ in true }, completion: @escaping (Any?) -> Void) {
        guard self.connected else {
            completion(nil)
            return
        }
        let id = UUID()
        self.awaited[type, default: []].append(Awaited(id: id, isAnswer: isAnswer, completion: completion))
        self.queue.asyncAfter(deadline: .now() + 15.0) { [weak self] in
            guard let self, let index = self.awaited[type]?.firstIndex(where: { $0.id == id }) else {
                return
            }
            self.awaited[type]?.remove(at: index)
            completion(nil)
        }
        self.connection.send(frame)
    }

    /// What was asked of a connection that ended gets no answer.
    private func endAwaited() {
        let awaited = self.awaited.values.flatMap { $0 }
        self.awaited = [:]
        awaited.forEach { $0.completion(nil) }
    }

    static func harnessFromProvider(_ provider: String) -> String {
        switch provider {
        case "antigravity-harness": return "antigravity"
        case "claude-code-harness": return "claude-code"
        case "codex-harness": return "codex"
        case "gemini-cli-harness": return "gemini-cli"
        case "deepseek-harness": return "deepseek-harness"
        case "hermes-harness": return "hermes"
        case "cursor-harness": return "cursor"
        case "grok-harness", "opencode-harness", "pi-harness", "goose-harness", "copilot-harness":
            return String(provider.dropLast("-harness".count))
        default:
            // An ACP agent the person added: provider "acp-<id>-harness", harness "acp-<id>".
            return provider.hasPrefix("acp-") && provider.hasSuffix("-harness")
                ? String(provider.dropLast("-harness".count)) : ""
        }
    }

    func applySettings(_ dict: [String: Any]?, to chat: Chat) {
        guard let dict else { return }
        let resolved = ((dict["resolved"] as? [String: Any])?["values"] as? [String: Any]) ?? [:]
        if let effort = (dict["thinking_effort"] as? String) ?? (resolved["thinking_effort"] as? String) {
            chat.settings.thinkingEffort = effort.isEmpty ? "default" : effort
        } else if dict["thinking_effort"] is NSNull {
            chat.settings.thinkingEffort = "default"
        }
        if (dict["permission_version"] as? Int ?? 0) >= chat.settings.permissionVersion {
            if let perm = (dict["permission_mode"] as? String) ?? (resolved["permission_mode"] as? String) {
                chat.settings.permissionMode = perm
            }
            if let ver = dict["permission_version"] as? Int {
                chat.settings.permissionVersion = ver
            }
        }
        if let web = (dict["web_search"] as? Bool) ?? (resolved["web_search"] as? Bool) {
            chat.settings.webSearch = web
        }
        if let tier = (dict["service_tier"] as? String) ?? (resolved["service_tier"] as? String) {
            chat.settings.fastMode = (tier == "priority" || tier == "fast")
        } else if dict["service_tier"] is NSNull {
            chat.settings.fastMode = false
        }
        if let sandbox = (dict["sandbox"] as? Bool) ?? (dict["sandbox_enabled"] as? Bool) ?? (resolved["sandbox_enabled"] as? Bool) {
            chat.settings.sandboxEnabled = sandbox
        }
        if let avail = dict["sandbox_available"] as? Bool {
            chat.settings.sandboxAvailable = avail
        }
        if let prov = resolved["provider_override"] as? String, !prov.isEmpty, chat.settings.provider.isEmpty {
            chat.settings.provider = prov
            if chat.settings.harness.isEmpty {
                chat.settings.harness = Self.harnessFromProvider(prov)
            }
        }
        if let mod = resolved["model_override"] as? String, !mod.isEmpty, chat.settings.model.isEmpty {
            chat.settings.model = mod
        }
    }

    func applyProviderInfo(_ dict: [String: Any]?, to chat: Chat) {
        guard let dict else { return }
        if let provider = dict["provider"] as? String {
            chat.settings.provider = provider
            if (dict["harness"] as? String) == nil {
                chat.settings.harness = Self.harnessFromProvider(provider)
            }
        }
        if let model = dict["model"] as? String {
            chat.settings.model = model
        } else if dict["model"] is NSNull {
            chat.settings.model = ""
        }
        if let harness = dict["harness"] as? String {
            chat.settings.harness = harness
        }
    }

    /// The question a typed message answers: the only open one that takes one.
    func openCustomQuestion(in chat: Chat) -> TelegramWaitItem? {
        let open = chat.waits.filter { $0.step?.allowCustom == true }
        return open.count == 1 ? open.first : nil
    }

    func handleWaitAsked(_ dict: [String: Any]) {
        guard let sid = dict["session_id"] as? String, let chat = self.chats[sid],
              let id = dict["id"] as? String, !id.isEmpty else {
            return
        }
        let item: TelegramWaitItem
        if let index = chat.waits.firstIndex(where: { $0.id == id }) {
            let held = chat.waits[index]
            if let execution = dict["execution_id"] as? String, !execution.isEmpty, execution != held.executionId {
                // A different execution cannot refresh the old request's buttons.
                guard let next = TelegramWaitItem(from: dict), next.createdAt >= held.createdAt else { return }
                held.closed = true
                next.acceptsLegacyButtons = false
                chat.waits[index] = next
                item = next
            } else {
                guard held.refresh(from: dict) else { return }
                item = held
            }
        } else {
            guard let next = TelegramWaitItem(from: dict) else { return }
            chat.waits.append(next)
            item = next
        }
        chat.updated = max(chat.updated, item.createdAt)
        self.catalogue.touched?(chat)
    }

    /// The computer tells the end of every wait once, however it ended. While an
    /// answer from here is on its way, its result says how the wait ended.
    func handleWaitEnded(id: String, source: [String: Any], summary: String) {
        let session = source["session_id"] as? String
        let execution = source["execution_id"] as? String
        for chat in self.chats.values where session == nil || chat.id == session {
            if let item = chat.waits.first(where: { $0.id == id }), item.acceptsAnswer,
               execution == nil || item.executionId == execution {
                item.resolvedSummary = summary
                self.catalogue.touched?(chat)
                return
            }
        }
    }

    func answerWait(_ wait: TelegramWaitItem, in chat: Chat, answer: Any, summary: String) {
        self.submitWait(wait, in: chat, summary: summary) { commandId in
            Wire.WaitAnswerCommand(commandId: commandId, executionId: wait.executionId, expectedVersion: wait.expectedVersion, payload: Wire.WaitAnswerPayload(waitId: wait.id, generation: wait.waitGeneration, answer: answer)).json
        }
    }

    /// The agent reads `note` as the person's own words.
    func declineWait(_ wait: TelegramWaitItem, in chat: Chat, note: String? = nil, summary: String) {
        self.submitWait(wait, in: chat, summary: summary) { commandId in
            Wire.WaitDeclineCommand(commandId: commandId, executionId: wait.executionId, expectedVersion: wait.expectedVersion, payload: Wire.WaitDeclinePayload(waitId: wait.id, generation: wait.waitGeneration, reason: note)).json
        }
    }

    /// The files of the chat's folder that instruct the agent or run something, for the person's answer: after a
    /// message once as they are, and whenever the person `asked`.
    func reviewFolder(of chat: Chat, asked: Bool = false) {
        let session = chat.id
        self.connection.http("/api/folder-trust?session_id=\(session)") { [weak self] value in
            guard let self else {
                return
            }
            let review = value as? [String: Any] ?? [:]
            let files = review["pending"] as? [[String: Any]] ?? []
            let folder = review["folder"] as? String ?? ""
            let about = files.map { "\($0["path"] ?? "") \($0["sha256"] ?? "")" }.joined(separator: "\n")
            guard asked || review["state"] as? String == "ask" && !files.isEmpty && self.reviewedFolders[folder] != about else {
                return
            }
            self.reviewedFolders[folder] = about
            DispatchQueue.main.async {
                FolderTrustAlert.show(review) { body, answer in
                    self.queue.async {
                        self.connection.http("/api/folder-trust", body: body.merging(["session_id": session]) { $1 }) { value in
                            DispatchQueue.main.async { answer(value as? [String: Any]) }
                        }
                    }
                }
            }
        }
    }

    /// Fills in a protected form. The values are in this one request and in
    /// nothing that is sent again after a reconnect.
    func fillWait(_ wait: TelegramWaitItem, in chat: Chat, values: [String: String], summary: String) {
        guard wait.acceptsAnswer else {
            return
        }
        let commandId = UUID().uuidString.lowercased()
        wait.sendingCommand = commandId
        wait.refusal = nil
        self.catalogue.touched?(chat)
        let body: [String: Any] = [
            "type": "execution.command", "action": "execution.wait.answer", "command_id": commandId,
            "execution_id": wait.executionId, "expected_version": wait.expectedVersion,
            "payload": ["wait_id": wait.id, "generation": wait.waitGeneration], "values": values,
        ]
        // A refusal names the button: `summary` says that it was filled in.
        let sent = WaitCommand(wait: wait, chat: chat, summary: TelegramWaitItem.fillTitle, frame: [:])
        self.connection.http("/api/execution/wait/secure-input", body: body, timeout: 60) { [weak self] value in
            guard let self else {
                return
            }
            let answer = value as? [String: Any]
            let command = (answer?["command"] as? [String: Any]).map { Wire.CommandState(json: $0) }
            if command?.status == "applied" {
                // Looked up again, as in `handleWaitCommandResult`.
                if self.chats[chat.id] === chat, chat.waits.contains(where: { $0 === wait }) {
                    wait.sendingCommand = nil
                    wait.resolvedSummary = summary
                    self.catalogue.touched?(chat)
                }
                return
            }
            if let version = command?.latestSnapshot?["status_version"] as? Int {
                wait.refresh(from: ["expected_version": version])
            }
            self.reopenWait(sent, commandId: commandId, code: command?.rejectionCode ?? (answer?["error"] as? String))
        }
    }

    /// Sends the command that `frame` makes for a new command id.
    private func submitWait(_ wait: TelegramWaitItem, in chat: Chat, summary: String, frame command: (String) -> [String: Any]) {
        guard wait.acceptsAnswer else {
            return
        }
        if self.isDemo {
            wait.resolvedSummary = summary
            self.demoAnswerWait(wait, in: chat, summary: summary)
            return
        }
        let commandId = UUID().uuidString.lowercased()
        let frame = command(commandId)
        self.waitCommands[commandId] = WaitCommand(wait: wait, chat: chat, summary: summary, frame: frame)
        wait.sendingCommand = commandId
        wait.refusal = nil
        // While the computer cannot be reached, resendWaitCommands sends it.
        if self.connected {
            self.connection.send(frame)
        }
        self.queue.asyncAfter(deadline: .now() + 30.0) { [weak self] in
            // The command stays known: a result that comes after this still counts.
            guard let self, let sent = self.waitCommands[commandId] else {
                return
            }
            self.reopenWait(sent, commandId: commandId, code: nil)
        }
    }

    /// The computer reports a command only on the connection it came on. After
    /// a reconnect the same command, with its id, is answered with the result
    /// it already has, or carried out if it never arrived.
    private func resendWaitCommands() {
        // Not a command whose buttons are back, nor one of a chat that is gone.
        self.waitCommands = self.waitCommands.filter { commandId, sent in
            sent.wait.sendingCommand == commandId && sent.wait.isOpen && self.chats[sent.chat.id] === sent.chat
        }
        for sent in self.waitCommands.values {
            self.connection.send(sent.frame)
        }
    }

    private func handleWaitCommandResult(_ command: Wire.CommandState) {
        guard let commandId = command.commandId, let sent = self.waitCommands.removeValue(forKey: commandId) else {
            return
        }
        switch command.status {
        case "accepted", "applying", "applied":
            // Looked up again: the chat may have been deleted or moved since,
            // and drawing one that is gone would hand Telegram its messages anew.
            if self.chats[sent.chat.id] === sent.chat, sent.chat.waits.contains(where: { $0 === sent.wait }) {
                sent.wait.resolvedSummary = sent.summary
                self.catalogue.touched?(sent.chat)
            }
        default:
            if let version = command.latestSnapshot?["status_version"] as? Int {
                sent.wait.refresh(from: ["expected_version": version])
            }
            self.reopenWait(sent, commandId: commandId, code: command.rejectionCode ?? "rejected")
        }
    }

    /// Brings the buttons back with the reason, unless the wait has ended or
    /// another command is on its way, then reads whether the computer still
    /// holds the wait open.
    private func reopenWait(_ sent: WaitCommand, commandId: String, code: String?) {
        let wait = sent.wait
        let chat = sent.chat
        guard wait.sendingCommand == commandId, wait.isOpen, self.chats[chat.id] === chat else {
            return
        }
        wait.sendingCommand = nil
        wait.refusal = TelegramWaitItem.refusal(of: sent.summary, code: code)
        self.catalogue.touched?(chat)
        self.readWaits(of: chat)
    }

    /// Reads which waits of the chat the computer still holds open, and closes the
    /// others: they ended while no connection told it, or before the answer came.
    private func readWaits(of chat: Chat) {
        let asked = chat.waits.filter { $0.acceptsAnswer }
        guard !asked.isEmpty else {
            return
        }
        self.connection.http("/api/questions?session_id=\(chat.id)") { [weak self] value in
            guard let self, let list = (value as? [String: Any])?["questions"] as? [[String: Any]],
                  self.chats[chat.id] === chat else {
                return
            }
            for wait in asked where wait.acceptsAnswer {
                if let current = list.first(where: { ($0["id"] as? String) == wait.id }),
                   (current["execution_id"] as? String ?? wait.executionId) == wait.executionId {
                    guard wait.refresh(from: current) else { continue }
                } else {
                    wait.closed = true
                }
                self.catalogue.touched?(chat)
            }
        }
    }

    private func response(_ data: [String: Any]) {
        guard let kind = data["type"] as? String else {
            return
        }
        let session = (data["session_id"] as? String) ?? ""
        if kind == "error" {
            let code = (data["code"] as? String) ?? ""
            let detail = String(describing: data["content"] ?? data["error"] ?? data["message"] ?? "")
            TelegramServerLog.write("error in \(session) [\(code)]: \(detail)")
            if let request = self.sendNamed(by: data) {
                self.declined(request, code: code, detail: detail, retryAfter: ((data["retry_after_ms"] as? Double) ?? 1000) / 1000)
                return
            }
            if data["client_request_id"] is String {
                // The refusal of a message that no longer waits. A turn that
                // failed is named by its own ids.
                return
            }
        }
        if kind == "local_command", let req = self.sendNamed(by: data) {
            let answer = (data["content"] as? String) ?? ""
            if data["error"] as? Bool == true {
                self.refuse(req, code: (data["code"] as? String) ?? "", detail: answer)
            } else {
                // A command such as `/goal resume` answers and then starts a
                // turn, whose own answer follows under the same id.
                self.sends[req]?.commandAnswer = answer
                self.queue.asyncAfter(deadline: .now() + 2.0) { [weak self] in
                    self?.ranCommand(req)
                }
            }
            return
        }
        guard !session.isEmpty else {
            return
        }
        guard let chat = self.chats[session] else {
            return
        }
        switch kind {
        case "stream_event":
            self.show(chat, chat.transcript.take(text: data))
            chat.agents.values.forEach { self.take($0.transcript.take(text: data), of: $0, in: chat) }
        case "audio_transcription_updated":
            if let raw = data["attachment"] as? [String: Any], let updated = AudioAttachment(raw) {
                self.applyAudioAttachmentUpdate(chat, msgId: data["msg_id"] as? String, attachment: updated)
            }
        case "error":
            // The end of the run is told on its own, and a message the computer
            // refuses is named: this is a turn that failed.
            guard !self.hasUnansweredSend(in: chat), data["code"] as? String != "run_active" else {
                return
            }
            guard chat.total != nil else {
                return
            }
            let detail = ["error_detail", "content", "error", "message"].compactMap { data[$0] as? String }.first(where: { !$0.isEmpty }) ?? ""
            let turn = chat.live ?? max(0, chat.transcript.end - 1)
            chat.lastError = (turn: turn, failure: ReplyFailure(AppLanguage.read(data, "error_headline"), detail: detail), date: TelegramWorld.now)
            if let rows = chat.turns[turn], turn >= chat.transcript.end {
                chat.turns[turn] = self.withError(rows, at: turn, of: chat)
            } else {
                self.show(chat, [turn])
            }
            self.touch(chat)
        default:
            break
        }
    }

    // MARK: Structured audio attachments & Telegram transcriptions

    /// Monotonic freshness check so stale snapshots/frames never regress newer state,
    /// while a newer retry (`updatedAt` greater) cleanly advances an older terminal failure.
    static func shouldReplaceAudio(_ current: AudioAttachment?, with incoming: AudioAttachment) -> Bool {
        guard let current else {
            return true
        }
        if incoming.updatedAt > 0 && current.updatedAt > 0 {
            if incoming.updatedAt < current.updatedAt {
                return false
            }
            if incoming.updatedAt > current.updatedAt {
                return true
            }
        }
        if current.isTerminal && !incoming.isTerminal {
            return false
        }
        if incoming.isTerminal && !current.isTerminal {
            return true
        }
        return incoming != current
    }

    func applyAudioAttachmentUpdate(_ chat: Chat, msgId: String?, attachment: AudioAttachment) {
        guard Self.shouldReplaceAudio(chat.liveAudioAttachments[attachment.attachmentId], with: attachment) else {
            return
        }
        chat.liveAudioAttachments[attachment.attachmentId] = attachment
        if attachment.errorCode == "cloud_blocked" {
            self.noteVoiceCloudPolicy("local_only")
        }
        let hasMsgId = msgId?.isEmpty == false
        var matched = false
        for turn in chat.turns.keys {
            guard var rows = chat.turns[turn] else {
                continue
            }
            var changed = false
            for idx in rows.indices where rows[idx].role == "user" {
                if let existingIndex = rows[idx].audioAttachments.firstIndex(where: { $0.attachmentId == attachment.attachmentId }) {
                    if Self.shouldReplaceAudio(rows[idx].audioAttachments[existingIndex], with: attachment) {
                        rows[idx].audioAttachments[existingIndex] = attachment
                        changed = true
                    }
                    matched = true
                    break
                }
                if hasMsgId {
                    if rows[idx].id == msgId {
                        rows[idx].audioAttachments.append(attachment)
                        changed = true
                        matched = true
                        break
                    }
                } else if rows[idx].id.isEmpty,
                          !attachment.path.isEmpty,
                          rows[idx].files.contains(where: { $0.path == attachment.path }) {
                    rows[idx].audioAttachments.append(attachment)
                    changed = true
                    matched = true
                    break
                }
            }
            if changed {
                chat.turns[turn] = rows
            }
            if matched {
                break
            }
        }
        self.pushAudioTranscriptions(chat)
    }

    private static func matchingAudioAttachment(in row: Row, filePath: String?) -> AudioAttachment? {
        guard !row.audioAttachments.isEmpty else {
            return nil
        }
        if let filePath, !filePath.isEmpty {
            if let exact = row.audioAttachments.first(where: { $0.path == filePath }) {
                return exact
            }
            let base = (filePath as NSString).lastPathComponent
            if let byName = row.audioAttachments.first(where: { !$0.path.isEmpty && ($0.path as NSString).lastPathComponent == base }) {
                return byName
            }
        }
        if row.files.count <= 1 && row.audioAttachments.count == 1 {
            return row.audioAttachments[0]
        }
        return nil
    }

    func audioAttachment(in chat: Chat, side: Side, telegramMessageId: Int32) -> (rowId: String, attachment: AudioAttachment)? {
        guard let entry = self.messages(of: chat, side).first(where: { $0.id == telegramMessageId }),
              let row = entry.row,
              let attachment = Self.matchingAudioAttachment(in: row, filePath: entry.filePath) else {
            return nil
        }
        return (row.id, attachment)
    }

    func pushAudioTranscriptions(_ chat: Chat) {
        guard chat.total != nil, chat.filing == 0 else {
            return
        }
        var updates: [Api.Update] = []
        for side in [Side.forum, .agent] {
            guard chat.shown.contains(side), let place = self.place(chat, side) else {
                continue
            }
            let handed = chat[keyPath: side.told]
            let peerKey: String
            if case let .peerChannel(channel) = place.peer {
                peerKey = "c\(channel.channelId)"
            } else if case let .peerUser(user) = place.peer {
                peerKey = "u\(user.userId)"
            } else {
                peerKey = "other"
            }
            for entry in self.messages(of: chat, side) {
                // Only emit once Telegram holds this message id; otherwise Postbox drops the update.
                guard handed[entry.id] != nil,
                      let row = entry.row,
                      !row.audioAttachments.isEmpty,
                      let attachment = Self.matchingAudioAttachment(in: row, filePath: entry.filePath),
                      let display = attachment.telegramDisplay else {
                    continue
                }
                let key = "\(side):\(peerKey):\(entry.id)"
                if let previous = chat.pushedTranscriptions[key], previous.flags == display.flags && previous.text == display.text {
                    continue
                }
                chat.pushedTranscriptions[key] = display
                updates.append(.updateTranscribedAudio(.init(
                    flags: display.flags,
                    peer: place.peer,
                    msgId: entry.id,
                    transcriptionId: attachment.transcriptionId,
                    text: display.text
                )))
            }
        }
        if !updates.isEmpty {
            self.catalogue.changed?(.updates(.init(updates: updates, users: [], chats: [], date: TelegramWorld.now, seq: 0)))
        }
    }
}
