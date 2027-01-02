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

<p align="center"><b>一個視窗，管好你所有的 Agent 對話。</b> Claude Code、Codex、Gemini CLI 和你自己的 Agent 放在一起，哪個在跑、哪個在等你，一眼就能看到。<br>免費開源，支援 macOS、Windows 和 Linux。</p>

<p align="center">
  <a href="https://github.com/Fzkuji/OpenProgram/releases/latest"><img alt="版本" src="https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2FFzkuji%2FOpenProgram%2Fmain%2Fpyproject.toml&query=%24.project.version&label=version&color=blue&style=flat-square"></a>
  <a href="https://github.com/Fzkuji/OpenProgram/stargazers"><img alt="Stars" src="https://img.shields.io/github/stars/Fzkuji/OpenProgram?style=flat-square"></a>
  <a href="https://github.com/Fzkuji/OpenProgram/blob/main/LICENSE"><img alt="License" src="https://img.shields.io/badge/license-AGPL--3.0-green?style=flat-square"></a>
  &nbsp;
  <a href="https://openprogram.io/"><b>官網</b></a> · <a href="https://openprogram.io/docs/README.html"><b>文件</b></a> · <a href="https://openprogram.io/docs/install/download.html"><b>下載 App</b></a><br>
  <a href="../README.md">English</a> · <a href="README.zh.md">简体中文</a> · <a href="README.zh-Hant.md">繁體中文</a> · <a href="README.ja.md">日本語</a> · <a href="README.ko.md">한국어</a> · <a href="README.es.md">Español</a> · <a href="README.fr.md">Français</a> · <a href="README.de.md">Deutsch</a> · <a href="README.pt-BR.md">Português</a> · <a href="README.ru.md">Русский</a>
</p>

<p align="center">
  <a href="https://openprogram.io/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="../docs/images/openprogram-tour-dark.webp">
      <source media="(prefers-color-scheme: light)" srcset="../docs/images/openprogram-tour-light.webp">
      <img src="../docs/images/openprogram-tour-light.webp" alt="OpenProgram 導覽：一個任務從頭到尾、常駐 Agent、多裝置，以及能編寫任何程式的 Agent" width="100%">
    </picture>
  </a>
</p>

<a id="install"></a>

## 安裝

下載**桌面 App**（推薦），即可獲得完整工作區——聊天、檔案、終端機、內建瀏覽器和電腦操作。App 會自動更新。

| 平台 | 下載 |
| --- | --- |
| **macOS**（13.5+） | [Apple Silicon (`.dmg`)](https://openprogram.io/latest.html?OpenProgram-mac-arm64.dmg) · [Intel (`.dmg`)](https://openprogram.io/latest.html?OpenProgram-mac-x64.dmg) |
| **Windows**（10/11，x64） | [安裝程式 (`.exe`)](https://openprogram.io/latest.html?OpenProgram-win-x64.exe) |
| **Linux**（glibc 2.35+） | [x86_64 `.deb`](https://openprogram.io/latest.html?OpenProgram-linux-amd64.deb) · [x86_64 `AppImage`](https://openprogram.io/latest.html?OpenProgram-linux-x86_64.AppImage) · [arm64 `.deb`](https://openprogram.io/latest.html?OpenProgram-linux-arm64.deb) · [arm64 `AppImage`](https://openprogram.io/latest.html?OpenProgram-linux-arm64.AppImage) |

打開 App，連接模型服務商，即可開始對話。所有安裝包與校驗碼皆位於 [GitHub Releases](https://github.com/Fzkuji/OpenProgram/releases/latest)。

<details>
<summary><b>命令列（CLI）</b>——適合終端機、伺服器與 SSH</summary>

**macOS · Linux**

```bash
curl -fsSL https://openprogram.io/install | sh
```

**Windows（PowerShell）**

```powershell
irm https://openprogram.io/install.ps1 | iex
```

接著執行：

```bash
openprogram        # 連接模型，然後在終端機裡聊天
openprogram web    # 開啟工作區，網址 http://localhost:18100
```

網站無法連線時：`curl -fsSL https://raw.githubusercontent.com/Fzkuji/OpenProgram/main/docs/_static_root/install.sh | sh`。

</details>

更多方式：[全部下載](https://openprogram.io/docs/install/download.html) · [安裝說明](https://openprogram.io/docs/install/install.html) · [快速上手](https://openprogram.io/docs/start/GETTING_STARTED.html)。

## 為什麼選 OpenProgram

<p align="center"><img src="../docs/images/agents-one-window.webp" alt="一個視窗，管好你所有的 Agent 對話。" width="560"></p>

<table>
<tr><td><b>也能用你的其他 Agent</b></td><td>Claude Code、Codex、Gemini CLI、OpenCode、Goose 等在同樣的聊天裡回答，可以在這台電腦、SSH 主機或 WSL 裡執行。匯入會帶來它們的設定和對話。</td></tr>
<tr><td><b>一個工作區</b></td><td>聊天、檔案、終端機和內建瀏覽器並排呈現，可在桌面 App、網頁介面、終端介面或 CLI 中使用。</td></tr>
<tr><td><b>Agent 就是 Python 程式</b></td><td>分支、重試和檢查都是一般的程式碼；<code>self(...)</code> 是一次模型呼叫。模型負責判斷，Python 確保必要的步驟一定會執行。</td></tr>
<tr><td><b>自己寫工具</b></td><td>Agent 寫一個帶測試的 Python 小程式，檢查通過後，任何對話都能呼叫它。</td></tr>
<tr><td><b>是圖，不是對話記錄</b></td><td>每輪對話、模型呼叫和函式呼叫都是節點，可以檢視、分支和重播。子 Agent 在自己的分支上工作，只交回結果。</td></tr>
<tr><td><b>受檢查的決策</b></td><td>模型從固定選項中挑選，程式碼先驗證再執行。</td></tr>
<tr><td><b>操作你的電腦</b></td><td>在背景操作桌面應用程式、瀏覽器頁面和遠端虛擬機，不佔用你的螢幕。</td></tr>
<tr><td><b>常駐執行</b></td><td>排程任務、重新啟動後繼續的目標，以及在 Telegram、Discord、Slack 和微信裡對話。</td></tr>
<tr><td><b>任何模型</b></td><td>300 多個服務商與本機模型；每個服務商可放多組金鑰，到達限額時自動切換。</td></tr>
</table>

每項功能及其設計：[功能索引](https://openprogram.io/docs/reference/design/README.html)。

## 一眼看懂

```python
from openprogram import Agent, Context

support = Agent(instructions="Triage support tickets concisely.", tools=[])

def triage(ticket: str) -> str:
    """Classify the ticket, then draft a reply."""
    kind = support.choose(ticket, {"bug": "Software defect", "question": "Usage question"})
    if kind == "bug":
        logs = search_logs(ticket)  # 你自己的輔助函式
        return support("Reply using the ticket and logs.", context=Context({"ticket": ticket, "logs": logs}))
    return support("Draft a short reply.", context=Context({"ticket": ticket}))
```

參見[編寫工作流](https://openprogram.io/docs/capabilities/workflows/authoring.zh.html)、[用 SDK 開發軟體](https://openprogram.io/docs/capabilities/agentic-programming/embedding-in-your-own-stack.zh.html)與[軟體即工具（`App` 與 `connect`）](https://openprogram.io/docs/capabilities/agentic-programming/software-as-tools.zh.html)。

## 動態

- **2026-12-15 · [v1.15.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.15.0)** — 工作台、釘選資源與統一檔案預覽工具列，含 Pydantic 格式與共享錯誤的統一 Python SDK，合成器動畫與位元組碼預編譯加速，更穩妥的桌面全量更新重啟，以及 iOS 行內思考翻譯切換。
- **2026-12-11 · [v1.14.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.14.0)** — 零伺服器 P2P QUIC/TURN/信箱穿網、Windows 桌面端與 CLI 加固、企業級 Postgres RLS 與 Redis HA、Gemini Live/Veo，以及 GenAI OpenTelemetry 與 RunClient SDK。
- **2026-12-10 · [v1.12.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.12.0)** — 無伺服器 P2P 多機協同網格、串流推測工具執行、開發伺服器通道與零密鑰遠端 MCP 能力代理。

<details>
<summary>更早</summary>

- **2026-12-09 · [v1.11.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.11.0)** — 統一 CommandPalette 搜尋、側邊欄釘選項目、即時應用內更新重啟、基於 SDK 重構的 Auto Research 與全面升級的 TUI/CLI。

- **2026-12-06 · [v1.10.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.10.0)** — 可靠的應用內殼層原地更新、DMG 歷史橋接、更新準備階段進度，以及統一的 macOS/Windows 系統代理識別。
- **2026-12-06 · [v1.9.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.9.0)** — 基於 Telegram 的原生 iOS App、SQLite FTS5 會話搜尋、統一權限設定頁與更穩健的內建 Tailscale。
- **2026-12-03 · [v1.8.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.8.0)** — 更小的按需下載安裝包、增量應用更新、統一 Markdown/Mermaid/LaTeX/Diff 檢視器與全域安全策略預設。
- **2026-11-30 · [v1.7.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.7.0)** — 自訂快速鍵、即時檢視外部 Agent 對話（Claude、Codex、Cursor、Hermes、Antigravity）、互動式 MCP 檢視與更低記憶體佔用的桌面 App。
- **2026-11-27 · [v1.6.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.6.0)** — 應用內增量更新、面向外部程式設計 Agent 的模型閘道、Gemini CLI 對話與重繪的手機 App。
- **2026-11-25 · [v1.5.1](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.5.1)** — 用手機或在任何地方透過內建 Tailscale 存取這台電腦；對話可以交給 Codex 執行；應用程式可以匯出成獨立軟體；新增截圖工具。
- **2026-11-16 · [v1.4.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.4.0)** — 每個服務商可放多組金鑰與登入，到達限額時自動切換；回覆依任務分塊；排程任務有執行紀錄。
- **2026-11-15 · v1.3.0** — 服務商頁面顯示健康狀態、額度與花費；Activity 列出對話中工作的 Agent。
- **2026-11-14 · v1.2.0** — 同一對話的分支可以並行執行，停止立即生效，Windows App 上線。
- **2026-11-10 · v1.1.0** — 可以從任一則已傳送的訊息回退；App 支援 Linux。
- **2026-11-06 · v1.0.0** — 1.x 的第一個版本：具分割畫面的桌面 App、背景執行的電腦操作、會議與常駐排程器。
- **2026-08-17 · v0.7.0** — 內建瀏覽器，與檔案、對話和終端機並排，Agent 可以讀取並操作。
- **2026-03-31 · v0.1.0** — 第一個公開版本：Agentic 函式——由模型執行各步驟的 Python 函式，執行過程記錄在脈絡樹中。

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

## 參與貢獻

歡迎問題回報、重現、測試、文件與程式碼：[問題回報](https://github.com/Fzkuji/OpenProgram/issues) · [拉取請求](https://github.com/Fzkuji/OpenProgram/pulls) · [貢獻指南](../.github/CONTRIBUTING.md)。

<!-- contributors-avatars -->
<p>
<a href="https://github.com/FuzzyKuji"><img src="https://avatars.githubusercontent.com/u/9404270?v=4&amp;s=48" width="24" height="24" alt="Maintainer" /></a>
<a href="https://github.com/Qi202"><img src="https://github.com/Qi202.png?size=48" width="24" height="24" alt="Qi202" /></a>
<a href="https://github.com/GithungDang"><img src="https://github.com/GithungDang.png?size=48" width="24" height="24" alt="GithungDang" /></a>
<a href="https://github.com/basil-k-aji-dev"><img src="https://github.com/basil-k-aji-dev.png?size=48" width="24" height="24" alt="basil-k-aji-dev" /></a>
<a href="https://github.com/binyangzhu000-sudo"><img src="https://github.com/binyangzhu000-sudo.png?size=48" width="24" height="24" alt="binyangzhu000-sudo" /></a>
</p>
<!-- /contributors-avatars -->

## 授權

[AGPL-3.0](../LICENSE) © 2026 FuzzyKuji。
