# AGENTS.md

## 本地运行实例

本机有两个实例（开发版的部署见 `openprogram/operations/worker/dev_instance.py`）：

| | 稳定版 | 开发版 |
| --- | --- | --- |
| 代码 | 正式 Release，或之后从 `dev` 直接装进来的提交 | `dev` 上部署过去的提交 |
| 运行 | `/Applications/OpenProgram.app`，端口 `18100` | `/Applications/OpenProgram Dev.app`，端口 `18200`，运行时在 `~/.openprogram-dev/runtime` |
| 数据 | `~/.openprogram` | `~/.openprogram-dev`（`dev` profile） |
| 怎么更新 | 提交后运行 `scripts/local-instances/update-stable.py`；正式 Release 仍由 App 自己更新 | 提交后运行 `.venv/bin/openprogram dev deploy` |

- 改动直接装进稳定版：一个功能完成、合进 `dev` 后运行 `scripts/local-instances/update-stable.py`，它把 `dev` 当前的内容装进 `/Applications/OpenProgram.app` 用的版本库。流程和正式更新一样：先构建，用数据的副本试跑，再切换，切换后观察两分钟，不正常自动退回上一个版本。它不改 App 外壳和签名，不用证书和钥匙串。
- 切换会重启 Worker，可能让 App 重新打开一次：先看有没有任务在跑，有就等它跑完。不要用别的办法改 `~/.openprogram/runtime`。
- 开发版不再是必经的一步，只在改动可能损坏数据、需要先隔离试验时用：`.venv/bin/openprogram dev deploy`（或 `scripts/local-instances/refresh-dev-instance.sh`）只更新开发版。部署只重启有变化的部分：只改网页或文档不重启，改 Python 代码或依赖重启一次 Worker，改 `apps/desktop` 才重启 App，只改测试什么都不装；最后一行写明重启了什么。
- 调试 Web UI 样式或前端交互时，可先运行 `.venv/bin/openprogram dev live start` 开启开发版热更新代理：`127.0.0.1:18200` 与 `OpenProgram Dev.app` 会直接透传 `apps/web/` 的 Next.js HMR，改动毫秒级生效且无需打包或重启 Worker；完成后运行 `.venv/bin/openprogram dev live stop` 切回静态包，并仍按常规提交后执行 `.venv/bin/openprogram dev deploy`。
- 用户可见的 App 只有 `/Applications/OpenProgram.app`（稳定版）和 `/Applications/OpenProgram Dev.app`（开发版，由开发版部署安装，见 `scripts/local-instances/install-dev-app.sh`）；要隔离试验时用开发版 App 或浏览器（`.venv/bin/openprogram --profile dev web auth-url --base-url http://127.0.0.1:18200` 取登录链接）。禁止运行 `node_modules/electron`、`npm run dev --workspace apps/desktop` 或临时 E2E Electron 作为用户可见 App。
- 禁止在 `post-commit` 中自动刷新开发版；禁止从旧 worktree 或旧环境单独执行 `openprogram worker restart`。
- 本地只保留这两份可见 App；更新时覆盖现有内容，不创建按 commit 命名的 App 副本。
- CLI 的 profile 功能属于产品能力；本仓库的本地运行只用默认 profile（稳定版）和 `dev` profile（开发版），不再起其他 profile 或端口。

### 测试会话用完就删

- 在稳定版或开发版里做完实验、探针、基准测试或可视验收，结束前删掉这次产生的会话：空白会话、“你好”“Reply with ok”之类的探针、重复的测试会话、子代理留下的空标题会话。
- 只有一种保留：某个功能专门要测或要展示的场景，每个场景留一个会话（例如开发版 `samples/` 对应的演示会话），标题写清它展示什么。
- 在 App 里删，或用 `openprogram [--profile dev] sessions delete <id>`（Worker 在运行时由 Worker 删）。删完用 `openprogram [--profile dev] sessions list --chat --all --json` 核对。
- 不删用户自己的对话，也不删从 Claude Code、Codex、Cursor、Antigravity、Hermes 导入的会话。

## 共享工作区

多个会话同时在主检出的 `dev` 分支上工作，共用一个 index。

- 提交只带自己的路径：`git commit -- <paths>`，提交前看 `git diff --cached`，不要用裸 `git commit` 或 `git add -A`。
- 代码改动进入 `dev` 前先通过 gate：`.venv/bin/python -m scripts.testing.gate -- <paths>` 在单独的工作树里测试 HEAD 加上这些路径，通过后再提交；之后又改了这些文件就要重跑。只改 `docs/`、`drafts/`、`plans/`、`website/` 的提交不需要。一次至少约 2.5 分钟（改动 Python 包或 Web 源码时会数主要路径的工作量，超出预算就拒绝），整台机器同时只运行一个，所以零碎提交先收在 worktree 的分支上，一次合入。
- `pre-commit` 发现没有通过记录时只报告，并打印要运行的命令，提交照常通过；改成拒绝由用户决定（`git config openprogram-gate.refuse true`），会话不要自己改这个设置。确实来不及测试时用 `OPENPROGRAM_SKIP_GATE='<原因>' git commit …`，原因会记下来。没有记录的提交会在合并后和部署时列出。
- gate 先运行契约、改动过的测试、上次失败的测试和各项短检查，有新失败就停；修正后再运行同一条命令，只重测失败的和修正触及的文件，不要为此手工缩小范围。`--status` 列出最慢的测试文件和 `dev` 本身的失败。
- 对 `apps/desktop`、`apps/mobile`，gate 只运行指名其文件的测试，它们自己的检查要另外运行；分别通过的两个改动合在一起仍可能失败。设计见 `docs/reference/design/testing/test-system.html`。
- 移动、重命名、拆分文件这类结构改动在自己的 worktree 里做完，测试通过后一次合入 `dev`；不要在共享 index 里长期留着暂存的重命名或半成品。
- worktree 里的提交不经过 hook。worktree 干净后用 `.venv/bin/python -m scripts.testing.gate --merge <branch>` 合入 `dev`：它构建合并提交、运行受影响测试（包含文档检查），通过后把 `dev` 快进过去；不要直接 `git merge`。中途想先看结果，在 worktree 里运行 `python -m scripts.testing.affected_tests --base dev --run`（没有未提交改动时不带 `--base` 也会按分支对比 `dev`）。
- `~/.cache/openprogram-gate/` 下的 worktree 是 gate 自己用的，不要在里面工作，也不要删除。
- `gate --merge` 合入后会删除该分支的 worktree，分支保留；其中有别处没有的文件或有进程在工作时不删除，并打印命令，确认后自己运行 `git worktree remove`。用其他方式合入的和被放弃的 worktree 也要删除；`gate --status` 列出工作已在 `dev` 中的 worktree。

## 分支与 GitHub 发布

本地只有两条线，设计见 `docs/reference/design/distribution/github-publishing.html`：

| 分支 | 作用 | 谁移动它 |
| --- | --- | --- |
| `dev` | 开发线，所有会话往这里提交，开发版从它部署 | `git commit` |
| `main` | GitHub 上唯一的分支，历史和 `dev` 分开，每次同步一个压缩提交 | 只有 `scripts/publishing/publish-github.sh` |

- 日常提交只进 `dev`。禁止在 `main` 上提交（`pre-commit` 会拒绝），禁止把 `main` 合进 `dev`，两边历史本来就不同。
- **每天同步一次代码**：当天 `dev` 有新提交时运行 `scripts/publishing/publish-github.sh -m "今天的改动摘要"`（不带 `--tag`），把 `dev` 的文件树压成一个提交接到 `main` 上，在 `refs/publish/last` 记下来源，推送 `main`，再把这次的代码层传到 `updates` 发行版、更新 `latest.json`（选了 Preview 通道的 App 会收到）。不触发任何 GitHub Action，正式版用户收不到提醒，不用问。先加 `--dry-run` 看提交说明和要上传的东西；`--no-push` 只更新本地 `main`。依赖或外壳变了而 `updates` 上还没有对应的运行时层时，脚本会拒绝上传并给出补层的命令。
- **用户只在发 Release 时收到更新**：只有用户说要发版时才加 `--tag`。版本号和发布说明先提交，`--dry-run` 能看到检查结果。
  - **小版本** `vX.Y.Z`（Z>0）或四段热修 `vX.Y.Z.W`：
    - **纯代码发布（默认）**：`release-version.py set X.Y.Z`（或 `X.Y.Z.W`），不跑构建。脚本推送 `main` 和标签，上传代码层，签好 `channel.json`，再建好 Release 页面，用户的 App 一小时内提示更新。依赖或 App 外壳未变时使用。
    - **完整构建小版本（`--full`）**：依赖、运行时或 App 外壳有改动但不足以升中版本（`vX.(Y+1).0`）时，对三段版本号运行 `release-version.py set X.Y.Z --full`（把桌面包和安装脚本默认版本一起移到 `X.Y.Z`；四段 `vX.Y.Z.W` 不支持 `--full`）。`publish-github.sh --tag vX.Y.Z` 会自动识别桌面包版本号并跑 Release 工作流（与 `vX.Y.0` 相同），构建新安装包与运行时/外壳层，并在后台由 `scripts/release/announce-when-built.sh` 在完成后自动通知用户。
  - **功能版本** `vX.Y.0`：留给较大的功能里程碑，自动跑 Release 工作流（无需 `--full`），构建新安装包、五个平台的运行时层和 App 外壳层。不演练，`--dry-run` 看过后直接运行 `publish-github.sh -m "…" --tag vX.Y.0`，脚本推送 `main` 和标签、启动工作流，在本机后台制作 Apple 芯片的命令行安装包（`scripts/release/build-mac-package.sh`，做完自动删除临时文件；其他平台在 GitHub 上构建），并在本机后台留一个 `scripts/release/announce-when-built.sh`：工作流完成后它自动通知用户（`channel.json`），App 一小时内提示更新，之后没有要手动运行的命令。工作流有平台失败时，重跑那次运行即可，已发布的 Release 只补上缺的文件。
  - **先预览再发功能版本**：大版本的新功能可先发到上一线的小版本作为预览，构建和打包问题都在那之前解决；功能版本只改版本号、README 和发布说明，直接发。
- **网站**：每次发版（小版本和功能版本）脚本都会启动 `docs-pages.yml` 更新网站，不带标签的同步不更新。改版本号时 `website/index.html` 里的版本号和发版链接要一起改，否则同步会被拒绝。
- **发布说明**（`.github/release-notes/vX.Y.Z.md`）：标题下面先写 1–8 条编号短句（`1. …`），App 的更新面板只显示这几条，不放大段文字；下面的分节给 GitHub Release 页面，每条一两句。
- **发版宣传节奏与主题（【就要造轮子】系列）**：X 发版帖、B 站/知乎发版视频与功能更新宣传仅在**中版本/功能版本（`vX.Y.0`）**时考虑制作和发布，小版本/补丁版（`vX.Y.Z`、`vX.Y.Z.W`）默认不做宣传视频也不发帖；后续所有功能更新宣传统一围绕 **【就要造轮子】系列** 主题展开。
  - **X 发版帖**：中版本 `vX.Y.0` 正式发版并等 Release 工作流和 `announce-when-built.sh` 完成后，确认 GitHub Release 页面可访问再准备：在 X 发一条围绕【就要造轮子】系列主题的三段式版本公告（无 emoji、无 `#hashtag`、无竖排列表；支持纯英文或中英文双语，附带生成的发版宣传短视频 `promo/openprogram-release-vX.Y.Z-x.mp4`）：第一段写版本号与真实 git 提交/天数和外部贡献者统计，第二段用 `Highlights: ...`（及中文要点）串联 4–6 项要点，第三段写 `Full changelog and downloads for OpenProgram vX.Y.Z:` 并紧接 Release 链接以自动生成 GitHub 预览卡片。运行 `.venv/bin/python scripts/publishing/draft_x_release_post.py vX.Y.Z --intent-url` 生成草稿（若中间有未发布的作废标签，加 `--since <上一已发布标签>`），经用户确认后优先通过已登录的 macOS Chrome（`chrome-devtools` MCP）发布。
  - **发版宣传短视频**：中版本 `vX.Y.0`（或用户明确要求时）同步准备一条 15–30s 1080p H.264 宣传短视频，输出至 `promo/openprogram-release-vX.Y.Z-x.mp4`（已通过 `.git/info/exclude` 忽略），沿用 OpenProgram 视觉规范与 **【就要造轮子】系列** 主题，采用**居中大画幅产品界面展示（禁止左右对半分排版）+ 顶部精简中英字幕**的节奏结构（版本号与【就要造轮子】主题片头 → 3–4 个核心新功能真实交互画面与动效展示 → GitHub Release 与下载引导片尾）。运行 `.venv/bin/python scripts/publishing/render_release_video.py vX.Y.Z`（优先用 `--capture-workbench <dir>` 从本地 Dev 示例项目录制真实交互帧，或 `--capture-dev` / `--plan <storyboard.json>` 自定义分镜与镜头缩放），并用 `read_file` 人工核对生成的 3x2 关键帧预览图 `promo/openprogram-release-vX.Y.Z-preview.jpg` 无误后再附带发布。
  - **AI / 大模型宣传总结**：中版本 `vX.Y.0` 发版时（或用户明确要求时）附带一份面向 **【就要造轮子】系列** 宣传的 **AI / 大模型与 Agent 新功能总结**，仅基于上一已发布版本到本版本的真实 git 提交提炼（不编造指标或未落地功能），按模型与推理控制、Agent 运行时与 SDK、工具/MCP/工作流、面向用户的 AI 能力分组，方便直接用于 X、公众号、知乎或发布文案。
- 禁止手动 `git push`；`.git/hooks/pre-push` 只放行脚本推送的 `main` 和指向它的标签，其他分支一律拒绝。不要从本地分支向 GitHub 开 PR。
- worktree 分支合入 `dev` 或放弃后删除，想留着的放到 `refs/archive/`。

## Web UI 组件复用

- 在 `apps/web/` 改动或新增界面前，先查看 `apps/web/components/ui/`，并阅读 `docs/reference/design/ui/visual-system/component-methodology.html`（配合 `surface-system.html` 与 `design-tokens.html`）。
- 严格按顺序选型：复用现有共享原语 → 就地扩展共享原语 → 从 shadcn `radix-nova` 安装并统一 token 后接入 `apps/web/components/ui/` → 确无合适交互模型时再在 `apps/web/components/ui/` 自研，并在被第二个功能复用时沉淀回共享库。
- 折叠/展开抽屉、内联详情面板与会改变宽度的切换按钮文案，默认优先使用 `apps/web/components/ui/disclosure-motion.tsx` 的 `MotionDrawer` 与 `MorphLabel`（配合 `motion.css` 的 `--motion-disclosure-open` / `--ease-disclosure` 与 `.op-disclosure-chev`），统一保持双轨道 WAAPI 顺滑展开、收起先行淡出与半途反向连贯体验。
- 业务功能代码禁止直接导入 `@radix-ui/*`，禁止手写原生 `<select>`、自绘遮罩层、按钮或菜单行样式，禁止引入第二套通用 UI 组件库。
- 改动 Web UI 后运行 `npm --prefix apps/web run check` 及相关单测，不得绕过 design-tokens、`radix-nova`、menu-rows 或 secondary-rail 守卫。

## 用词

- 文档、软件界面和代码里的文字、提交说明、给用户的消息，一律使用准确的专业术语，禁止自造昵称、比喻或口语化的称呼。例如写“开始监听端口”，不写“开门”；写“索引”，不写“目录”；写“导入模块”，不写“搬东西”。
- 术语需要解释时，保留术语本身，在后面用一句话说明它做什么，不用比喻代替它。
- 名称以代码和 `docs/` 里已有的叫法为准；新概念先定一个准确的名字，所有地方统一使用。

## 文档管理规则

`docs/` 是产品文档站，按用户问题分九个 Tab；页面写法见 `docs/reference/design/docs-site/authoring.html`。结束前跑一次，按输出处理：

```sh
python -m scripts.docs_site.check <自己改的路径>   # 日常，只看这些改动
python -m scripts.docs_site.check --all            # 全站
```

- `error`：按输出的文件、行号和修法改掉。
- 受影响页面：逐页读，要改就改；确认不用改，就记下：`python -m scripts.docs_site.check <路径> --ack PAGE ... --reason "原因"`。
- 共享检出里不带路径只报告不拦截，因为工作区里有别的会话的页面；要拦截就写明路径。
- `python -m scripts.testing.affected_tests --run` 已包含这一步。什么时候自动跑、哪里拦截，见 `docs/reference/design/docs-site/governance.html`。

文字的去处，程序判断不了，自己判断：

1. **产品文档**（写给读者）：放进对应 Tab。每一页因为"用户会问这个问题"而存在，不因为"仓库里有这块代码"。
2. **工程记录**（设计稿、方案对比、计划、研究笔记）：放 `docs/reference/design/`，按子系统组织。一个主题一份文档，现在时写当前设计，修订就改写本体，不写 v2 副本、变更记录、日期或 commit sha；未实现的部分放文末"实现状态"。
3. **站点根静态文件**：`docs/_static_root/`，原样拷到站点根，放验证文件、`robots.txt` 这类。
4. **生成参考页**（`docs/reference/cli/`、`config-keys.md`、`provider-registry.md`）：构建时从代码生成，已 gitignore，要改就改代码里的说明文字。

英文页 `xxx.html` 为准，`xxx.zh.html` 是结构相同的中文版，先改英文。改名时旧 URL 写进 `docs/redirects.json`。指向 `docs/` 之外仓库文件的链接写 GitHub URL。
