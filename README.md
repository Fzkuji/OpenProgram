<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/logo-lockup.gif">
    <source media="(prefers-color-scheme: light)" srcset="docs/images/logo-lockup-light.gif">
    <img src="docs/images/logo-lockup.gif" alt="OpenProgram" width="440">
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

<p align="center"><b>All your agents in one window.</b> Run Claude Code, Codex, Gemini CLI and your own agents side by side, and see at a glance which are running and which need you.<br>Free and open source, for macOS, Windows and Linux.</p>

<p align="center">
  <a href="https://github.com/Fzkuji/OpenProgram/releases/latest"><img alt="Version" src="https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2FFzkuji%2FOpenProgram%2Fmain%2Fpyproject.toml&query=%24.project.version&label=version&color=blue&style=flat-square"></a>
  <a href="https://github.com/Fzkuji/OpenProgram/stargazers"><img alt="Stars" src="https://img.shields.io/github/stars/Fzkuji/OpenProgram?style=flat-square"></a>
  <a href="https://github.com/Fzkuji/OpenProgram/blob/main/LICENSE"><img alt="License" src="https://img.shields.io/badge/license-AGPL--3.0-green?style=flat-square"></a>
  &nbsp;
  <a href="https://openprogram.io/"><b>Website</b></a> · <a href="https://openprogram.io/docs/"><b>Docs</b></a> · <a href="https://openprogram.io/docs/install/download.html"><b>Download the App</b></a><br>
  <a href="README.md">English</a> · <a href="translations/README.zh.md">简体中文</a> · <a href="translations/README.zh-Hant.md">繁體中文</a> · <a href="translations/README.ja.md">日本語</a> · <a href="translations/README.ko.md">한국어</a> · <a href="translations/README.es.md">Español</a> · <a href="translations/README.fr.md">Français</a> · <a href="translations/README.de.md">Deutsch</a> · <a href="translations/README.pt-BR.md">Português</a> · <a href="translations/README.ru.md">Русский</a>
</p>

<p align="center">
  <a href="https://openprogram.io/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/images/openprogram-tour-dark.webp">
      <source media="(prefers-color-scheme: light)" srcset="docs/images/openprogram-tour-light.webp">
      <img src="docs/images/openprogram-tour-light.webp" alt="OpenProgram tour: one task from start to finish, always-on agents, every device, other agents run in one place, and agents that program anything" width="100%">
    </picture>
  </a>
</p>

<a id="install"></a>

## Install

Download the **Desktop App** (recommended) for the full workspace — chat, files, terminals, a built-in browser and computer use. The App updates itself automatically.

| Platform | Download |
| --- | --- |
| **macOS** (13.5+) | [Apple Silicon (`.dmg`)](https://openprogram.io/latest.html?OpenProgram-mac-arm64.dmg) · [Intel (`.dmg`)](https://openprogram.io/latest.html?OpenProgram-mac-x64.dmg) |
| **Windows** (10/11, x64) | [Installer (`.exe`)](https://openprogram.io/latest.html?OpenProgram-win-x64.exe) |
| **Linux** (glibc 2.35+) | [x86_64 `.deb`](https://openprogram.io/latest.html?OpenProgram-linux-amd64.deb) · [x86_64 `AppImage`](https://openprogram.io/latest.html?OpenProgram-linux-x86_64.AppImage) · [arm64 `.deb`](https://openprogram.io/latest.html?OpenProgram-linux-arm64.deb) · [arm64 `AppImage`](https://openprogram.io/latest.html?OpenProgram-linux-arm64.AppImage) |

Open the App, connect a model provider, and start chatting. All packages and checksums are on [GitHub Releases](https://github.com/Fzkuji/OpenProgram/releases/latest).

<details>
<summary><b>Command line (CLI)</b> — for terminals, servers and SSH</summary>

**macOS · Linux**

```bash
curl -fsSL https://openprogram.io/install | sh
```

**Windows (PowerShell)**

```powershell
irm https://openprogram.io/install.ps1 | iex
```

Then run:

```bash
openprogram        # connect a model, then chat in the terminal
openprogram web    # open the workspace at http://localhost:18100
```

If the website does not answer: `curl -fsSL https://raw.githubusercontent.com/Fzkuji/OpenProgram/main/docs/_static_root/install.sh | sh`.

</details>

More options: [all downloads](https://openprogram.io/docs/install/download.html) · [installation guide](https://openprogram.io/docs/install/install.html) · [getting started](https://openprogram.io/docs/start/GETTING_STARTED.html).

## Why OpenProgram

<p align="center"><img src="docs/images/agents-one-window.webp" alt="All your agents in one window." width="560"></p>

<table>
<tr><td><b>Your other agents, too</b></td><td>Claude Code, Codex, Gemini CLI, OpenCode, Goose and others answer in the same chats, on this computer, over SSH or in WSL. Import brings over their setup and conversations.</td></tr>
<tr><td><b>One workspace</b></td><td>Chats, files, terminals and a built-in browser side by side, in the desktop App, the web UI, a terminal UI or the CLI.</td></tr>
<tr><td><b>Agents are Python programs</b></td><td>Branches, retries and checks are ordinary code; <code>self(...)</code> is a model call. The model decides, and Python makes sure the required steps run.</td></tr>
<tr><td><b>They write their own tools</b></td><td>An agent writes a small Python program with tests. Once the check passes, any chat can call it.</td></tr>
<tr><td><b>A graph, not a transcript</b></td><td>Every turn, model call and function call is a node you can inspect, branch and replay. Sub-agents work on their own branch and hand back only the result.</td></tr>
<tr><td><b>Checked decisions</b></td><td>The model picks from a fixed menu, and code validates the pick before anything runs.</td></tr>
<tr><td><b>Operates your computer</b></td><td>Drives desktop apps, browser pages and remote VMs in the background, without taking over your screen.</td></tr>
<tr><td><b>Always on</b></td><td>Scheduled tasks, goals that survive restarts, and chat from Telegram, Discord, Slack and WeChat.</td></tr>
<tr><td><b>Any model</b></td><td>300+ providers and local models; several keys per provider, switched automatically at a limit.</td></tr>
</table>

Every feature, with its design: [feature index](https://openprogram.io/docs/reference/design/README.html).

## A quick look

```python
from openprogram import Agent, Context

support = Agent(instructions="Triage support tickets concisely.", tools=[])

def triage(ticket: str) -> str:
    """Classify the ticket, then draft a reply."""
    kind = support.choose(ticket, {"bug": "Software defect", "question": "Usage question"})
    if kind == "bug":
        logs = search_logs(ticket)  # your own helper
        return support("Reply using the ticket and logs.", context=Context({"ticket": ticket, "logs": logs}))
    return support("Draft a short reply.", context=Context({"ticket": ticket}))
```

See [writing workflows](https://openprogram.io/docs/capabilities/workflows/authoring.html), [building software with the SDK](https://openprogram.io/docs/capabilities/agentic-programming/embedding-in-your-own-stack.html), and [software as tools (`App` & `connect`)](https://openprogram.io/docs/capabilities/agentic-programming/software-as-tools.html).

## News

- **2027-01-01 · [v1.18.1](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.18.1)** — Voice notes on iOS and Web, Memory overhaul, CLM-Epoch and provider-native compaction with deferred tool schemas, Workbench V2 with Run DAG and Session Overview, rich mentions and split-diff review/rewind, Feishu/DingTalk gateways, Worker-held waiting queues, fast native folder picking, and a lean SQLite-only runtime with an updated Desktop App shell.
- **2026-12-28 · [v1.18.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.18.0)** — Simultaneous background multi-app control and faster visual targeting in Live Control, thinking-level and fast-tier updates for GPT-6.x and Claude 5.x models, streamlined personal permission defaults, major runtime performance fixes, desktop worker-switch recovery, and iOS branch-scoped controls.
- **2026-12-26 · [v1.17.1](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.17.1)** — Project access restrictions, terminal approvals, branch-specific context usage and concurrent voice tasks.
- **2026-12-25 · [v1.17.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.17.0)** — One list of your own devices, sharing by link, knowledge collections and research with numbered sources, a project board, a protected form for passwords, voice conversations and dictation, and a rewind that also covers what commands changed.
- **2026-12-24 · [v1.16.1](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.16.1)** — Memory that no longer grows while OpenProgram runs, HEIC pictures, a cloned project that can grant itself no permission, and a rewind that keeps the last copy of a file in more cases.
- **2026-12-23 · [v1.16.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.16.0)** — One record per conversation for less work when opening, sending and stopping, existing conversations converted in the background, OpenProgram on ordinary Windows, project skills with trust, and a rewind that keeps the last copy of every file.
- **2026-12-16 · [v1.15.3](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.15.3)** — Full-platform self-update hardening (`C:\Program Files` write probes, Windows swap retries, CDN redirect recovery, and macOS/Linux symlink safety), channel/project/pairing binding fixes, and dark-mode inline code polish.
- **2026-12-15 · [v1.15.2](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.15.2)** — Idle auto-update scheduling with in-place hot switching, faster Windows desktop cold start and tab rendering, iOS project/agent/mesh new-chat fixes, `computer_use` tab/title alignment, POSIX launcher fix, and `--full` installer patch releases.
- **2026-12-15 · [v1.15.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.15.0)** — Workbenches, pinned resources and shared preview toolbar, unified Python SDK with Pydantic formats, faster compositor-driven UI and bytecode warm-up, safer Desktop full-update restarts, and iOS inline thinking translation.
- **2026-12-11 · [v1.14.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.14.0)** — Zero-server P2P QUIC/TURN/mailbox mesh, Windows Desktop & CLI hardening, enterprise Postgres RLS & Redis HA, Gemini Live/Veo, and GenAI OpenTelemetry + RunClient SDK.
- **2026-12-10 · [v1.12.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.12.0)** — Serverless P2P multi-computer mesh, streaming speculative tool execution, dev-server tunneling, and zero-secret remote MCP capability proxy.

<details>
<summary>Earlier</summary>

- **2026-12-09 · [v1.11.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.11.0)** — Unified CommandPalette search, pinned sidebar items, instant in-app update restarts, rebuilt Auto Research app, and overhauled TUI/CLI.

- **2026-12-06 · [v1.10.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.10.0)** — Reliable in-place App shell updates, DMG history bridging, live update preparation phases, and unified macOS/Windows system proxy resolution.
- **2026-12-06 · [v1.9.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.9.0)** — Native Telegram-based iOS app, SQLite FTS5 session search, unified Permissions settings, and resilient embedded Tailscale.
- **2026-12-03 · [v1.8.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.8.0)** — Smaller installer with on-demand features, incremental App updates, unified Markdown/Mermaid/LaTeX/Diff viewer, and security policy presets.
- **2026-11-30 · [v1.7.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.7.0)** — Custom keyboard shortcuts, live external agent chats (Claude, Codex, Cursor, Hermes, Antigravity), interactive MCP views, and faster memory-lean Desktop App.
- **2026-11-27 · [v1.6.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.6.0)** — In-app incremental updates, model gateway for external coding agents, Gemini CLI chats, and redrawn mobile app.
- **2026-11-25 · [v1.5.1](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.5.1)** — Reach this computer from a phone or from anywhere with Tailscale built in, chats on Codex, applications that export as software of their own, and a screenshot tool.
- **2026-11-16 · [v1.4.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.4.0)** — Several keys and sign-ins per provider with automatic switching at a limit, task blocks in replies, and a run history for scheduled tasks.
- **2026-11-15 · v1.3.0** — A Providers page with health, quota and spend; the agents working in a conversation listed in Activity.
- **2026-11-14 · v1.2.0** — Branches of one conversation run side by side, Stop takes effect at once, and the Windows App arrives.
- **2026-11-10 · v1.1.0** — Rewind from any sent message; the App comes to Linux.
- **2026-11-06 · v1.0.0** — First release of the 1.x line: desktop App with split views, background computer use, meetings and an always-on scheduler.
- **2026-08-17 · v0.7.0** — A built-in browser beside files, chat and the terminal, which agents can read and operate.
- **2026-03-31 · v0.1.0** — First public release: agentic functions, Python functions whose steps a model carries out, recorded in a context tree.

</details>

## Citation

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

## Contributing

Reports, reproductions, tests, docs and code are all welcome: [issues](https://github.com/Fzkuji/OpenProgram/issues) · [pull requests](https://github.com/Fzkuji/OpenProgram/pulls) · [contributing guide](.github/CONTRIBUTING.md).

<!-- contributors-avatars -->
<p>
<a href="https://github.com/FuzzyKuji"><img src="https://avatars.githubusercontent.com/u/9404270?v=4&amp;s=48" width="24" height="24" alt="Maintainer" /></a>
<a href="https://github.com/Qi202"><img src="https://github.com/Qi202.png?size=48" width="24" height="24" alt="Qi202" /></a>
<a href="https://github.com/GithungDang"><img src="https://github.com/GithungDang.png?size=48" width="24" height="24" alt="GithungDang" /></a>
<a href="https://github.com/basil-k-aji-dev"><img src="https://github.com/basil-k-aji-dev.png?size=48" width="24" height="24" alt="basil-k-aji-dev" /></a>
<a href="https://github.com/binyangzhu000-sudo"><img src="https://github.com/binyangzhu000-sudo.png?size=48" width="24" height="24" alt="binyangzhu000-sudo" /></a>
</p>
<!-- /contributors-avatars -->

## License

[AGPL-3.0](LICENSE) © 2026 FuzzyKuji.

## Acknowledgements

OpenProgram follows, and in places ports code from, these open-source projects: [magpie](https://github.com/yetone/magpie), [T3 Code](https://github.com/pingdotgg/t3code), [Paseo](https://github.com/getpaseo/paseo), [Codex](https://github.com/openai/codex), [Pi](https://github.com/earendil-works/pi), [Oh My Pi](https://github.com/can1357/oh-my-pi), [OpenClaw](https://github.com/openclaw/openclaw), [Hermes Agent](https://github.com/NousResearch/hermes-agent), [OpenCode](https://github.com/sst/opencode), [Claude Code UI](https://github.com/siteboon/claudecodeui), [cua](https://github.com/trycua/cua), [Telegram iOS](https://github.com/TelegramMessenger/Telegram-iOS), [Snow Shot](https://github.com/mg-chao/snow-shot) and [dsh-mobile](https://github.com/saya-ch/dsh-mobile). Thank you to their authors.
