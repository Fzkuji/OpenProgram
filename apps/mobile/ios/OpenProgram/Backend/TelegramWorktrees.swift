import Foundation

/// Where the turns of a chat's branch run, as the Web composer says it
/// (`worktree-chip.tsx`): a git worktree of the branch's own, or the folder of
/// the chat (`name` is empty).
struct TelegramWorktree: Equatable {
    let name: String
    let path: String
    let branch: String
    /// The repository the folder is in.
    let repository: String

    /// `branchWorktree` of `worktree-model.ts`, of the open ones. A worktree of
    /// the whole chat serves a branch that has none.
    init?(_ data: [String: Any], branch: String?) {
        let open = (data["worktrees"] as? [[String: Any]] ?? []).filter {
            ($0["parent_job"] as? String ?? "").isEmpty && ["active", "committing", "errored"].contains($0["status"] as? String)
        }.sorted { ($0["created_at"] as? Double ?? 0) > ($1["created_at"] as? Double ?? 0) }
        func first(of branch: String) -> [String: Any]? {
            return open.first { $0["parent_branch"] as? String ?? "" == branch }
        }
        if let row = first(of: branch ?? "") ?? first(of: "") {
            self.path = row["worktree_path"] as? String ?? ""
            self.branch = row["branch_name"] as? String ?? ""
            self.repository = row["source_repo"] as? String ?? ""
            let named = [self.branch, self.path].first(where: { !$0.isEmpty }) ?? row["id"] as? String ?? ""
            self.name = named.split(separator: "/").last.map(String.init) ?? named
        } else if let repository = data["source_repo"] as? String, !repository.isEmpty {
            (self.name, self.path, self.branch, self.repository) = ("", "", "", repository)
        } else {
            return nil
        }
    }
}

extension TelegramWorld {
    /// Reads where the chat's turns run: as it comes on the screen, and when the
    /// computer says that a worktree of it changed.
    func readWorktrees(of chat: Chat, changed: (() -> Void)? = nil) {
        guard !self.isDemo, !chat.local else {
            return
        }
        self.requestByType(["action": "session_worktrees", "session_id": chat.id], expecting: "session_worktrees", where: { [id = chat.id] in
            ($0 as? [String: Any])?["session_id"] as? String == id
        }) { [weak chat] data in
            if let chat, let data = data as? [String: Any] {
                chat.worktrees = data
                self.showWorktree(of: chat)
                changed?()
            }
        }
    }

    /// Each branch runs in its own.
    func showWorktree(of chat: Chat) {
        chat.settings.worktree = TelegramWorktree(chat.worktrees, branch: chat.branch)
    }
}
