import Foundation

/// What the person does with a computer's projects beside the chats in them.
extension TelegramWorld {
    struct ArchivedChat: Equatable {
        let id: String
        let title: String
        let updated: Int32
    }

    /// The chats of a project the computer has in its archive, newest first;
    /// or why they were not read.
    func archivedChats(of project: String, completion: @escaping ([ArchivedChat]?, String) -> Void) {
        guard !self.isDemo else {
            completion([], "")
            return
        }
        self.request(["action": "list_sessions", "history_version": 3, "local_only": true, "include_archived": true, "project_id": project, "fields": Self.rowFields]) { type, data in
            guard type == "sessions_list", let rows = data["rows"] as? [[String: Any]] else {
                completion(nil, Self.failure(type, data))
                return
            }
            let chats = rows.filter { $0["archived"] as? Bool == true }.compactMap { row -> ArchivedChat? in
                guard let id = row["id"] as? String else {
                    return nil
                }
                let titles = [row["title"] as? String ?? "", TelegramMarkers.line(row["preview"] as? String ?? "")]
                return ArchivedChat(id: id, title: titles.first(where: { !$0.isEmpty }) ?? Self.unnamed, updated: Int32((row["updated_at"] as? Double) ?? 0))
            }
            completion(chats.sorted(by: { $0.updated > $1.updated }), "")
        }
    }

    /// Takes a chat out of the archive: the computer's word of it puts it in
    /// its project. `completion` gets why not, or nil.
    func unarchive(_ chat: String, completion: @escaping (String?) -> Void) {
        self.request(["action": "update_session_flags", "session_id": chat, "archived": false]) { type, data in
            completion(type == "session_flags_result" && data["status"] as? String == "ok" ? nil : Self.failure(type, data))
        }
    }

    struct Folder: Equatable {
        /// As the computer names it.
        let path: String
        let folders: [String]
    }

    /// The folders in one of the computer's; `path` empty: in its home folder.
    func folders(in path: String, completion: @escaping (Folder?, String) -> Void) {
        guard !self.isDemo else {
            completion(nil, AppLanguage.isChinese ? "演示模式下不能新建项目。" : "Projects cannot be made in demo mode.")
            return
        }
        self.request(["action": "list_machine_folder", "machine_id": "local", "path": path]) { type, data in
            guard type == "machine_folder", data["ok"] as? Bool == true, let path = data["path"] as? String else {
                completion(nil, Self.failure(type, data))
                return
            }
            completion(Folder(path: path, folders: data["folders"] as? [String] ?? []), "")
        }
    }

    /// Makes a project of a folder; one the folder has already is shown again.
    /// `completion` gets why not, or nil.
    func createProject(in folder: String, completion: @escaping (String?) -> Void) {
        self.requestByType(["action": "create_project", "path": folder, "session_id": ""], expecting: "project_created") { data in
            let answer = data as? [String: Any] ?? [:]
            completion(answer["ok"] as? Bool == true ? nil : Self.failure(data == nil ? "timeout" : "", answer))
        }
    }

    private static func failure(_ type: String, _ data: [String: Any]) -> String {
        let zh = AppLanguage.isChinese
        if type == "timeout" {
            return zh ? "电脑没有回答，请稍后再试。" : "The computer did not answer. Try again later."
        }
        return AppLanguage.reason(data) ?? (zh ? "电脑没有完成这个操作。" : "The computer did not do this.")
    }
}
