import Foundation

/// Quotes in what the person writes. The computer keeps them as Markdown does,
/// `> ` before each line; Telegram as a text with the ranges that are quotes.
enum TelegramQuotes {
    /// The most characters of a message a reply to it repeats: Telegram's own limit for a quote.
    static let limit = 1024

    static func quote(_ words: String) -> String {
        let words = words.trimmingCharacters(in: .whitespacesAndNewlines)
        let shown = words.count > self.limit ? words.prefix(self.limit) + "…" : words
        return shown.components(separatedBy: "\n").map { $0.isEmpty ? ">" : "> " + $0 }.joined(separator: "\n")
    }

    /// Markdown as Telegram's text and its quotes, without the marks of them
    /// and the blank line that ends each.
    static func read(_ markdown: String) -> (text: String, quotes: [NSRange]) {
        guard markdown.hasPrefix(">") || markdown.contains("\n>") else {
            return (markdown, [])
        }
        var lines: [String] = []
        var quotes: [NSRange] = []
        var length = 0
        var begun: Int?
        func end() {
            if let start = begun {
                quotes.append(NSRange(location: start, length: length - 1 - start))
                begun = nil
            }
        }
        for line in markdown.components(separatedBy: "\n") {
            var words = line
            if line == ">" || line.hasPrefix("> ") {
                words = String(line.dropFirst(2))
                begun = begun ?? length
            } else if begun != nil {
                end()
                if line.isEmpty {
                    continue
                }
            }
            lines.append(words)
            length += words.utf16.count + 1
        }
        end()
        return (lines.joined(separator: "\n"), quotes)
    }
}
