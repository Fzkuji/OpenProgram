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
            self.connection.http("/api/chat/edit", body: [
                "session_id": chat.id,
                "msg_id": row.id,
                "content": (kept.markers + [text]).filter { !$0.isEmpty }.joined(separator: "\n\n"),
                "attachments": kept.pictures,
                "client_request_id": UUID().uuidString.lowercased(),
            ]) { [weak self, weak chat] value in
                guard let answer = value as? [String: Any] else {
                    completion(zh ? "电脑没有确认这次修改，请查看对话后再试。" : "The computer did not confirm the change. Look at the chat before you try again.")
                    return
                }
                if answer["error"] != nil || answer["detail"] != nil {
                    completion(AppLanguage.reason(answer).map { (zh ? "消息没有修改：" : "The message was not changed: ") + $0 } ?? (zh ? "消息没有修改。" : "The message was not changed."))
                    return
                }
                completion(nil)
                if let self, let chat {
                    self.refresh(chat)
                }
            }
        }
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
