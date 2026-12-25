import Foundation
import ImageIO
import TelegramApi
import UniformTypeIdentifiers

/// A file a message carries: its name, and where the computer keeps it.
struct TelegramFile: Equatable {
    let name: String
    let path: String
}

/// The computer writes a file into a message's text as a marker
/// (`openprogram/state/messages/attachment_markers.py`):
///
///     [attachment: <name> (<ext>, <N> KB[, <count>]) @json "<path>"[ @previewjson "<path>"]]
///
/// Telegram has a message carry its files, so a text is read here as its
/// words and the files its markers name.
enum TelegramMarkers {
    private static let pattern = try! NSRegularExpression(pattern: #"\[attach(?:ed|ment):\s*([^()\[\]]+?)\s*\(([^,)]+),\s*([\d.]+)\s*KB(?:,\s*([^)]+))?\)\s*@json\s*("(?:\\.|[^"\\])*")(?:\s*@previewjson\s*("(?:\\.|[^"\\])*"))?\]"#)

    /// The files a text names, each with the place of its marker.
    private static func find(in text: String) -> [(file: TelegramFile, range: NSRange)] {
        guard text.contains("@json") else {
            return []
        }
        let whole = text as NSString
        return self.pattern.matches(in: text, range: NSRange(location: 0, length: whole.length)).compactMap { match in
            // The second path is the chat's own copy of the file, kept as it was sent.
            let quoted = whole.substring(with: match.range(at: match.range(at: 6).location != NSNotFound ? 6 : 5))
            guard let path = (try? JSONSerialization.jsonObject(with: Data(quoted.utf8), options: .fragmentsAllowed)) as? String else {
                return nil
            }
            return (TelegramFile(name: whole.substring(with: match.range(at: 1)).trimmingCharacters(in: .whitespaces), path: path), match.range)
        }
    }

    /// The files a text names, each with its marker as it stands there.
    static func markers(in text: String) -> [(file: TelegramFile, marker: String)] {
        return self.find(in: text).map { ($0.file, (text as NSString).substring(with: $0.range)) }
    }

    static func split(_ text: String) -> (text: String, files: [TelegramFile]) {
        let whole = text as NSString
        var files: [TelegramFile] = []
        var rest = ""
        var at = 0
        for (file, range) in self.find(in: text) {
            rest += whole.substring(with: NSRange(location: at, length: range.location - at))
            at = NSMaxRange(range)
            files.append(file)
        }
        if files.isEmpty {
            return (text, [])
        }
        rest += whole.substring(from: at)
        let words = rest.trimmingCharacters(in: .whitespacesAndNewlines)
        return (words == TelegramMarkers.unworded ? "" : words, files)
    }

    /// What the computer writes for a message sent with files and no words.
    static let unworded = "(see attachment)"

    /// The one line the computer's list gives for a chat: its words, or the
    /// names of its files when it has none. The list cuts the line short, so
    /// its last marker may not be whole.
    static func line(_ preview: String) -> String {
        guard preview.contains("[attach") else {
            return preview
        }
        let written = self.split(preview)
        var text = written.text
        var names = written.files.map(\.name)
        if let cut = text.range(of: "[attachment:") ?? text.range(of: "[attached:") {
            let rest = text[cut.upperBound...]
            let name = (rest.range(of: " (").map { rest[..<$0.lowerBound] } ?? rest).trimmingCharacters(in: .whitespaces)
            if !name.isEmpty {
                names.append(name)
            }
            text = String(text[..<cut.lowerBound]).trimmingCharacters(in: .whitespacesAndNewlines)
            if text == TelegramMarkers.unworded {
                text = ""
            }
        }
        return text.isEmpty ? AppLanguage.list(names) : text
    }
}

/// What is known of a file the computer keeps, which Telegram is told with
/// the message: a photo's size, a voice message's length.
struct TelegramFileFacts: Codable {
    var size: Int64
    var type: String
    var width: Int32 = 0
    var height: Int32 = 0
    /// How long a voice message or a video is.
    var seconds: Int32?
    var waveform: Data?
    var video: Bool?
    /// Sent from this phone as a file: a picture sent so is not a photo.
    var file: Bool?
    /// The small picture Telegram uploaded with a file sent from this phone.
    var thumb: Data?

    private static let photos: Set<String> = ["image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"]

    enum Kind {
        case photo
        case video
        case voice
        case file
    }

    func kind(named name: String) -> Kind {
        if self.file == true {
            return .file
        }
        if TelegramFileFacts.photos.contains(self.type) && self.width > 0 && self.height > 0 && self.size <= 10 << 20 {
            return .photo
        }
        if self.video == true && self.width > 0 && self.height > 0 {
            return .video
        }
        if self.waveform != nil || TelegramFileFacts.isVoice(type: self.type, name: name) {
            return .voice
        }
        return .file
    }

    static func isVoice(type: String, name: String) -> Bool {
        let lowerName = name.lowercased()
        let ext = (lowerName as NSString).pathExtension
        if type == "audio/ogg" || type == "audio/opus" || ["ogg", "oga", "opus"].contains(ext) {
            return true
        }
        let isRecordedAudio = type == "audio/mp4" || type == "audio/x-m4a" || type == "audio/wav" || type == "audio/x-wav" || ext == "m4a" || ext == "wav"
        return isRecordedAudio && (lowerName.hasPrefix("voice") || lowerName.hasPrefix("audio_"))
    }

    /// A picture's size in pixels as it is shown, from as much of the file as is here.
    static func dimensions(of data: Data, whole: Bool = true) -> (width: Int32, height: Int32)? {
        let source = CGImageSourceCreateIncremental(nil)
        CGImageSourceUpdateData(source, data as CFData, whole)
        guard let properties = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any], let width = properties[kCGImagePropertyPixelWidth] as? Int, let height = properties[kCGImagePropertyPixelHeight] as? Int, width > 0, height > 0 else {
            return nil
        }
        // Turned on its side by its orientation.
        if let orientation = properties[kCGImagePropertyOrientation] as? Int, orientation >= 5 {
            return (Int32(height), Int32(width))
        }
        return (Int32(width), Int32(height))
    }

    /// An Ogg Opus file's length: its last page says how many samples came before its end.
    static func oggSeconds(in data: Data) -> Int32? {
        let mark = Data("OggS".utf8)
        var end = data.endIndex
        while let found = data.range(of: mark, options: .backwards, in: data.startIndex ..< end) {
            if found.lowerBound + 14 <= data.endIndex {
                var samples: UInt64 = 0
                for offset in 0 ..< 8 {
                    samples |= UInt64(data[found.lowerBound + 6 + offset]) << UInt64(8 * offset)
                }
                if samples != UInt64.max {
                    return Int32(clamping: (samples + 24_000) / 48_000)
                }
            }
            end = found.lowerBound
        }
        return nil
    }

    /// Reads duration from an ISO BMFF (M4A/MP4) `mvhd` atom.
    static func mp4Seconds(in data: Data) -> Int32? {
        func u32(_ offset: Int) -> UInt32 {
            guard offset >= 0, offset + 4 <= data.count else { return 0 }
            return (UInt32(data[offset]) << 24) | (UInt32(data[offset + 1]) << 16) | (UInt32(data[offset + 2]) << 8) | UInt32(data[offset + 3])
        }
        func u64(_ offset: Int) -> UInt64 {
            guard offset >= 0, offset + 8 <= data.count else { return 0 }
            return (UInt64(u32(offset)) << 32) | UInt64(u32(offset + 4))
        }
        guard let mvhd = data.range(of: Data("mvhd".utf8)), mvhd.lowerBound >= 4 else {
            return nil
        }
        let boxStart = mvhd.lowerBound - 4
        let version = boxStart + 8 < data.count ? data[boxStart + 8] : 255
        if version == 0, boxStart + 28 <= data.count {
            let timescale = u32(boxStart + 20)
            let duration = u32(boxStart + 24)
            if timescale > 0 {
                return Int32(clamping: (duration + timescale / 2) / timescale)
            }
        } else if version == 1, boxStart + 40 <= data.count {
            let timescale = u32(boxStart + 28)
            let duration = u64(boxStart + 32)
            if timescale > 0 {
                return Int32(clamping: (duration + UInt64(timescale / 2)) / UInt64(timescale))
            }
        }
        return nil
    }

    /// Reads duration from a RIFF/WAVE header chunk (`fmt ` + `data`).
    static func wavSeconds(in data: Data) -> Int32? {
        guard data.count >= 44,
              data.starts(with: Data("RIFF".utf8)),
              data.subdata(in: 8 ..< 12) == Data("WAVE".utf8) else {
            return nil
        }
        func le32(_ offset: Int) -> UInt32 {
            guard offset >= 0, offset + 4 <= data.count else { return 0 }
            return UInt32(data[offset])
                | (UInt32(data[offset + 1]) << 8)
                | (UInt32(data[offset + 2]) << 16)
                | (UInt32(data[offset + 3]) << 24)
        }
        var offset = 12
        var byteRate: UInt32 = 0
        var dataSize: UInt32 = 0
        while offset + 8 <= data.count {
            let chunkSize = Int(le32(offset + 4))
            let payloadStart = offset + 8
            if data.subdata(in: offset ..< (offset + 4)) == Data("fmt ".utf8), payloadStart + 12 <= data.count {
                byteRate = le32(payloadStart + 8)
            } else if data.subdata(in: offset ..< (offset + 4)) == Data("data".utf8) {
                dataSize = le32(offset + 4)
            }
            if byteRate > 0 && dataSize > 0 {
                return Int32(clamping: (dataSize + byteRate / 2) / byteRate)
            }
            let step = 8 + chunkSize + (chunkSize & 1)
            if step <= 8 {
                break
            }
            offset += step
        }
        return nil
    }

    static func audioSeconds(in data: Data) -> Int32? {
        return self.oggSeconds(in: data) ?? self.mp4Seconds(in: data) ?? self.wavSeconds(in: data)
    }

    static func type(named name: String) -> String {
        return UTType(filenameExtension: (name as NSString).pathExtension)?.preferredMIMEType ?? "application/octet-stream"
    }

    /// Reads duration and display dimensions from an ISO BMFF (MP4/MOV/M4V)
    /// header chunk containing `moov` (or `mvhd` + `tkhd` atoms).
    static func videoDimensionsAndSeconds(in data: Data) -> (width: Int32, height: Int32, seconds: Int32)? {
        func u32(_ offset: Int) -> UInt32 {
            guard offset >= 0, offset + 4 <= data.count else { return 0 }
            return (UInt32(data[offset]) << 24) | (UInt32(data[offset + 1]) << 16) | (UInt32(data[offset + 2]) << 8) | UInt32(data[offset + 3])
        }
        func u64(_ offset: Int) -> UInt64 {
            guard offset >= 0, offset + 8 <= data.count else { return 0 }
            return (UInt64(u32(offset)) << 32) | UInt64(u32(offset + 4))
        }
        func i32(_ offset: Int) -> Int32 {
            return Int32(bitPattern: u32(offset))
        }

        var seconds: Int32 = 0
        var width: Int32 = 0
        var height: Int32 = 0

        if let mvhd = data.range(of: Data("mvhd".utf8)), mvhd.lowerBound >= 4 {
            let boxStart = mvhd.lowerBound - 4
            let version = boxStart + 8 < data.count ? data[boxStart + 8] : 255
            if version == 0, boxStart + 28 <= data.count {
                let timescale = u32(boxStart + 20)
                let duration = u32(boxStart + 24)
                if timescale > 0 {
                    seconds = Int32(clamping: duration / timescale)
                }
            } else if version == 1, boxStart + 40 <= data.count {
                let timescale = u32(boxStart + 28)
                let duration = u64(boxStart + 32)
                if timescale > 0 {
                    seconds = Int32(clamping: duration / UInt64(timescale))
                }
            }
        }

        var searchStart = data.startIndex
        let tkhdTag = Data("tkhd".utf8)
        while let tkhd = data.range(of: tkhdTag, in: searchStart ..< data.endIndex) {
            searchStart = tkhd.upperBound
            guard tkhd.lowerBound >= 4 else { continue }
            let boxStart = tkhd.lowerBound - 4
            guard boxStart + 9 <= data.count else { continue }
            let version = data[boxStart + 8]
            let matrixOffset: Int
            let sizeOffset: Int
            if version == 0, boxStart + 92 <= data.count {
                matrixOffset = boxStart + 48
                sizeOffset = boxStart + 84
            } else if version == 1, boxStart + 104 <= data.count {
                matrixOffset = boxStart + 60
                sizeOffset = boxStart + 96
            } else {
                continue
            }
            let rawW = Int32(u32(sizeOffset) >> 16)
            let rawH = Int32(u32(sizeOffset + 4) >> 16)
            if rawW > 0 && rawH > 0 {
                let a = i32(matrixOffset)
                let b = i32(matrixOffset + 4)
                let c = i32(matrixOffset + 12)
                let d = i32(matrixOffset + 16)
                if a == 0 && d == 0 && b != 0 && c != 0 {
                    width = rawH
                    height = rawW
                } else {
                    width = rawW
                    height = rawH
                }
                break
            }
        }

        guard width > 0 && height > 0 else {
            return nil
        }
        return (width, height, seconds)
    }
}

/// A file sent from the phone, as Telegram uploaded it.
struct TelegramUpload {
    var name: String
    var data: Data
    var facts: TelegramFileFacts
}

/// The files of one computer's chats: what is known of each, by its path.
/// A file's facts are learned once and kept in the computer's folder.
final class TelegramFiles {
    /// A file's bytes are the computer's: which computer, and what it is asked.
    func reference(session: String, path: String) -> Data {
        return Data(("\n" + self.computer + "\n" + session + "\n" + path).utf8)
    }

    /// `computer` is nil in what Telegram kept from when the phone answered
    /// for one computer: such a reference begins with the chat.
    static func place(of reference: Data) -> (computer: String?, session: String, path: String)? {
        guard let text = String(data: reference, encoding: .utf8) else {
            return nil
        }
        let named = text.hasPrefix("\n")
        let parts = text.dropFirst(named ? 1 : 0).split(separator: "\n", maxSplits: named ? 2 : 1, omittingEmptySubsequences: false).map(String.init)
        guard parts.count == (named ? 3 : 2) else {
            return nil
        }
        return (named ? parts[0] : nil, parts[parts.count - 2], parts[parts.count - 1])
    }

    /// The number Telegram knows a file by, and keeps its bytes under: the
    /// same for the same path of the same computer.
    func id(of path: String) -> Int64 {
        var hash: UInt64 = 0xcbf2_9ce4_8422_2325
        for byte in (self.stored.byPath ? path : self.computer + "\n" + path).utf8 {
            hash = (hash ^ UInt64(byte)) &* 0x0000_0100_0000_01b3
        }
        return Int64(hash & UInt64(Int64.max)) | 1
    }

    /// The names Telegram keeps the bytes of the files under
    /// (`CloudPhotoSizeMediaResource`, `CloudDocumentMediaResource`): as a
    /// picture or as a file, whichever a message shows it as.
    var resources: Set<String> {
        return Set(self.facts.keys.filter { $0.hasPrefix("/") }.map(self.id).flatMap { id in
            ["telegram-cloud-photo-size-2-\(id)-y", "telegram-cloud-document-2-\(id)"]
        })
    }

    private struct Stored: Codable {
        /// Files are numbered by their path alone, as when the facts of all
        /// computers were one file: Telegram has them under these numbers.
        var byPath = false
        var facts: [String: TelegramFileFacts] = [:]
    }

    private let computer: String
    private var stored = Stored()
    private var facts: [String: TelegramFileFacts] {
        get { return self.stored.facts }
        _modify { yield &self.stored.facts }
    }
    /// Files the computer did not give when asked, until it is reached again.
    private var absent = Set<String>()
    private var asking: [String: [() -> Void]] = [:]
    private var unwritten: Stored?
    private var url: URL?
    private let writing = DispatchQueue(label: "ai.openprogram.telegram.files", qos: .utility)

    init(computer: String) {
        self.computer = computer
        self.url = TelegramFiles.file(of: computer)
        if let url = self.url, let data = try? Data(contentsOf: url), let stored = try? JSONDecoder().decode(Stored.self, from: data) {
            self.stored = stored
        }
    }

    private static func file(of computer: String) -> URL? {
        return TelegramKept.folder(of: computer)?.appendingPathComponent("files.json")
    }

    /// Gives each computer its own of the facts that were one file for all.
    static func divide(among computers: Set<String>) {
        guard let old = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first?.appendingPathComponent("telegram-files.json"), let data = try? Data(contentsOf: old) else {
            return
        }
        if let facts = try? JSONDecoder().decode([String: TelegramFileFacts].self, from: data), let divided = try? JSONEncoder().encode(Stored(byPath: true, facts: facts)) {
            for computer in computers {
                if let url = self.file(of: computer) {
                    TelegramKept.write(divided, to: url)
                }
            }
        }
        try? FileManager.default.removeItem(at: old)
    }

    func facts(of path: String) -> TelegramFileFacts? {
        return self.facts[path]
    }

    func know(_ path: String, _ facts: TelegramFileFacts) {
        self.facts[path] = facts
        self.absent.remove(path)
        self.save()
    }

    /// What this phone knows of a file it is sending is kept until the
    /// computer says where it keeps the file: the app may be closed before
    /// it answers, and the computer knows a picture sent as a file only as
    /// a picture.
    func expect(_ facts: TelegramFileFacts, session: String) {
        self.facts[TelegramFiles.sending(session, facts.size)] = facts
        self.save()
    }

    /// The computer answered for a file that was being sent.
    func settle(_ facts: TelegramFileFacts, session: String) {
        if self.facts.removeValue(forKey: TelegramFiles.sending(session, facts.size)) != nil {
            self.save()
        }
    }

    /// Not a place on the computer, which begins with a slash.
    private static func sending(_ session: String, _ size: Int64) -> String {
        return "sending:\(session):\(size)"
    }

    /// The computer is reached again: what it did not give may be there now.
    func askAgain() {
        self.absent = []
    }

    /// Learns what is not known of `files` from the computer, then runs `completion`.
    func learn(_ files: [TelegramFile], session: String, connection: ComputerConnection, completion: @escaping () -> Void) {
        var unknown: [TelegramFile] = []
        for file in files where self.facts[file.path] == nil && !self.absent.contains(file.path) && !unknown.contains(file) {
            unknown.append(file)
        }
        if unknown.isEmpty {
            completion()
            return
        }
        var left = unknown.count
        for file in unknown {
            self.learn(file, session: session, connection: connection) {
                left -= 1
                if left == 0 {
                    completion()
                }
            }
        }
    }

    private func learn(_ file: TelegramFile, session: String, connection: ComputerConnection, completion: @escaping () -> Void) {
        self.asking[file.path, default: []].append(completion)
        if self.asking[file.path]?.count != 1 {
            return
        }
        let done: (TelegramFileFacts?) -> Void = { [weak self] facts in
            guard let self else {
                return
            }
            if let facts {
                self.know(file.path, facts)
            } else {
                self.absent.insert(file.path)
            }
            for waiting in self.asking.removeValue(forKey: file.path) ?? [] {
                waiting()
            }
        }
        let head = 64 << 10
        connection.bytes(of: file.path, session: session, offset: 0, limit: head) { found in
            guard let found else {
                done(nil)
                return
            }
            if let sent = self.facts.removeValue(forKey: TelegramFiles.sending(session, found.total)) {
                // Sent from this phone in a run that ended before the computer answered.
                done(sent)
                return
            }
            let type = found.type.isEmpty || found.type == "application/octet-stream" ? TelegramFileFacts.type(named: file.name) : found.type
            var facts = TelegramFileFacts(size: found.total, type: type)
            if type.hasPrefix("image/") {
                if let size = TelegramFileFacts.dimensions(of: found.data, whole: found.total <= Int64(found.data.count)) {
                    (facts.width, facts.height) = size
                    done(facts)
                } else if found.total > Int64(found.data.count) {
                    // Its size is written past what was read: some pictures begin with a long preamble.
                    connection.bytes(of: file.path, session: session, offset: 0, limit: 1 << 20) { more in
                        if let more, let size = TelegramFileFacts.dimensions(of: more.data, whole: more.total <= Int64(more.data.count)) {
                            (facts.width, facts.height) = size
                        }
                        done(facts)
                    }
                } else {
                    done(facts)
                }
            } else if type.hasPrefix("video/") {
                if let info = TelegramFileFacts.videoDimensionsAndSeconds(in: found.data) {
                    facts.video = true
                    facts.width = info.width
                    facts.height = info.height
                    facts.seconds = info.seconds
                    done(facts)
                } else if found.total > Int64(found.data.count) {
                    let tailSize = Int64(256 << 10)
                    let tailOffset = max(0, found.total - tailSize)
                    connection.bytes(of: file.path, session: session, offset: tailOffset, limit: Int(tailSize)) { tail in
                        if let tail, let info = TelegramFileFacts.videoDimensionsAndSeconds(in: tail.data) {
                            facts.video = true
                            facts.width = info.width
                            facts.height = info.height
                            facts.seconds = info.seconds
                        }
                        done(facts)
                    }
                } else {
                    done(facts)
                }
            } else if TelegramFileFacts.isVoice(type: type, name: file.name) {
                if found.total <= Int64(found.data.count) {
                    facts.seconds = TelegramFileFacts.audioSeconds(in: found.data)
                    done(facts)
                } else if let seconds = TelegramFileFacts.audioSeconds(in: found.data) {
                    facts.seconds = seconds
                    done(facts)
                } else {
                    connection.bytes(of: file.path, session: session, offset: found.total - Int64(head), limit: head) { tail in
                        facts.seconds = tail.flatMap { TelegramFileFacts.audioSeconds(in: $0.data) }
                        done(facts)
                    }
                }
            } else {
                done(facts)
            }
        }
    }

    private func save() {
        guard let url = self.url else {
            return
        }
        let stored = self.stored
        self.writing.async {
            let waiting = self.unwritten != nil
            self.unwritten = stored
            if waiting {
                return
            }
            self.writing.asyncAfter(deadline: .now() + 0.3) {
                self.write(to: url)
            }
        }
    }

    private func write(to url: URL) {
        if let stored = self.unwritten, let data = try? JSONEncoder().encode(stored) {
            TelegramKept.write(data, to: url)
        }
        self.unwritten = nil
    }

    /// Waits until what is known is written.
    func finish() {
        guard let url = self.url else {
            return
        }
        self.writing.sync {
            self.write(to: url)
        }
    }

    /// Writes what waits, and nothing after it: a computer that is forgotten
    /// has its folder deleted next.
    func close() {
        self.finish()
        self.url = nil
    }

    // MARK: What Telegram is told of a file

    /// A file as the media of a message; nil until its facts are known.
    func media(_ file: TelegramFile, session: String, date: Int32) -> (media: Api.MessageMedia, kind: TelegramFileFacts.Kind)? {
        guard let facts = self.facts[file.path] else {
            return nil
        }
        let kind = facts.kind(named: file.name)
        return (TelegramFiles.media(facts, kind: kind, name: file.name, id: self.id(of: file.path), reference: self.reference(session: session, path: file.path), date: date), kind)
    }

    static func media(_ facts: TelegramFileFacts, kind: TelegramFileFacts.Kind, name: String, id: Int64, reference: Data, date: Int32) -> Api.MessageMedia {
        if kind == .photo {
            let size = Api.PhotoSize.photoSize(.init(type: "y", w: facts.width, h: facts.height, size: Int32(clamping: facts.size)))
            return .messageMediaPhoto(.init(flags: bits(0), photo: .photo(.init(flags: 0, id: id, accessHash: 1, fileReference: Buffer(data: reference), date: date, sizes: [size], videoSizes: nil, dcId: 2)), ttlSeconds: nil, video: nil))
        }
        var attributes: [Api.DocumentAttribute] = []
        var flags = bits(0)
        switch kind {
        case .voice:
            attributes.append(.documentAttributeAudio(.init(flags: bits(10) | (facts.waveform == nil ? 0 : bits(2)), duration: facts.seconds ?? 0, title: nil, performer: nil, waveform: facts.waveform.map { Buffer(data: $0) })))
            flags |= bits(8)
        case .video:
            attributes.append(.documentAttributeVideo(.init(flags: bits(1), duration: Double(facts.seconds ?? 0), w: facts.width, h: facts.height, preloadPrefixSize: nil, videoStartTs: nil, videoCodec: nil)))
            attributes.append(.documentAttributeFilename(.init(fileName: name)))
            flags |= bits(6)
        case .photo, .file:
            if facts.width > 0 && facts.height > 0 {
                attributes.append(.documentAttributeImageSize(.init(w: facts.width, h: facts.height)))
            }
            attributes.append(.documentAttributeFilename(.init(fileName: name)))
        }
        var thumbs: [Api.PhotoSize]?
        if let thumb = facts.thumb, let size = TelegramFileFacts.dimensions(of: thumb) {
            thumbs = [.photoCachedSize(.init(type: "m", w: size.width, h: size.height, bytes: Buffer(data: thumb)))]
        }
        return .messageMediaDocument(.init(flags: flags, document: .document(.init(flags: thumbs == nil ? 0 : bits(0), id: id, accessHash: 1, fileReference: Buffer(data: reference), date: date, mimeType: facts.type, size: facts.size, thumbs: thumbs, videoThumbs: nil, dcId: 2, attributes: attributes)), altDocuments: nil, videoCover: nil, videoTimestamp: nil, ttlSeconds: nil))
    }

}

/// The files Telegram is uploading, before a message says where they go.
final class TelegramUploads {
    /// What a computer takes: of one file, and with one message all of them together, and how many.
    static let limit = 32 << 20
    static let limitTogether = 64 << 20
    static let count = 20

    private var parts: [Int64: [Int32: Data]] = [:]
    private var partsSize: [Int64: Int] = [:]
    private var staged: [Int64: TelegramUpload] = [:]

    /// Keeps one part of a file Telegram uploads; false once the file is
    /// more than the computer takes, which `exceeded` is told once.
    func keep(part: Int32, of file: Int64, _ bytes: Data, exceeded: () -> Void) -> Bool {
        let before = self.partsSize[file] ?? 0
        let size = before + bytes.count
        self.partsSize[file] = size
        if size > TelegramUploads.limit {
            self.parts[file] = nil
            if before <= TelegramUploads.limit {
                exceeded()
            }
            return false
        }
        self.parts[file, default: [:]][part] = bytes
        return true
    }

    private func take(_ file: Api.InputFile) -> (name: String, data: Data)? {
        let id: Int64
        let name: String
        switch file {
        case let .inputFile(data):
            id = data.id
            name = data.name
        case let .inputFileBig(data):
            id = data.id
            name = data.name
        default:
            return nil
        }
        self.partsSize[id] = nil
        guard let parts = self.parts.removeValue(forKey: id) else {
            return nil
        }
        var whole = Data()
        for index in parts.keys.sorted() {
            whole.append(parts[index]!)
        }
        return (name, whole)
    }

    /// The file a message is sent with: one just uploaded, or one handed in
    /// before (`stage`) and named by its id.
    func upload(_ media: Api.InputMedia) -> TelegramUpload? {
        switch media {
        case let .inputMediaUploadedPhoto(data):
            guard let file = self.take(data.file) else {
                return nil
            }
            var facts = TelegramFileFacts(size: Int64(file.data.count), type: "image/jpeg")
            if let size = TelegramFileFacts.dimensions(of: file.data) {
                (facts.width, facts.height) = size
            }
            return TelegramUpload(name: "", data: file.data, facts: facts)
        case let .inputMediaUploadedDocument(data):
            guard let file = self.take(data.file) else {
                return nil
            }
            var name = file.name
            var facts = TelegramFileFacts(size: Int64(file.data.count), type: data.mimeType)
            var voice = false
            for attribute in data.attributes {
                switch attribute {
                case let .documentAttributeFilename(value):
                    name = value.fileName
                case let .documentAttributeAudio(value):
                    voice = value.flags & (1 << 10) != 0
                    facts.seconds = value.duration
                    facts.waveform = value.waveform?.makeData()
                case let .documentAttributeVideo(value):
                    facts.video = true
                    facts.seconds = Int32(value.duration.rounded())
                    (facts.width, facts.height) = (value.w, value.h)
                case let .documentAttributeImageSize(value):
                    (facts.width, facts.height) = (value.w, value.h)
                default:
                    break
                }
            }
            if voice {
                if file.data.count >= 8, file.data.subdata(in: 4 ..< 8) == Data("ftyp".utf8) {
                    facts.type = "audio/mp4"
                    let ext = (name as NSString).pathExtension.lowercased()
                    if name.isEmpty || ext.isEmpty || ["ogg", "oga", "opus"].contains(ext) {
                        let base = (name as NSString).deletingPathExtension
                        name = (base.isEmpty ? "voice" : base) + ".m4a"
                    }
                } else if file.data.count >= 4, file.data.starts(with: Data("RIFF".utf8)) {
                    facts.type = "audio/wav"
                    let ext = (name as NSString).pathExtension.lowercased()
                    if name.isEmpty || ext.isEmpty || ["ogg", "oga", "opus"].contains(ext) {
                        let base = (name as NSString).deletingPathExtension
                        name = (base.isEmpty ? "voice" : base) + ".wav"
                    }
                }
            }
            if facts.type.hasPrefix("image/") && facts.width == 0, let size = TelegramFileFacts.dimensions(of: file.data) {
                (facts.width, facts.height) = size
            }
            // Telegram uploads a file's small picture beside it and has it back with the file.
            if let thumb = data.thumb, let small = self.take(thumb) {
                facts.thumb = small.data
            }
            // Telegram sends a document for what the person sent as a file.
            if facts.video != true && !voice {
                facts.file = true
            }
            return TelegramUpload(name: name, data: file.data, facts: facts)
        case let .inputMediaPhoto(data):
            if case let .inputPhoto(photo) = data.id {
                return self.staged.removeValue(forKey: photo.id)
            }
            return nil
        case let .inputMediaDocument(data):
            if case let .inputDocument(document) = data.id {
                return self.staged.removeValue(forKey: document.id)
            }
            return nil
        default:
            return nil
        }
    }

    /// Holds a file for the message that will name it, as Telegram uploads
    /// the files of an album before it sends them.
    func stage(_ upload: TelegramUpload) -> Api.MessageMedia {
        let id = Int64.random(in: 1 ... Int64.max)
        self.staged[id] = upload
        return TelegramFiles.media(upload.facts, kind: upload.facts.kind(named: upload.name), name: upload.name, id: id, reference: Data(), date: Int32(Date().timeIntervalSince1970))
    }
}

private func value(_ object: TLObjectBacked) -> TelegramAnswer {
    return .value(TelegramResponse.data(object))
}

/// A file named by an id that is not held here was sent before: Telegram
/// remembers what it sent and names it again. The error is the one that has
/// it upload the file anew; for one of several sent together it says which,
/// as Telegram reads the place out of it.
private func refusal(_ media: Api.InputMedia, at place: Int? = nil) -> TelegramAnswer {
    switch media {
    case .inputMediaPhoto, .inputMediaDocument:
        return .error(400, place.map { "FILE_REFERENCE_\($0)_EXPIRED" } ?? "FILE_REFERENCE_EXPIRED")
    default:
        return .error(400, "MEDIA_INVALID")
    }
}

/// The profile photos of the agents the person gave a picture. The app draws
/// them (`draw`): such an agent has a picture on its computer, and no file.
enum TelegramAgentPhotos {
    static let side: Int32 = 640
    static var draw: ((_ user: Int64, _ side: Int32) -> Data?)?
    private static let drawn = NSCache<NSString, NSData>()

    static func photo(of agent: TelegramWorld.Agent) -> Api.Photo? {
        guard let id = agent.photo else {
            return nil
        }
        let size = Api.PhotoSize.photoSize(.init(type: "x", w: self.side, h: self.side, size: Int32(self.picture(of: agent, small: false)?.count ?? 0)))
        return .photo(.init(flags: 0, id: id, accessHash: 1, fileReference: Buffer(data: Data()), date: 0, sizes: [size], videoSizes: nil, dcId: 2))
    }

    /// The bytes of a photo Telegram asks for by its peer or its number.
    static func picture(at location: Api.InputFileLocation, of agents: [TelegramWorld.Agent]) -> Data? {
        switch location {
        case let .inputPeerPhotoFileLocation(data):
            guard case let .inputPeerUser(peer) = data.peer, let agent = agents.first(where: { $0.user == peer.userId }) else {
                return nil
            }
            return self.picture(of: agent, small: data.flags & 1 == 0)
        case let .inputPhotoFileLocation(data):
            return agents.first(where: { $0.photo == data.id }).flatMap { self.picture(of: $0, small: false) }
        default:
            return nil
        }
    }

    private static func picture(of agent: TelegramWorld.Agent, small: Bool) -> Data? {
        guard let id = agent.photo else {
            return nil
        }
        let side = small ? self.side / 4 : self.side
        let key = "\(id) \(side)" as NSString
        if let held = self.drawn.object(forKey: key) {
            return held as Data
        }
        let made = self.draw?(agent.user, side)
        if let made {
            self.drawn.setObject(made as NSData, forKey: key)
        }
        return made
    }
}

/// Files: Telegram uploads one in parts and sends a message naming it, and
/// reads one in parts where a message carries it. The computer keeps the
/// files, so a file sent is handed to it with the message, and a file read
/// is read from it.
extension TelegramServer {
    func registerMedia() {
        let catalogue = self.catalogue
        let part: Handler = { request, reply in
            guard let bytes = request["bytes"] as? Data, catalogue.uploads.keep(part: request.int32("file_part"), of: request.int64("file_id"), bytes, exceeded: {
                catalogue.tell(TelegramServer.tooLarge)
            }) else {
                reply(.error(400, "FILE_PARTS_INVALID"))
                return
            }
            reply(value(Api.Bool.boolTrue))
        }
        self.on("upload.saveFilePart", part)
        self.on("upload.saveBigFilePart", part)

        self.on("messages.uploadMedia") { request, reply in
            guard let media = request["media"] as? Api.InputMedia else {
                reply(.error(400, "MEDIA_INVALID"))
                return
            }
            guard let upload = catalogue.uploads.upload(media) else {
                reply(refusal(media))
                return
            }
            reply(value(catalogue.uploads.stage(upload)))
        }
        self.on("messages.sendMedia") { [weak self] request, reply in
            guard let media = request["media"] as? Api.InputMedia else {
                reply(.error(400, "MEDIA_INVALID"))
                return
            }
            guard let upload = catalogue.uploads.upload(media) else {
                reply(refusal(media))
                return
            }
            self?.deliver(request, text: request.written, files: [upload], randoms: [request.int64("random_id")], reply: reply)
        }
        self.on("messages.sendMultiMedia") { [weak self] request, reply in
            var uploads: [TelegramUpload] = []
            var randoms: [Int64] = []
            var captions: [String] = []
            for item in (request["multi_media"] as? [Any]) ?? [] {
                guard let item = item as? Api.InputSingleMedia, case let .inputSingleMedia(data) = item else {
                    reply(.error(400, "MEDIA_INVALID"))
                    return
                }
                guard let upload = catalogue.uploads.upload(data.media) else {
                    reply(refusal(data.media, at: uploads.count))
                    return
                }
                uploads.append(upload)
                randoms.append(data.randomId)
                if !data.message.isEmpty {
                    captions.append(TelegramWritten.markdown(data.message, data.entities ?? []))
                }
            }
            if uploads.isEmpty {
                reply(.error(400, "MEDIA_EMPTY"))
                return
            }
            self?.deliver(request, text: captions.joined(separator: "\n"), files: uploads, randoms: randoms, reply: reply)
        }

        self.on("photos.getUserPhotos") { request in
            var photos: [Api.Photo] = []
            var users: [Api.User] = []
            if case let .inputUser(data)? = request["user_id"] as? Api.InputUser, let agent = catalogue.agents.first(where: { $0.user == data.userId }) {
                users.append(TelegramWorld.user(agent))
                if request.int32("offset") <= 0, let photo = TelegramAgentPhotos.photo(of: agent) {
                    photos.append(photo)
                }
            }
            return value(Api.photos.Photos.photos(.init(photos: photos, users: users)))
        }

        self.on("upload.getFile") { request, reply in
            if let location = request["location"] as? Api.InputFileLocation, let picture = TelegramAgentPhotos.picture(at: location, of: catalogue.agents) {
                let start = min(max(0, Int(request.int64("offset"))), picture.count)
                let part = picture.subdata(in: start ..< min(picture.count, start + max(0, Int(request.int32("limit")))))
                reply(value(Api.upload.File.file(.init(type: .fileJpeg, mtime: 0, bytes: Buffer(data: part)))))
                return
            }
            var reference: Data?
            if let location = request["location"] as? Api.InputFileLocation {
                switch location {
                case let .inputPhotoFileLocation(data):
                    reference = data.fileReference.makeData()
                case let .inputDocumentFileLocation(data):
                    reference = data.fileReference.makeData()
                default:
                    break
                }
            }
            guard let place = reference.flatMap(TelegramFiles.place) else {
                reply(.error(400, "LOCATION_INVALID"))
                return
            }
            // Of a computer the phone does not show there is nothing to read.
            let world = catalogue.worlds.first(where: { $0.computer.id == place.computer })
                ?? (place.computer == nil ? catalogue.worlds.first(where: { $0.chats[place.session] != nil }) : nil)
            guard let world else {
                reply(.error(400, "LOCATION_INVALID"))
                return
            }
            world.connection.bytes(of: place.path, session: place.session, offset: request.int64("offset"), limit: Int(request.int32("limit"))) { found in
                guard let found else {
                    reply(.error(400, "LOCATION_INVALID"))
                    return
                }
                let type: Api.storage.FileType
                switch found.type {
                case "image/jpeg":
                    type = .fileJpeg
                case "image/png":
                    type = .filePng
                default:
                    type = .fileUnknown
                }
                reply(value(Api.upload.File.file(.init(type: type, mtime: 0, bytes: Buffer(data: found.data)))))
            }
        }
    }
}
