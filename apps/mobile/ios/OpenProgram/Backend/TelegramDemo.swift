import Foundation

/// Interactive offline Demo mode for App Store Review and first-launch exploration.
extension TelegramWorld {
    private static var demoActiveStreams: [String: Bool] = [:]

    func loadDemoData(for computer: Computer) {
        let zh = Locale.preferredLanguages.first?.hasPrefix("zh") == true
        let now = Int32(Date().timeIntervalSince1970)

        for chat in self.chats.values {
            self.removed?(chat)
        }
        for project in self.projects {
            self.left?(project)
        }

        self.arriving = self.built
        self.computer = computer
        self.agents = [
            Agent(
                id: "assistant",
                name: zh ? "Assistant 智能助手" : "Assistant",
                about: zh ? "默认编程与研究智能体，支持代码编辑、终端命令与网页检索。" : "Default coding and research agent with file edits, shell tools, and web search.",
                user: self.identity.user(computer: computer.id, agent: "assistant"),
                alwaysOn: true
            ),
            Agent(
                id: "reviewer",
                name: zh ? "Code Reviewer 审查员" : "Code Reviewer",
                about: zh ? "专注于 Diff 审查、安全性检查与架构重构建议。" : "Focused on diff review, security audits, and architecture feedback.",
                user: self.identity.user(computer: computer.id, agent: "reviewer"),
                alwaysOn: false
            ),
        ]

        let p1Id = "demo_proj_openprogram"
        let p2Id = "demo_proj_notes"
        let c1 = self.identity.channel(computer: computer.id, project: p1Id)
        let c2 = self.identity.channel(computer: computer.id, project: p2Id)

        let chat1Id = "demo_chat_auth"
        let chat2Id = "demo_chat_ui"
        let chat3Id = "demo_chat_notes"

        self.projects = [
            Project(id: p1Id, name: "OpenProgram", channel: c1, isDefault: true, sessions: [chat1Id, chat2Id]),
            Project(id: p2Id, name: zh ? "Research Notes 研究笔记" : "Research Notes", channel: c2, isDefault: false, sessions: [chat3Id]),
        ]

        let chat1 = Chat(
            id: chat1Id,
            title: zh ? "修复登录鉴权与速率限制" : "Auth middleware & rate limits",
            preview: zh ? "等待允许写入 auth.py" : "Waiting for approval on auth.py",
            updated: now - 30,
            created: now - 3600,
            pinned: true,
            unread: true,
            agent: "assistant",
            project: p1Id
        )
        chat1.channel = c1
        chat1.topic = self.identity.topic(in: c1, of: chat1.id, begun: chat1.created)
        chat1.direct = self.identity.topic(in: TelegramIdentity.account, of: computer.id + "/" + chat1.id, begun: chat1.created)
        chat1.total = 1
        chat1.settings = Chat.ChatSettings(
            provider: "anthropic",
            model: "claude-opus-4-6",
            harness: "openprogram",
            thinkingEffort: "high",
            permissionMode: "accept_edits",
            permissionVersion: 1,
            webSearch: true,
            fastMode: false,
            sandboxEnabled: true,
            sandboxAvailable: true,
            unattended: false
        )
        chat1.turns[0] = [
            Row(id: "d1", role: "user", kind: "user", content: zh ? "帮我检查 auth.py 的速率限制逻辑，并补上单元测试。" : "Review rate limiting in auth.py and add unit tests.", date: now - 300, blocks: [], running: false),
            Row(
                id: "d2",
                role: "assistant",
                kind: "assistant",
                content: zh ? "我检查了 `auth.py`，发现 IP 限流窗口在并发请求下没有原子更新。准备修改两处文件：\n\n1. 使用滑动窗口计数器替代固定桶\n2. 在 `test_auth.py` 补充并发测试用例" : "I inspected `auth.py` and found the IP rate window isn't updated atomically under concurrency. Plan:\n\n1. Replace fixed bucket with sliding window counter\n2. Add concurrency test cases in `test_auth.py`",
                date: now - 120,
                blocks: [
                    ["type": "thinking", "text": zh ? "检查 auth.py 中的限流中间件与 Redis/内存存储锁逻辑..." : "Inspecting rate limiter lock semantics in auth.py..."],
                    ["type": "tool", "tool": "read_file", "input": ["path": "openprogram/interfaces/server/auth.py"], "result": "Lines 1-140 read successfully."],
                    ["type": "text", "text": zh ? "我检查了 `auth.py`，发现 IP 限流窗口在并发请求下没有原子更新。准备修改两处文件：\n\n1. 使用滑动窗口计数器替代固定桶\n2. 在 `test_auth.py` 补充并发测试用例" : "I inspected `auth.py` and found the IP rate window isn't updated atomically under concurrency. Plan:\n\n1. Replace fixed bucket with sliding window counter\n2. Add concurrency test cases in `test_auth.py`"],
                ],
                running: false
            ),
        ]
        if let wait = TelegramWaitItem(from: [
            "id": "demo_wait_1",
            "session_id": chat1.id,
            "kind": "approval",
            "execution_id": "demo_exec_1",
            "wait_generation": 1,
            "expected_version": 1,
            "allowed_scopes": ["once", "session"],
            "tool": "edit_file",
            "risk_level": "medium",
            "detail": zh ? "即将修改 `openprogram/interfaces/server/auth.py`（+14 / -6 行）" : "About to modify `openprogram/interfaces/server/auth.py` (+14 / -6 lines)",
            "args": ["path": "openprogram/interfaces/server/auth.py", "summary": "Atomic sliding-window rate limiter"],
            "created_at": Double(now - 30),
        ], orderIndex: 0) {
            chat1.waitOrder[wait.id] = 0
            chat1.waits.append(wait)
        }

        let chat2 = Chat(
            id: chat2Id,
            title: zh ? "架构图与性能优化" : "Architecture & perf review",
            preview: zh ? "已完成 3 处热点渲染优化" : "Completed 3 render optimizations",
            updated: now - 1800,
            created: now - 7200,
            pinned: false,
            unread: false,
            agent: "reviewer",
            project: p1Id
        )
        chat2.channel = c1
        chat2.topic = self.identity.topic(in: c1, of: chat2.id, begun: chat2.created)
        chat2.direct = self.identity.topic(in: TelegramIdentity.account, of: computer.id + "/" + chat2.id, begun: chat2.created)
        chat2.total = 1
        chat2.settings = Chat.ChatSettings(provider: "openai", model: "gpt-5.4", harness: "openprogram", thinkingEffort: "medium", permissionMode: "default", permissionVersion: 1, webSearch: false, fastMode: true, sandboxEnabled: false, sandboxAvailable: true, unattended: false)
        chat2.turns[0] = [
            Row(id: "d3", role: "user", kind: "user", content: zh ? "总结当前冷启动渲染耗时" : "Summarize cold-start render bottlenecks", date: now - 2000, blocks: [], running: false),
            Row(id: "d4", role: "assistant", kind: "assistant", content: zh ? "### 冷启动优化结果\n\n| 模块 | 优化前 | 优化后 |\n| --- | --- | --- |\n| Sidebar | 8064 次重绘 | 1420 次 |\n| ChatList | 320 ms | 48 ms |" : "### Cold-Start Summary\n\n| Module | Before | After |\n| --- | --- | --- |\n| Sidebar | 8064 renders | 1420 renders |\n| ChatList | 320 ms | 48 ms |", date: now - 1800, blocks: [], running: false),
        ]

        let chat3 = Chat(
            id: chat3Id,
            title: zh ? "论文实验记录" : "Experiment ablation notes",
            preview: zh ? "所有消融实验数据已整理" : "All ablation tables ready",
            updated: now - 5400,
            created: now - 10800,
            pinned: false,
            unread: false,
            agent: "assistant",
            project: p2Id
        )
        chat3.channel = c2
        chat3.topic = self.identity.topic(in: c2, of: chat3.id, begun: chat3.created)
        chat3.direct = self.identity.topic(in: TelegramIdentity.account, of: computer.id + "/" + chat3.id, begun: chat3.created)
        chat3.total = 1
        chat3.settings = Chat.ChatSettings(provider: "anthropic", model: "claude-sonnet-4-6", harness: "openprogram", thinkingEffort: "low", permissionMode: "default", permissionVersion: 1, webSearch: true, fastMode: false, sandboxEnabled: true, sandboxAvailable: true, unattended: false)
        chat3.turns[0] = [
            Row(id: "d5", role: "user", kind: "user", content: zh ? "整理今天消融实验结论" : "Summarize today's ablation findings", date: now - 5600, blocks: [], running: false),
            Row(id: "d6", role: "assistant", kind: "assistant", content: zh ? "消融实验表明，去掉上下文压缩后延迟上升 2.4 倍，同时准确率几乎不变。" : "Ablations show removing context compaction increases latency by 2.4x with negligible accuracy gain.", date: now - 5400, blocks: [], running: false),
        ]

        self.chats = [chat1.id: chat1, chat2.id: chat2, chat3.id: chat3]
        self.agentsRead = true
        self.built = true

        for chat in self.chats.values {
            _ = self.last(of: chat)
            if self.place(chat, .agent) != nil {
                _ = self.last(of: chat, .agent)
            }
        }
        self.becomeReady()
        self.reachable?(true)
        if self.arriving {
            self.arriving = false
            for project in self.projects {
                self.joined?(project)
            }
        }
    }

    func demoSend(_ chat: Chat, _ side: Side, text: String, files: [TelegramUpload], ids: [Int32], date: Int32, completion: @escaping ((ids: [Int32], date: Int32)?) -> Void) {
        completion((ids, date))
        let zh = Locale.preferredLanguages.first?.hasPrefix("zh") == true
        let replyText = zh
            ? "收到：「\(text)」\n\n这是演示模式下的流式回复示例。你可以点击话题顶部查看 **对话设置**、**改动 (Diff)** 与 **项目文件**，也可以在 **设置 → 设备** 中退出演示模式并配对真实电脑。"
            : "Received: \"\(text)\"\n\nThis is a live streaming demo reply. Tap the chat header to inspect **Turn Settings**, **Changes (Diff)**, and **Files**, or go to **Settings → Devices** to exit Demo Mode and pair your computer."

        let draftId = Int64.random(in: 1 ... Int64.max)
        chat.draft = draftId
        chat.draftText = ""
        Self.demoActiveStreams[chat.id] = true
        self.working?(chat, true)

        let chunks = stride(from: 0, to: replyText.count, by: 12).map { start -> String in
            let sIdx = replyText.index(replyText.startIndex, offsetBy: start)
            let eIdx = replyText.index(sIdx, offsetBy: min(12, replyText.distance(from: sIdx, to: replyText.endIndex)))
            return String(replyText[sIdx..<eIdx])
        }

        func step(_ index: Int) {
            guard Self.demoActiveStreams[chat.id] == true, let turn = chat.live else {
                return
            }
            if index < chunks.count {
                chat.draftText += chunks[index]
                self.streamed?(chat, draftId)
                self.queue.asyncAfter(deadline: .now() + 0.08) { [weak self] in
                    guard self != nil else { return }
                    step(index + 1)
                }
            } else {
                Self.demoActiveStreams[chat.id] = nil
                self.working?(chat, false)
                let finalText = chat.draftText
                let now = Int32(Date().timeIntervalSince1970)
                chat.turns[turn, default: []].append(Row(id: UUID().uuidString, role: "assistant", kind: "assistant", content: finalText, date: now, blocks: [], running: false))
                chat.live = nil
                chat.runActive = false
                chat.updated = now
                chat.preview = finalText
                self.touched?(chat)
                self.endDraft(chat)
                self.drainQueuedSend(for: chat)
            }
        }
        self.queue.asyncAfter(deadline: .now() + 0.12) {
            step(0)
        }
    }

    func demoStop(_ chat: Chat) {
        Self.demoActiveStreams[chat.id] = nil
        self.working?(chat, false)
        if let turn = chat.live {
            let partial = chat.draftText
            if !partial.isEmpty {
                chat.turns[turn, default: []].append(Row(id: UUID().uuidString, role: "assistant", kind: "assistant", content: partial, date: Int32(Date().timeIntervalSince1970), blocks: [], running: false))
            }
            chat.live = nil
        }
        chat.runActive = false
        self.touched?(chat)
        self.endDraft(chat)
        self.drainQueuedSend(for: chat)
    }

    func demoAnswerWait(_ wait: TelegramWaitItem, in chat: Chat, summary: String) {
        let zh = Locale.preferredLanguages.first?.hasPrefix("zh") == true
        let turn = chat.total ?? 1
        chat.total = turn + 1
        let msg = zh ? "已处理审批请求（\(summary)），继续执行后续步骤。" : "Processed approval (\(summary)); continuing execution."
        chat.turns[turn] = [Row(id: UUID().uuidString, role: "assistant", kind: "assistant", content: msg, date: Int32(Date().timeIntervalSince1970), blocks: [], running: false)]
        self.touched?(chat)
    }

    func demoChangedFiles(scope: String) -> [(path: String, status: String, add: Int, del: Int)] {
        if scope == "branch" {
            return [
                ("openprogram/interfaces/server/auth.py", "modified", 14, 6),
                ("tests/unit/server/test_auth.py", "added", 42, 0),
                ("docs/reference/security.html", "modified", 8, 2),
            ]
        }
        return [
            ("openprogram/interfaces/server/auth.py", "modified", 14, 6),
            ("tests/unit/server/test_auth.py", "added", 42, 0),
        ]
    }

    func demoDiff(for path: String) -> String {
        return """
        diff --git a/\(path) b/\(path)
        --- a/\(path)
        +++ b/\(path)
        @@ -42,8 +42,16 @@ def check_rate_limit(client_ip: str, now: float) -> bool:
        -    bucket = _BUCKETS.get(client_ip)
        -    if bucket and bucket["count"] > MAX_REQUESTS:
        -        return False
        +    with _BUCKET_LOCK:
        +        window = _WINDOWS[client_ip]
        +        while window and now - window[0] > WINDOW_SECONDS:
        +            window.popleft()
        +        if len(window) >= MAX_REQUESTS:
        +            return False
        +        window.append(now)
             return True
        """
    }

    func demoFileNodes(path: String) -> [(name: String, path: String, isDir: Bool, size: Int64?)] {
        if path.isEmpty {
            return [
                ("openprogram", "openprogram", true, nil),
                ("tests", "tests", true, nil),
                ("README.md", "README.md", false, 4280),
                ("pyproject.toml", "pyproject.toml", false, 1840),
            ]
        }
        if path == "openprogram" {
            return [
                ("interfaces", "openprogram/interfaces", true, nil),
                ("runtime", "openprogram/runtime", true, nil),
                ("__init__.py", "openprogram/__init__.py", false, 312),
            ]
        }
        return [
            ("auth.py", "\(path)/auth.py", false, 3920),
            ("server.py", "\(path)/server.py", false, 12450),
        ]
    }

    func demoFileContent(path: String) -> String {
        return """
        # \(path) (Demo Preview)
        from threading import Lock
        from collections import defaultdict, deque

        _BUCKET_LOCK = Lock()
        _WINDOWS = defaultdict(deque)
        WINDOW_SECONDS = 60.0
        MAX_REQUESTS = 30

        def check_rate_limit(client_ip: str, now: float) -> bool:
            with _BUCKET_LOCK:
                window = _WINDOWS[client_ip]
                while window and now - window[0] > WINDOW_SECONDS:
                    window.popleft()
                if len(window) >= MAX_REQUESTS:
                    return False
                window.append(now)
                return True
        """
    }

    func demoSettingsRows() -> [[String: Any]] {
        return [
            ["key": "ui.language", "group": "General", "label": "Interface Language", "label_zh": "界面语言", "widget": "select", "value": "auto", "choices": ["auto", "en", "zh"]],
            ["key": "execution.auto_title", "group": "Chat", "label": "Auto-rename new chats", "label_zh": "自动命名新对话", "widget": "bool", "value": true],
            ["key": "execution.default_thinking", "group": "Chat", "label": "Default thinking effort", "label_zh": "默认思考强度", "widget": "select", "value": "medium", "choices": ["off", "low", "medium", "high", "max"]],
            ["key": "server.port", "group": "Network", "label": "Local Server Port", "label_zh": "本地服务端口", "widget": "number", "value": 18100],
        ]
    }
}
