import Foundation
import TelegramApi

/// What the person wrote, as the computer reads it. A conversation there holds
/// plain Markdown. Telegram sends a text and, beside it, which parts of it carry
/// a format chosen from the message box's Format menu, so those are written back
/// as Markdown marks. A text without a format goes as it was typed or pasted,
/// character for character.
enum TelegramWritten {
    private struct Mark {
        let range: Range<Int>
        let open: String
        let close: String
        var isCode = false
    }

    private struct Block {
        let range: Range<Int>
        /// The language of a code block; nil for a quotation.
        let language: String?
    }

    /// `text` with the formats in `entities`. What Telegram finds by itself, as an
    /// address, a mention or a command, is no format and stays the text it is.
    static func markdown(_ text: String, _ entities: [Api.MessageEntity]) -> String {
        let units = Array(text.utf16)
        var marks: [Mark] = []
        var blocks: [Block] = []
        func range(_ offset: Int32, _ length: Int32) -> Range<Int> {
            let start = min(max(0, Int(offset)), units.count)
            return start ..< min(max(start, start + Int(length)), units.count)
        }
        func block(_ offset: Int32, _ length: Int32, _ language: String?) {
            var range = range(offset, length)
            while let last = range.last, units[last] == newline {
                range = range.lowerBound ..< last
            }
            if !range.isEmpty {
                blocks.append(Block(range: range, language: language))
            }
        }
        for entity in entities {
            switch entity {
            case let .messageEntityBold(data):
                marks.append(Mark(range: range(data.offset, data.length), open: "**", close: "**"))
            case let .messageEntityItalic(data):
                marks.append(Mark(range: range(data.offset, data.length), open: "*", close: "*"))
            case let .messageEntityStrike(data):
                marks.append(Mark(range: range(data.offset, data.length), open: "~~", close: "~~"))
            case let .messageEntityTextUrl(data):
                let bare = data.url.rangeOfCharacter(from: CharacterSet(charactersIn: " ()<>")) == nil
                marks.append(Mark(range: range(data.offset, data.length), open: "[", close: bare ? "](\(data.url))" : "](<\(data.url)>)"))
            case let .messageEntityCode(data):
                let range = range(data.offset, data.length)
                let code = string(units[range])
                if code.contains("\n") {
                    block(data.offset, data.length, "")
                } else {
                    let fence = String(repeating: "`", count: longestRun(of: "`", in: code) + 1)
                    let space = code.hasPrefix("`") || code.hasSuffix("`") ? " " : ""
                    marks.append(Mark(range: range, open: fence + space, close: space + fence, isCode: true))
                }
            case let .messageEntityPre(data):
                block(data.offset, data.length, data.language)
            case let .messageEntityBlockquote(data):
                block(data.offset, data.length, nil)
            default:
                break
            }
        }
        if marks.isEmpty && blocks.isEmpty {
            return text
        }
        // Inside code a mark is a character like any other.
        let code = marks.filter(\.isCode).map(\.range) + blocks.filter { $0.language != nil }.map(\.range)
        marks.removeAll { mark in
            !mark.isCode && code.contains { mark.range.overlaps($0) && !(mark.range.lowerBound <= $0.lowerBound && mark.range.upperBound >= $0.upperBound) }
        }
        return self.lines(units, blocks).map { line in
            // An empty line of a quotation has its mark alone.
            line.range.isEmpty && !line.isCode && line.prefix == "> " ? ">" : line.prefix + (line.isCode ? string(units[line.range]) : self.inline(units, line.range, marks))
        }.joined(separator: "\n")
    }

    private static let newline = UInt16(10)

    private struct Line {
        let range: Range<Int>
        let prefix: String
        var isCode = false
    }

    /// The lines of the text: a block begins and ends one, in a code block stand
    /// its fences too, and a line in a quotation begins with its mark.
    private static func lines(_ units: [UInt16], _ blocks: [Block]) -> [Line] {
        var ends = Set(units.indices.filter { units[$0] == newline })
        let breaks = Set(blocks.flatMap { [$0.range.lowerBound, $0.range.upperBound] }).filter { $0 > 0 && $0 < units.count && units[$0] != newline && units[$0 - 1] != newline }
        ends.formUnion(breaks)
        var result: [Line] = []
        var quoted: Int?
        var fenced: Int?
        var fence = ""
        var start = 0
        for end in ends.sorted() + [units.count] {
            let inside = blocks.indices.filter { blocks[$0].range.contains(start) || (blocks[$0].range.lowerBound <= start && end < blocks[$0].range.upperBound) }
            let quote = inside.first { blocks[$0].language == nil }
            let code = inside.first { blocks[$0].language != nil }
            if let open = fenced, open != code {
                result.append(Line(range: 0 ..< 0, prefix: (quoted == nil ? "" : "> ") + fence))
                fenced = nil
            }
            if quoted != nil, quoted != quote, start < end {
                // Without an empty line what follows would still be quoted.
                result.append(Line(range: 0 ..< 0, prefix: ""))
            }
            quoted = quote
            let prefix = quote == nil ? "" : "> "
            if let code, fenced == nil {
                fence = String(repeating: "`", count: max(3, longestRun(of: "`", in: string(units[blocks[code].range])) + 1))
                result.append(Line(range: 0 ..< 0, prefix: prefix + fence + (blocks[code].language ?? "")))
                fenced = code
            }
            result.append(Line(range: start ..< end, prefix: prefix, isCode: code != nil))
            start = breaks.contains(end) ? end : end + 1
        }
        if fenced != nil {
            result.append(Line(range: 0 ..< 0, prefix: (quoted == nil ? "" : "> ") + fence))
        }
        return result
    }

    /// One line with the marks that stand in it, the later within the earlier.
    /// A mark stands at a word: with a space beside it, it would be read as text.
    private static func inline(_ units: [UInt16], _ line: Range<Int>, _ marks: [Mark]) -> String {
        let standing: [Mark] = marks.compactMap { mark in
            var range = mark.range.clamped(to: line)
            while let first = range.first, !mark.isCode, isSpace(units[first]) {
                range = first + 1 ..< range.upperBound
            }
            while let last = range.last, !mark.isCode, isSpace(units[last]) {
                range = range.lowerBound ..< last
            }
            return range.isEmpty ? nil : Mark(range: range, open: mark.open, close: mark.close, isCode: mark.isCode)
        }.enumerated().sorted { one, other in
            let (a, b) = (one.element.range, other.element.range)
            // Nothing stands within code, so of two over the same words it comes last.
            return (a.lowerBound, -a.upperBound, one.element.isCode ? 1 : 0, one.offset) < (b.lowerBound, -b.upperBound, other.element.isCode ? 1 : 0, other.offset)
        }.map(\.element)
        var result = ""
        var open: [Mark] = []
        var written = line.lowerBound
        func write(upTo end: Int) {
            result += string(units[written ..< end])
            written = end
        }
        func close(at place: Int) {
            while let first = open.map(\.range.upperBound).min(), first <= place {
                write(upTo: first)
                // One that reaches beyond the mark around it ends with it.
                while open.contains(where: { $0.range.upperBound == first }) {
                    result += open.removeLast().close
                }
            }
        }
        for mark in standing {
            close(at: mark.range.lowerBound)
            write(upTo: mark.range.lowerBound)
            result += mark.open
            open.append(mark)
        }
        close(at: line.upperBound)
        write(upTo: line.upperBound)
        return result
    }

    private static func isSpace(_ unit: UInt16) -> Bool {
        return Unicode.Scalar(unit).map(CharacterSet.whitespaces.contains) ?? false
    }

    private static func string(_ units: ArraySlice<UInt16>) -> String {
        return String(decoding: units, as: UTF16.self)
    }

    private static func longestRun(of character: Character, in text: String) -> Int {
        var (longest, run) = (0, 0)
        for next in text {
            run = next == character ? run + 1 : 0
            longest = max(longest, run)
        }
        return longest
    }
}

extension TelegramRequest {
    /// The text of a message this call sends, or of the files it sends.
    var written: String {
        return TelegramWritten.markdown(self.string("message"), (self["entities"] as? [Any] ?? []).compactMap { $0 as? Api.MessageEntity })
    }
}
