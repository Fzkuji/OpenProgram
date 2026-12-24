import Foundation

/// What is finished of a Markdown text that is still being written. Its
/// beginning up to a blank line stays as it is, so it is read once, and only
/// what follows is read again with every part that arrives.
enum TelegramPassage {
    /// The length in UTF-8 of the finished beginning. A blank line ends a
    /// block outside a fence of code, unless what follows goes on with a list
    /// or is indented.
    static func finished(_ text: String) -> Int {
        var end = 0
        var offset = 0
        var fence: (mark: Character, length: Int)?
        var afterBlank = false
        for line in text.split(separator: "\n", omittingEmptySubsequences: false) {
            let words = line.drop(while: { $0 == " " })
            if let open = fence {
                let closing = words.prefix(while: { $0 == open.mark })
                if closing.count >= open.length, words.dropFirst(closing.count).allSatisfy(\.isWhitespace) {
                    fence = nil
                }
            } else if words.allSatisfy(\.isWhitespace) {
                afterBlank = true
            } else {
                if afterBlank, line.first != " ", line.first != "\t", !self.isItem(line) {
                    end = offset
                }
                if let mark = words.first, mark == "`" || mark == "~", case let length = words.prefix(while: { $0 == mark }).count, length >= 3 {
                    fence = (mark, length)
                }
                afterBlank = false
            }
            offset += line.utf8.count + 1
        }
        return end
    }

    /// Whether a line begins an item of a list, as `- ` or `12. ` does. The
    /// number alone may still become one.
    private static func isItem(_ line: Substring) -> Bool {
        let number = line.prefix(while: \.isNumber)
        let rest = line.dropFirst(number.count)
        let mark = rest.first
        if number.isEmpty {
            return (mark == "-" || mark == "*" || mark == "+") && (rest.dropFirst().first ?? " ") == " "
        }
        return mark == nil || (mark == "." || mark == ")") && (rest.dropFirst().first ?? " ") == " "
    }
}
