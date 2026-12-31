import Foundation

extension TelegramWorld {
    /// What a reply to the message `id` begins with: the words the person
    /// marked in it, or its own. Nil for one that is no row of the chat.
    func quote(of id: Int32, words: String?, in chat: Chat, _ side: Side) -> String? {
        guard let row = self.messages(of: chat, side).first(where: { $0.id == id })?.row else {
            return nil
        }
        let marked = words?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        let own = row.content.isEmpty ? row.files.map(\.name).joined(separator: "\n") : row.content
        let quoted = marked.isEmpty ? own : marked
        return quoted.isEmpty ? nil : TelegramQuotes.quote(quoted)
    }

    /// Sends a message of the person's again with other words, in its place on
    /// a new branch (`POST /api/chat/edit`), with the files it had. `completion`
    /// gets why not, or nil once the computer has taken it.
    func edit(_ chat: Chat, _ row: Row?, text: String, withFile: Bool, completion: @escaping (String?) -> Void) {
        let zh = AppLanguage.isChinese
        guard !self.isDemo else {
            completion(zh ? "演示模式下不能编辑消息。" : "Messages cannot be edited in demo mode.")
            return
        }
        // One the computer has not named yet cannot be asked for by name.
        guard let row, row.source != nil else {
            completion(zh ? "电脑还没有这条消息，请稍后再编辑。" : "The computer does not have this message yet. Edit it later.")
            return
        }
        guard !withFile else {
            completion(zh ? "可以修改消息的文字，不能更换它的文件。" : "The words of a message can be changed, not its file.")
            return
        }
        guard !chat.runActive else {
            completion(zh ? "Agent 正在回复。请等它结束或停止后再编辑。" : "The agent is replying. Edit the message when it has finished, or stop it first.")
            return
        }
        let raw = chat.transcript.turns.lazy.flatMap(\.rows).first(where: { $0.id == row.id })?.content.value ?? ""
        self.keep(TelegramMarkers.markers(in: raw), of: chat) { [weak self, weak chat] kept in
            guard let self, let chat, let kept else {
                completion(zh ? "无法从电脑读取这条消息的图片，消息没有修改。" : "The pictures of this message could not be read from the computer. It was not changed.")
                return
            }
            self.ask("/api/chat/edit", [
                "msg_id": row.id,
                "content": (kept.markers + [text]).filter { !$0.isEmpty }.joined(separator: "\n\n"),
                "attachments": kept.pictures,
                "client_request_id": UUID().uuidString.lowercased(),
            ], of: chat, refused: zh ? "消息没有修改" : "The message was not changed", completion: completion)
        }
    }

    /// Has the computer change which messages the chat shows, and reads it.
    /// `completion` gets why it did not, beginning with `refused`, or nil.
    private func ask(_ path: String, _ body: [String: Any], of chat: Chat, refused: String, completion: @escaping (String?) -> Void) {
        let zh = AppLanguage.isChinese
        self.connection.http(path, body: body.merging(["session_id": chat.id]) { $1 }) { [weak self, weak chat] value in
            guard let answer = value as? [String: Any] else {
                completion(zh ? "电脑没有确认这次修改，请查看对话后再试。" : "The computer did not confirm the change. Look at the chat before you try again.")
                return
            }
            if answer["error"] != nil || answer["detail"] != nil {
                completion(AppLanguage.reason(answer).map { refused + (zh ? "：" : ": ") + $0 } ?? refused + (zh ? "。" : "."))
                return
            }
            completion(nil)
            if let self, let chat {
                self.refresh(chat)
            }
        }
    }

    /// The row is a reply the agent can write anew: another version of it.
    func canRegenerate(_ row: Row?, in chat: Chat) -> Bool {
        return !self.isDemo && row?.role == "assistant" && row?.source != nil && !chat.runActive && self.connected
    }

    func regenerate(_ row: Row, in chat: Chat, completion: @escaping (String?) -> Void) {
        self.ask("/api/chat/retry", ["msg_id": row.id, "client_request_id": UUID().uuidString.lowercased()], of: chat,
                 refused: AppLanguage.isChinese ? "没有重新生成回复" : "The reply was not regenerated", completion: completion)
    }

    /// The versions a message of the chat has. A reply that was regenerated has
    /// those of the question it answers.
    struct Versions: Equatable {
        /// From 1.
        let index: Int
        let total: Int
        /// The messages the computer shows the neighbours by.
        let previous: String?
        let next: String?
    }

    func versions(_ row: Row?, in chat: Chat) -> Versions? {
        guard !self.isDemo, let row, let turn = chat.transcript.turns.last(where: { $0.rows.contains(where: { $0.id == row.id }) }) else {
            return nil
        }
        let rows = turn.rows.filter { $0.id == row.id } + turn.rows.prefix(1)
        return rows.lazy.map(\.fields).compactMap { fields -> Versions? in
            guard let index = fields["siblingIndex"] as? Int, let total = fields["siblingTotal"] as? Int, total > 1 else {
                return nil
            }
            return Versions(index: index, total: total, previous: fields["prevSiblingId"] as? String, next: fields["nextSiblingId"] as? String)
        }.first
    }

    func show(version id: String, in chat: Chat, completion: @escaping (String?) -> Void) {
        self.ask("/api/chat/checkout", ["msg_id": id], of: chat,
                 refused: AppLanguage.isChinese ? "没有切换到另一个版本" : "The other version is not shown", completion: completion)
    }

    /// The files of a message, to go with its new words: a picture a model
    /// reads is handed to it again, any other file is named by its marker.
    private func keep(_ files: [(file: TelegramFile, marker: String)], of chat: Chat, completion: @escaping ((markers: [String], pictures: [[String: Any]])?) -> Void) {
        var markers: [String] = []
        var pictures: [[String: Any]] = []
        func next(_ at: Int) {
            guard at < files.count else {
                completion((markers, pictures))
                return
            }
            let (file, marker) = files[at]
            guard ["png", "jpg", "jpeg", "webp", "gif"].contains((file.name as NSString).pathExtension.lowercased()) else {
                markers.append(marker)
                next(at + 1)
                return
            }
            self.connection.bytes(of: file.path, session: chat.id, offset: 0, limit: Self.pictureLimit) { found in
                guard let found, Int64(found.data.count) == found.total else {
                    completion(nil)
                    return
                }
                pictures.append(["type": "image", "data": found.data.base64EncodedString(), "media_type": found.type, "filename": file.name])
                next(at + 1)
            }
        }
        next(0)
    }

    private static let pictureLimit = 32 << 20
}
