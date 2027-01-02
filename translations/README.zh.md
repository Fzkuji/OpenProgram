<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../docs/images/logo-lockup.gif">
    <source media="(prefers-color-scheme: light)" srcset="../docs/images/logo-lockup-light.gif">
    <img src="../docs/images/logo-lockup.gif" alt="OpenProgram" width="440">
  </picture>
</p>

<!-- Compatibility anchors for existing incoming links. -->
<a id="1-agentic-function-the-primitive-everything-else-is-built-on"></a>
<a id="2-dag-context-for-native-multi-agent-systems"></a>
<a id="3-agentic-workflow-for-trustworthy-self-evolving-agents"></a>
<a id="4-event-infrastructure-for-proactive-agents"></a>
<a id="integrated-projects"></a>
<a id="why-openprogram"></a>
<a id="1-agentic-function--the-primitive-everything-else-is-built-on"></a>
<a id="2-dag-context--for-native-multi-agent-systems"></a>
<a id="3-agentic-workflow--for-trustworthy--self-evolving-agents"></a>
<a id="4-event-infrastructure--for-proactive-agents"></a>
<a id="also-in-the-product"></a>
<a id="quick-start"></a>
<a id="features"></a>
<a id="framework"></a>
<a id="workspace"></a>
<a id="agents-and-safety"></a>
<a id="models-and-integrations"></a>
<a id="acknowledgements"></a>

<p align="center"><b>一个窗口，管好你所有的 Agent 对话。</b> Claude Code、Codex、Gemini CLI 和你自己的 Agent 放在一起，哪个在跑、哪个在等你，一眼就能看到。<br>免费开源，支持 macOS、Windows 和 Linux。</p>

<p align="center">
  <a href="https://github.com/Fzkuji/OpenProgram/releases/latest"><img alt="版本" src="https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2FFzkuji%2FOpenProgram%2Fmain%2Fpyproject.toml&query=%24.project.version&label=version&color=blue&style=flat-square"></a>
  <a href="https://github.com/Fzkuji/OpenProgram/stargazers"><img alt="Star" src="https://img.shields.io/github/stars/Fzkuji/OpenProgram?style=flat-square"></a>
  <a href="https://github.com/Fzkuji/OpenProgram/blob/main/LICENSE"><img alt="许可证" src="https://img.shields.io/badge/license-AGPL--3.0-green?style=flat-square"></a>
  &nbsp;
  <a href="https://openprogram.io/"><b>官网</b></a> · <a href="https://openprogram.io/docs/README.zh.html"><b>文档</b></a> · <a href="https://openprogram.io/docs/install/download.zh.html"><b>下载 App</b></a><br>
  <a href="../README.md">English</a> · <a href="README.zh.md">简体中文</a> · <a href="README.zh-Hant.md">繁體中文</a> · <a href="README.ja.md">日本語</a> · <a href="README.ko.md">한국어</a> · <a href="README.es.md">Español</a> · <a href="README.fr.md">Français</a> · <a href="README.de.md">Deutsch</a> · <a href="README.pt-BR.md">Português</a> · <a href="README.ru.md">Русский</a>
</p>

<p align="center">
  <a href="https://openprogram.io/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="../docs/images/openprogram-tour-dark.webp">
      <source media="(prefers-color-scheme: light)" srcset="../docs/images/openprogram-tour-light.webp">
      <img src="../docs/images/openprogram-tour-light.webp" alt="OpenProgram 导览：一个任务从头到尾、常驻 Agent、多设备，以及能编写任何程序的 Agent" width="100%">
    </picture>
  </a>
</p>

<a id="install"></a>

## 安装

下载**桌面 App**（推荐），即可获得完整工作区——聊天、文件、终端、内置浏览器和电脑操作。App 会自动更新。

| 平台 | 下载 |
| --- | --- |
| **macOS**（13.5+） | [Apple Silicon (`.dmg`)](https://openprogram.io/latest.html?OpenProgram-mac-arm64.dmg) · [Intel (`.dmg`)](https://openprogram.io/latest.html?OpenProgram-mac-x64.dmg) |
| **Windows**（10/11，x64） | [安装包 (`.exe`)](https://openprogram.io/latest.html?OpenProgram-win-x64.exe) |
| **Linux**（glibc 2.35+） | [x86_64 `.deb`](https://openprogram.io/latest.html?OpenProgram-linux-amd64.deb) · [x86_64 `AppImage`](https://openprogram.io/latest.html?OpenProgram-linux-x86_64.AppImage) · [arm64 `.deb`](https://openprogram.io/latest.html?OpenProgram-linux-arm64.deb) · [arm64 `AppImage`](https://openprogram.io/latest.html?OpenProgram-linux-arm64.AppImage) |

打开 App，连接模型服务商，即可开始对话。所有安装包和校验和都在 [GitHub Releases](https://github.com/Fzkuji/OpenProgram/releases/latest)。

<details>
<summary><b>命令行（CLI）</b>——适合终端、服务器与 SSH</summary>

**macOS · Linux**

```bash
curl -fsSL https://openprogram.io/install | sh
```

**Windows（PowerShell）**

```powershell
irm https://openprogram.io/install.ps1 | iex
```

然后运行：

```bash
openprogram        # 连接模型，然后在终端里聊天
openprogram web    # 打开工作区，地址 http://localhost:18100
```

网站打不开时：`curl -fsSL https://raw.githubusercontent.com/Fzkuji/OpenProgram/main/docs/_static_root/install.sh | sh`。

</details>

更多方式：[全部下载](https://openprogram.io/docs/install/download.zh.html) · [安装说明](https://openprogram.io/docs/install/install.zh.html) · [快速上手](https://openprogram.io/docs/start/GETTING_STARTED.zh.html)。

## 为什么选 OpenProgram

<p align="center"><img src="../docs/images/agents-one-window.webp" alt="一个窗口，管好你所有的 Agent 对话。" width="560"></p>

<table>
<tr><td><b>也能用你的其他 Agent</b></td><td>Claude Code、Codex、Gemini CLI、OpenCode、Goose 等在同样的聊天里回答，可以在这台电脑、SSH 主机或 WSL 里运行。导入会带来它们的配置和对话。</td></tr>
<tr><td><b>一个工作区</b></td><td>聊天、文件、终端和内置浏览器并排摆开，可在桌面 App、网页界面、终端界面或 CLI 中使用。</td></tr>
<tr><td><b>Agent 就是 Python 程序</b></td><td>分支、重试和检查都是普通代码；<code>self(...)</code> 是一次模型调用。模型负责判断，Python 保证必须的步骤一定执行。</td></tr>
<tr><td><b>自己写工具</b></td><td>Agent 写一个带测试的 Python 小程序，检查通过后，任何对话都能调用它。</td></tr>
<tr><td><b>是图，不是聊天记录</b></td><td>每轮对话、模型调用和函数调用都是节点，可以查看、分支和重放。子 Agent 在自己的分支上工作，只交回结果。</td></tr>
<tr><td><b>受检查的决策</b></td><td>模型从固定选项里选，代码先验证再执行。</td></tr>
<tr><td><b>操作你的电脑</b></td><td>在后台操作桌面应用、浏览器页面和远程虚拟机，不占用你的屏幕。</td></tr>
<tr><td><b>常驻运行</b></td><td>定时任务、重启后继续的目标，以及在 Telegram、Discord、Slack 和微信里对话。</td></tr>
<tr><td><b>任意模型</b></td><td>300 多个服务商和本地模型；每个服务商可放多个密钥，到限额时自动切换。</td></tr>
</table>

每项功能及其设计：[功能索引](https://openprogram.io/docs/reference/design/README.zh.html)。

## 一眼看懂

```python
from openprogram import Agent, Context

support = Agent(instructions="Triage support tickets concisely.", tools=[])

def triage(ticket: str) -> str:
    """Classify the ticket, then draft a reply."""
    kind = support.choose(ticket, {"bug": "Software defect", "question": "Usage question"})
    if kind == "bug":
        logs = search_logs(ticket)  # 你自己的辅助函数
        return support("Reply using the ticket and logs.", context=Context({"ticket": ticket, "logs": logs}))
    return support("Draft a short reply.", context=Context({"ticket": ticket}))
```

参见[编写工作流](https://openprogram.io/docs/capabilities/workflows/authoring.zh.html)、[用 SDK 开发软件](https://openprogram.io/docs/capabilities/agentic-programming/embedding-in-your-own-stack.zh.html)与[软件即工具（`App` 与 `connect`）](https://openprogram.io/docs/capabilities/agentic-programming/software-as-tools.zh.html)。

## 动态

- **2026-12-15 · [v1.15.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.15.0)** — 工作台、置顶资源与统一文件预览工具栏，含 Pydantic 格式与共享错误的统一 Python SDK，合成器动画与字节码预编译加速，更稳妥的桌面全量更新重启，以及 iOS 行内思考翻译切换。
- **2026-12-11 · [v1.14.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.14.0)** — 零服务器 P2P QUIC/TURN/邮箱穿网、Windows 桌面端与 CLI 加固、企业级 Postgres RLS 与 Redis HA、Gemini Live/Veo，以及 GenAI OpenTelemetry 与 RunClient SDK。
- **2026-12-10 · [v1.12.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.12.0)** — 无服务器 P2P 多机协同网格、流式推测工具执行、开发服务器隧道与零密钥远程 MCP 能力代理。

<details>
<summary>更早</summary>

- **2026-12-09 · [v1.11.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.11.0)** — 统一 CommandPalette 搜索、侧边栏置顶项目、即时应用内更新重启、基于 SDK 重构的 Auto Research 与全面升级的 TUI/CLI。

- **2026-12-06 · [v1.10.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.10.0)** — 可靠的应用内壳层原地更新、DMG 历史桥接、更新准备阶段进度，以及统一的 macOS/Windows 系统代理识别。
- **2026-12-06 · [v1.9.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.9.0)** — 基于 Telegram 的原生 iOS 应用、SQLite FTS5 会话搜索、统一权限设置页与更稳健的内置 Tailscale。
- **2026-12-03 · [v1.8.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.8.0)** — 更小的按需下载安装包、增量应用更新、统一 Markdown/Mermaid/LaTeX/Diff 查看器与全局安全策略预设。
- **2026-11-30 · [v1.7.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.7.0)** — 自定义快捷键、实时查看外部 Agent 对话（Claude、Codex、Cursor、Hermes、Antigravity）、交互式 MCP 视图与更低内存占用的桌面 App。
- **2026-11-27 · [v1.6.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.6.0)** — 应用内增量更新、面向外部编程 Agent 的模型网关、Gemini CLI 对话与重绘的手机应用。
- **2026-11-25 · [v1.5.1](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.5.1)** — 用手机或在任何地方通过内置 Tailscale 访问这台电脑；对话可以交给 Codex 运行；应用可以导出成独立软件；新增截图工具。
- **2026-11-16 · [v1.4.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.4.0)** — 每个服务商可放多个密钥和登录，到限额时自动切换；回复按任务分块；定时任务有运行记录。
- **2026-11-15 · v1.3.0** — 服务商页面显示健康状态、额度和花费；Activity 列出对话里在工作的 Agent。
- **2026-11-14 · v1.2.0** — 同一对话的分支可以并行运行，停止立即生效，Windows App 上线。
- **2026-11-10 · v1.1.0** — 可以从任意一条已发送的消息回退；App 支持 Linux。
- **2026-11-06 · v1.0.0** — 1.x 的第一个版本：带分屏的桌面 App、后台运行的电脑操作、会议和常驻调度器。
- **2026-08-17 · v0.7.0** — 内置浏览器，与文件、对话和终端并排，Agent 可以读取并操作。
- **2026-03-31 · v0.1.0** — 第一个公开版本：Agentic 函数——由模型执行各步骤的 Python 函数，执行过程记录在上下文树中。

</details>

## 引用

```bibtex
@inproceedings{qi2026llmascode,
  title     = {LLM-as-Code: Agentic Programming for Agent Harness},
  author    = {Qi, Junjia and Fu, Zichuan and Gao, Jingtong and Zhang, Wenlin and Yan, Hanyu and Wu, Xian and Zhao, Xiangyu},
  booktitle = {KDD 2026 Workshop on Agentic Software Engineering (AgenticSE)},
  year      = {2026},
  url       = {https://arxiv.org/abs/2606.15874},
}

@inproceedings{fu2026selfevolving,
  title     = {Self-Evolving Agentic Workflows via Semantic Decomposition of Complex Tasks},
  author    = {Fu, Zichuan and Qi, Junjia and Wu, Xian and Zhang, Wenlin and Deng, Yimin and Guo, Kaifeng and Zhao, Xiangyu},
  booktitle = {NeurIPS 2026 Workshop on Interpreting Agent Behavior (IAB)},
  year      = {2026},
  url       = {https://arxiv.org/abs/2611.01840},
}
```

## 参与贡献

欢迎问题报告、复现、测试、文档和代码：[问题反馈](https://github.com/Fzkuji/OpenProgram/issues) · [拉取请求](https://github.com/Fzkuji/OpenProgram/pulls) · [贡献指南](../.github/CONTRIBUTING.md)。

<!-- contributors-avatars -->
<p>
<a href="https://github.com/FuzzyKuji"><img src="https://avatars.githubusercontent.com/u/9404270?v=4&amp;s=48" width="24" height="24" alt="Maintainer" /></a>
<a href="https://github.com/Qi202"><img src="https://github.com/Qi202.png?size=48" width="24" height="24" alt="Qi202" /></a>
<a href="https://github.com/GithungDang"><img src="https://github.com/GithungDang.png?size=48" width="24" height="24" alt="GithungDang" /></a>
<a href="https://github.com/basil-k-aji-dev"><img src="https://github.com/basil-k-aji-dev.png?size=48" width="24" height="24" alt="basil-k-aji-dev" /></a>
<a href="https://github.com/binyangzhu000-sudo"><img src="https://github.com/binyangzhu000-sudo.png?size=48" width="24" height="24" alt="binyangzhu000-sudo" /></a>
</p>
<!-- /contributors-avatars -->

## 许可证

[AGPL-3.0](../LICENSE) © 2026 FuzzyKuji。
