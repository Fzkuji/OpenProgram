import Foundation

/// Interactive offline Demo mode for App Store Review and first-launch exploration.
extension TelegramWorld {
    private static var demoActiveStreams: [String: Bool] = [:]

    /// The computers the demo shows beside its own, for the pictures of a
    /// review: what is on each, and which of them are asleep.
    struct DemoOther {
        struct Work {
            let project: String
            /// The same project as another computer's with this text.
            var sameAs = ""
            let title: String
            let reply: String
            let age: Int32
        }

        let name: String
        let system: String
        var isLinked = false
        /// Not connected for so many seconds.
        var asleep: Int32?
        let works: [Work]
    }

    static func demoOthers(_ count: Int) -> [DemoOther] {
        let zh = AppLanguage.isChinese
        let shared = "demo:openprogram"
        return Array([
            DemoOther(name: "Omen", system: "windows", asleep: 1500, works: [
                .init(project: "OpenProgram", sameAs: shared, title: zh ? "训练小模型" : "Train the small model", reply: zh ? "第 3 轮，共 10 轮，损失 0.41" : "Epoch 3 of 10, loss 0.41", age: 1600),
                .init(project: zh ? "笔记" : "notes", title: zh ? "安装步骤" : "Setup steps", reply: zh ? "驱动与 CUDA 已装好" : "Driver and CUDA are installed", age: 90000),
            ]),
            DemoOther(name: zh ? "实验室服务器" : "Lab server", system: "linux", isLinked: true, works: [
                .init(project: "OpenProgram", sameAs: shared, title: zh ? "分析数据加载的耗时" : "Profile the data loader", reply: zh ? "瓶颈在解压，已改为四个进程" : "Decompression is the bottleneck; it now uses four processes", age: 4200),
            ]),
            DemoOther(name: "MacBook Air", system: "macos", works: [
                .init(project: zh ? "笔记" : "notes", title: zh ? "购物清单" : "Shopping list", reply: zh ? "加上了咖啡和滤纸" : "Added coffee and filters", age: 6400),
            ]),
            DemoOther(name: zh ? "办公室的工作站，名字特别长" : "Office Workstation with a Long Name", system: "windows", asleep: 260000, works: [
                .init(project: "OpenProgram", sameAs: shared, title: zh ? "把整个项目的所有测试在另一台机器上重新跑一遍并整理结果" : "Run every test of the whole project again on another machine and sort the results", reply: zh ? "全部通过，慢的有 12 个" : "All of them pass, 12 are slow", age: 270000),
            ]),
        ].prefix(count))
    }

    private func loadDemoOther(_ other: DemoOther) {
        let now = self.demoNow
        let zh = AppLanguage.isChinese
        let computer = self.computer.id
        let identity = self.catalogue.identity
        let agent = Agent(id: "assistant", name: zh ? "智能助手" : "Assistant", about: "", user: identity.user(computer: computer, agent: "assistant", isBuiltIn: true), alwaysOn: true)
        let forums = self.catalogue.forums(of: self, other.works.map { ($0.project, $0.sameAs) })
        var projects: [Project] = []
        var chats: [Chat] = []
        for (index, work) in other.works.enumerated() {
            let channel = forums[work.project] ?? 0
            let chat = Chat(world: self, id: "demo_chat_\(index)", title: work.title, preview: work.reply, updated: now - work.age, created: now - work.age - 60, pinned: false, unread: false, agent: "assistant", project: work.project)
            chat.channel = channel
            chat.topic = identity.topic(in: channel, of: TelegramIdentity.name(computer, chat.id), begun: chat.created)
            chat.direct = identity.topic(in: TelegramIdentity.account, of: TelegramIdentity.name(computer, chat.id), begun: chat.created)
            chat.total = 1
            chat.turns[0] = [
                Row(id: "u\(index)", role: "user", kind: "user", content: work.title, date: chat.created, blocks: [], running: false),
                Row(id: "a\(index)", role: "assistant", kind: "assistant", content: work.reply, date: chat.updated, blocks: [], running: false),
            ]
            chats.append(chat)
            projects.append(Project(id: work.project, name: work.project, channel: channel, isDefault: index == 0, path: other.system == "windows" ? "C:\\work\\\(work.project)" : "~/work/\(work.project)", sameAs: work.sameAs))
        }
        self.fill(asleep: other.asleep.map { now - $0 }, projects: projects, chats: chats, agents: [agent])
    }

    func loadDemoData() {
        let start = Int32(Date().timeIntervalSince1970)
        self.isDemoAgain = self.demoNow < start
        if let place = Int(self.computer.id.dropFirst(Computer.demoID.count + 1)) {
            if let other = Self.demoOthers(place - 1).last {
                self.loadDemoOther(other)
            }
            return
        }
        let zh = AppLanguage.isChinese
        let now = self.demoNow
        let computer = self.computer.id
        let identity = self.catalogue.identity

        let agents = [
            Agent(
                id: "assistant",
                name: zh ? "智能助手" : "Assistant",
                about: zh ? "默认编程与研究 Agent，支持代码编辑、终端命令与网页检索。" : "Default coding and research agent with file edits, shell tools, and web search.",
                user: identity.user(computer: computer, agent: "assistant", isBuiltIn: true),
                alwaysOn: true
            ),
            Agent(
                id: "reviewer",
                name: zh ? "代码审查员" : "Code Reviewer",
                about: zh ? "专注于 Diff 审查、安全性检查与架构重构建议。" : "Focused on diff review, security audits, and architecture feedback.",
                user: identity.user(computer: computer, agent: "reviewer"),
                alwaysOn: false
            ),
        ]

        let p1Id = "demo_proj_openprogram"
        let p2Id = "demo_proj_notes"
        let forums = self.catalogue.forums(of: self, [(p1Id, "demo:openprogram"), (p2Id, "")])
        let c1 = forums[p1Id] ?? 0
        let c2 = forums[p2Id] ?? 0

        let chat1Id = "demo_chat_auth"
        let chat2Id = "demo_chat_ui"
        let chat3Id = "demo_chat_notes"

        let projects = [
            Project(id: p1Id, name: "OpenProgram", channel: c1, isDefault: true, path: "~/Projects/OpenProgram", sameAs: "demo:openprogram"),
            Project(id: p2Id, name: zh ? "研究笔记" : "Research Notes", channel: c2, isDefault: false, path: "~/Projects/research-notes", sameAs: ""),
        ]

        let chat1 = Chat(
            world: self,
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
        chat1.topic = identity.topic(in: c1, of: TelegramIdentity.name(computer, chat1.id), begun: chat1.created)
        chat1.direct = identity.topic(in: TelegramIdentity.account, of: TelegramIdentity.name(computer, chat1.id), begun: chat1.created)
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
                    ["type": "tool", "tool": "read_file", "input": ["path": "openprogram/interfaces/server/auth.py"], "result": self.demoFileContent(path: "openprogram/interfaces/server/auth.py")],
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
            "args": [
                "path": "openprogram/interfaces/server/auth.py",
                "old_string": "if bucket.count >= limit:\n    raise RateLimited()\nbucket.count += 1",
                "new_string": "with bucket.lock:\n    if bucket.recent(window) >= limit:\n        raise RateLimited()\n    bucket.add(now())",
            ],
            "created_at": Double(now - 30),
        ], orderIndex: 0) {
            chat1.waitOrder[wait.id] = 0
            chat1.waits.append(wait)
        }

        let chat2 = Chat(
            world: self,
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
        chat2.topic = identity.topic(in: c1, of: TelegramIdentity.name(computer, chat2.id), begun: chat2.created)
        chat2.direct = identity.topic(in: TelegramIdentity.account, of: TelegramIdentity.name(computer, chat2.id), begun: chat2.created)
        chat2.total = 1
        chat2.settings = Chat.ChatSettings(provider: "openai", model: "gpt-5.4", harness: "openprogram", thinkingEffort: "medium", permissionMode: "default", permissionVersion: 1, webSearch: false, fastMode: true, sandboxEnabled: false, sandboxAvailable: true, unattended: false)
        chat2.turns[0] = [
            Row(id: "d3", role: "user", kind: "user", content: zh ? "总结当前冷启动渲染耗时" : "Summarize cold-start render bottlenecks", date: now - 2000, blocks: [], running: false),
            Row(id: "d4", role: "assistant", kind: "assistant", content: zh ? "### 冷启动优化结果\n\n| 模块 | 优化前 | 优化后 |\n| --- | --- | --- |\n| Sidebar | 8064 次重绘 | 1420 次 |\n| ChatList | 320 ms | 48 ms |" : "### Cold-Start Summary\n\n| Module | Before | After |\n| --- | --- | --- |\n| Sidebar | 8064 renders | 1420 renders |\n| ChatList | 320 ms | 48 ms |", date: now - 1800, blocks: [], running: false),
        ]

        let chat3 = Chat(
            world: self,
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
        chat3.topic = identity.topic(in: c2, of: TelegramIdentity.name(computer, chat3.id), begun: chat3.created)
        chat3.direct = identity.topic(in: TelegramIdentity.account, of: TelegramIdentity.name(computer, chat3.id), begun: chat3.created)
        chat3.total = 1
        chat3.settings = Chat.ChatSettings(provider: "anthropic", model: "claude-sonnet-4-6", harness: "openprogram", thinkingEffort: "low", permissionMode: "default", permissionVersion: 1, webSearch: true, fastMode: false, sandboxEnabled: true, sandboxAvailable: true, unattended: false)
        chat3.turns[0] = [
            Row(id: "d5", role: "user", kind: "user", content: zh ? "整理今天消融实验结论" : "Summarize today's ablation findings", date: now - 5600, blocks: [], running: false),
            Row(id: "d6", role: "assistant", kind: "assistant", content: zh ? "消融实验表明，去掉上下文压缩后延迟上升 2.4 倍，同时准确率几乎不变。" : "Ablations show removing context compaction increases latency by 2.4x with negligible accuracy gain.", date: now - 5400, blocks: [], running: false),
        ]

        self.fill(projects: projects, chats: [chat1, chat2, chat3], agents: agents)
    }

    func demoSend(_ chat: Chat, _ side: Side, text: String, files: [TelegramUpload], ids: [Int32], date: Int32, completion: @escaping ((ids: [Int32], date: Int32)?) -> Void) {
        completion((ids, date))
        let zh = AppLanguage.isChinese
        let replyText = zh
            ? "收到：「\(text)」\n\n这是演示模式下的流式回复示例。你可以点击话题顶部查看 **对话设置**、**改动 (Diff)** 与 **项目文件**，也可以在 **设置 → 设备** 中退出演示模式并配对真实电脑。"
            : "Received: \"\(text)\"\n\nThis is a live streaming demo reply. Tap the chat header to inspect **Turn Settings**, **Changes (Diff)**, and **Files**, or go to **Settings → Devices** to exit Demo Mode and pair your computer."

        let draftId = Int64.random(in: 1 ... Int64.max)
        chat.draft = draftId
        chat.draftText = ""
        Self.demoActiveStreams[chat.id] = true
        self.catalogue.working?(chat, true)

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
                self.catalogue.streamed?(chat, draftId)
                self.queue.asyncAfter(deadline: .now() + 0.08) { [weak self] in
                    guard self != nil else { return }
                    step(index + 1)
                }
            } else {
                Self.demoActiveStreams[chat.id] = nil
                self.catalogue.working?(chat, false)
                let finalText = chat.draftText
                let now = Int32(Date().timeIntervalSince1970)
                chat.turns[turn, default: []].append(Row(id: UUID().uuidString, role: "assistant", kind: "assistant", content: finalText, date: now, blocks: [], running: false))
                chat.live = nil
                chat.runActive = false
                chat.updated = now
                chat.preview = finalText
                self.catalogue.touched?(chat)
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
        self.catalogue.working?(chat, false)
        if let turn = chat.live {
            let partial = chat.draftText
            if !partial.isEmpty {
                chat.turns[turn, default: []].append(Row(id: UUID().uuidString, role: "assistant", kind: "assistant", content: partial, date: Int32(Date().timeIntervalSince1970), blocks: [], running: false))
            }
            chat.live = nil
        }
        chat.runActive = false
        self.catalogue.touched?(chat)
        self.endDraft(chat)
        self.drainQueuedSend(for: chat)
    }

    func demoAnswerWait(_ wait: TelegramWaitItem, in chat: Chat, summary: String) {
        let zh = AppLanguage.isChinese
        let turn = chat.total ?? 1
        chat.total = turn + 1
        let msg = zh ? "已处理审批请求（\(summary)），继续执行后续步骤。" : "Processed approval (\(summary)); continuing execution."
        chat.turns[turn] = [Row(id: UUID().uuidString, role: "assistant", kind: "assistant", content: msg, date: Int32(Date().timeIntervalSince1970), blocks: [], running: false)]
        self.catalogue.touched?(chat)
    }

    func demoChangedFiles(scope: String) -> [(path: String, status: String, add: Int, del: Int)] {
        if scope == "branch" {
            return [
                ("openprogram/interfaces/server/auth.py", "modified", 14, 6),
                ("tests/test_auth.py", "added", 42, 0),
                ("docs/reference/security.html", "modified", 8, 2),
            ]
        }
        return [
            ("openprogram/interfaces/server/auth.py", "modified", 14, 6),
            ("tests/test_auth.py", "added", 42, 0),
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
        func file(_ name: String) -> (name: String, path: String, isDir: Bool, size: Int64?) {
            let place = path.isEmpty ? name : path + "/" + name
            return (name, place, false, Int64(self.demoFileContent(path: place).utf8.count))
        }
        if path.isEmpty {
            return [
                ("openprogram", "openprogram", true, nil),
                ("tests", "tests", true, nil),
                file("README.md"),
                file("pyproject.toml"),
            ]
        }
        if path == "openprogram" {
            return [
                ("interfaces", "openprogram/interfaces", true, nil),
                ("runtime", "openprogram/runtime", true, nil),
                file("__init__.py"),
            ]
        }
        if path == "tests" {
            return [file("test_auth.py")]
        }
        return [
            file("auth.py"),
            file("server.py"),
        ]
    }

    /// The demo's present is the second it was first opened at: one started
    /// again has the messages Telegram holds, and none twice.
    private var demoNow: Int32 {
        let begun = Int32(Date().timeIntervalSince1970)
        return TelegramIdentity.second(of: self.catalogue.identity.topic(in: TelegramIdentity.account, of: TelegramIdentity.name(self.computer.id, "demo_begun"), begun: begun))
    }

    func demoFileContent(path: String) -> String {
        let zh = AppLanguage.isChinese
        switch (path as NSString).lastPathComponent {
        case "README.md":
            return zh ? """
            # OpenProgram

            在自己的电脑上运行 Agent，用手机、浏览器或终端与它对话。

            ## 开始

            1. 安装：`pip install openprogram`
            2. 启动：`openprogram`
            3. 在手机上扫描配对码

            ## 目录

            | 目录 | 内容 |
            | --- | --- |
            | `openprogram/interfaces` | 网页与接口 |
            | `openprogram/runtime` | 对话与 Agent |
            | `tests` | 测试 |
            """ : """
            # OpenProgram

            Run agents on your own computer and talk to them from a phone, a browser or a terminal.

            ## Getting started

            1. Install: `pip install openprogram`
            2. Start: `openprogram`
            3. Scan the pairing code with your phone

            ## Layout

            | Folder | Content |
            | --- | --- |
            | `openprogram/interfaces` | Web and API |
            | `openprogram/runtime` | Chats and agents |
            | `tests` | Tests |
            """
        case "pyproject.toml":
            return """
            [build-system]
            requires = ["setuptools>=77"]
            build-backend = "setuptools.build_meta"

            [project]
            name = "openprogram"
            version = "1.0.0"
            description = "\(zh ? "在自己的电脑上运行 Agent" : "Run agents on your own computer")"
            requires-python = ">=3.11"
            dependencies = ["websockets>=13"]

            [project.scripts]
            openprogram = "openprogram.cli:main"
            """
        case "__init__.py":
            return """
            \"\"\"\(zh ? "在自己的电脑上运行 Agent。" : "Run agents on your own computer.")\"\"\"

            __version__ = "1.0.0"
            """
        case "server.py":
            return """
            from http import HTTPStatus

            from openprogram.interfaces.server.auth import check_rate_limit


            def handle(client_ip: str, now: float) -> HTTPStatus:
                if not check_rate_limit(client_ip, now):
                    return HTTPStatus.TOO_MANY_REQUESTS
                return HTTPStatus.OK
            """
        case "test_auth.py":
            return """
            from openprogram.interfaces.server.auth import MAX_REQUESTS, check_rate_limit


            def test_requests_over_the_limit_are_refused():
                assert all(check_rate_limit("10.0.0.1", 0.0) for _ in range(MAX_REQUESTS))
                assert not check_rate_limit("10.0.0.1", 0.0)
                assert check_rate_limit("10.0.0.1", 61.0)
            """
        default:
            break
        }
        return """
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
            ["key": "ui.language", "group": "General", "group_zh": "通用", "label": "Interface Language", "label_zh": "界面语言", "widget": "enum", "value": "auto", "choices": ["auto", "en", "zh"], "choice_labels": ["auto": ["en": "Automatic", "zh": "自动"], "en": ["en": "English", "zh": "英语"], "zh": ["en": "Chinese", "zh": "中文"]]],
            ["key": "execution.auto_title", "group": "Chat", "group_zh": "对话", "label": "Auto-rename new chats", "label_zh": "自动命名新对话", "widget": "toggle", "value": true],
            ["key": "execution.default_thinking", "group": "Chat", "group_zh": "对话", "label": "Default thinking effort", "label_zh": "默认思考强度", "widget": "enum", "value": "medium", "choices": ["off", "low", "medium", "high", "max"], "choice_labels": ["off": ["en": "Off", "zh": "关闭"], "low": ["en": "Low", "zh": "低"], "medium": ["en": "Medium", "zh": "中"], "high": ["en": "High", "zh": "高"], "max": ["en": "Max", "zh": "最高"]]],
            ["key": "server.port", "group": "Network", "group_zh": "网络", "label": "Local Server Port", "label_zh": "本地服务端口", "widget": "number", "value": 18100],
        ]
    }
}
