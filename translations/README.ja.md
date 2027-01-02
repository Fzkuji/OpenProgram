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

<p align="center"><b>すべてのエージェントを、ひとつのウィンドウで。</b> Claude Code、Codex、Gemini CLI と自作のエージェントを並べて動かし、どれが実行中で、どれがあなたを待っているかをひと目で確認できます。<br>無料のオープンソースで、macOS、Windows、Linux に対応しています。</p>

<p align="center">
  <a href="https://github.com/Fzkuji/OpenProgram/releases/latest"><img alt="バージョン" src="https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2FFzkuji%2FOpenProgram%2Fmain%2Fpyproject.toml&query=%24.project.version&label=version&color=blue&style=flat-square"></a>
  <a href="https://github.com/Fzkuji/OpenProgram/stargazers"><img alt="Stars" src="https://img.shields.io/github/stars/Fzkuji/OpenProgram?style=flat-square"></a>
  <a href="https://github.com/Fzkuji/OpenProgram/blob/main/LICENSE"><img alt="License" src="https://img.shields.io/badge/license-AGPL--3.0-green?style=flat-square"></a>
  &nbsp;
  <a href="https://openprogram.io/"><b>ウェブサイト</b></a> · <a href="https://openprogram.io/docs/"><b>ドキュメント</b></a> · <a href="https://openprogram.io/docs/install/download.html"><b>App をダウンロード</b></a><br>
  <a href="../README.md">English</a> · <a href="README.zh.md">简体中文</a> · <a href="README.zh-Hant.md">繁體中文</a> · <a href="README.ja.md">日本語</a> · <a href="README.ko.md">한국어</a> · <a href="README.es.md">Español</a> · <a href="README.fr.md">Français</a> · <a href="README.de.md">Deutsch</a> · <a href="README.pt-BR.md">Português</a> · <a href="README.ru.md">Русский</a>
</p>

<p align="center">
  <a href="https://openprogram.io/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="../docs/images/openprogram-tour-dark.webp">
      <source media="(prefers-color-scheme: light)" srcset="../docs/images/openprogram-tour-light.webp">
      <img src="../docs/images/openprogram-tour-light.webp" alt="OpenProgram ツアー：タスクの開始から完了まで、常駐エージェント、あらゆるデバイス、何でもプログラムするエージェント" width="100%">
    </picture>
  </a>
</p>

<a id="install"></a>

## インストール

チャット、ファイル、ターミナル、内蔵ブラウザー、PC 操作をまとめたワークスペースが使える **デスクトップ App**（推奨）をダウンロードしてください。App は自動で更新されます。

| プラットフォーム | ダウンロード |
| --- | --- |
| **macOS**（13.5+） | [Apple Silicon (`.dmg`)](https://openprogram.io/latest.html?OpenProgram-mac-arm64.dmg) · [Intel (`.dmg`)](https://openprogram.io/latest.html?OpenProgram-mac-x64.dmg) |
| **Windows**（10/11、x64） | [インストーラー (`.exe`)](https://openprogram.io/latest.html?OpenProgram-win-x64.exe) |
| **Linux**（glibc 2.35+） | [x86_64 `.deb`](https://openprogram.io/latest.html?OpenProgram-linux-amd64.deb) · [x86_64 `AppImage`](https://openprogram.io/latest.html?OpenProgram-linux-x86_64.AppImage) · [arm64 `.deb`](https://openprogram.io/latest.html?OpenProgram-linux-arm64.deb) · [arm64 `AppImage`](https://openprogram.io/latest.html?OpenProgram-linux-arm64.AppImage) |

App を開き、モデルプロバイダーを接続すればチャットを始められます。すべてのパッケージとチェックサムは [GitHub Releases](https://github.com/Fzkuji/OpenProgram/releases/latest) にあります。

<details>
<summary><b>コマンドライン（CLI）</b> — ターミナル、サーバー、SSH 向け</summary>

**macOS · Linux**

```bash
curl -fsSL https://openprogram.io/install | sh
```

**Windows（PowerShell）**

```powershell
irm https://openprogram.io/install.ps1 | iex
```

続いて実行：

```bash
openprogram        # モデルを接続し、ターミナルでチャット
openprogram web    # ワークスペースを開く（http://localhost:18100）
```

Web サイトに接続できない場合：`curl -fsSL https://raw.githubusercontent.com/Fzkuji/OpenProgram/main/docs/_static_root/install.sh | sh`。

</details>

その他の方法：[すべてのダウンロード](https://openprogram.io/docs/install/download.html) · [インストールガイド](https://openprogram.io/docs/install/install.html) · [はじめに](https://openprogram.io/docs/start/GETTING_STARTED.html)。

## OpenProgram を選ぶ理由

<p align="center"><img src="../docs/images/agents-one-window.webp" alt="すべてのエージェントを、ひとつのウィンドウで。" width="560"></p>

<table>
<tr><td><b>ほかのエージェントも</b></td><td>Claude Code、Codex、Gemini CLI、OpenCode、Goose などが同じチャットで応答します。このコンピューター、SSH 先、WSL のいずれでも動きます。インポートで設定と会話を引き継げます。</td></tr>
<tr><td><b>ひとつのワークスペース</b></td><td>チャット、ファイル、ターミナル、内蔵ブラウザーを並べて表示。デスクトップ App、Web UI、TUI、CLI で使えます。</td></tr>
<tr><td><b>エージェントは Python プログラム</b></td><td>分岐、リトライ、チェックは普通のコードで、<code>self(...)</code> がモデル呼び出しです。判断はモデルが行い、必要な手順は Python が確実に実行します。</td></tr>
<tr><td><b>自分のツールを自分で書く</b></td><td>エージェントがテスト付きの小さな Python プログラムを書きます。チェックに通ると、どのチャットからでも呼び出せます。</td></tr>
<tr><td><b>会話履歴ではなくグラフ</b></td><td>ターン、モデル呼び出し、関数呼び出しはすべてノードとなり、確認、分岐、再実行ができます。サブエージェントは自分のブランチで動き、結果だけを返します。</td></tr>
<tr><td><b>検証付きの判断</b></td><td>モデルは決められた選択肢から選び、実行前にコードがその選択を検証します。</td></tr>
<tr><td><b>コンピューターを操作</b></td><td>デスクトップアプリ、ブラウザーのページ、リモート VM をバックグラウンドで操作し、画面を占有しません。</td></tr>
<tr><td><b>常駐</b></td><td>スケジュールタスク、再起動後も続くゴール、Telegram、Discord、Slack、WeChat からのチャット。</td></tr>
<tr><td><b>どのモデルでも</b></td><td>300 以上のプロバイダーとローカルモデル。プロバイダーごとに複数のキーを持ち、上限に達すると自動で切り替えます。</td></tr>
</table>

すべての機能とその設計：[機能一覧](https://openprogram.io/docs/reference/design/README.html)。

## ひと目でわかる

```python
from openprogram import Agent, Context

support = Agent(instructions="Triage support tickets concisely.", tools=[])

def triage(ticket: str) -> str:
    """Classify the ticket, then draft a reply."""
    kind = support.choose(ticket, {"bug": "Software defect", "question": "Usage question"})
    if kind == "bug":
        logs = search_logs(ticket)  # 自分で用意するヘルパー関数
        return support("Reply using the ticket and logs.", context=Context({"ticket": ticket, "logs": logs}))
    return support("Draft a short reply.", context=Context({"ticket": ticket}))
```

[ワークフローの書き方](https://openprogram.io/docs/capabilities/workflows/authoring.html)、[SDK によるソフトウェア開発](https://openprogram.io/docs/capabilities/agentic-programming/embedding-in-your-own-stack.html)、および[ツールとしてのソフトウェア（`App` と `connect`）](https://openprogram.io/docs/capabilities/agentic-programming/software-as-tools.html)を参照してください。

## ニュース

- **2026-12-15 · [v1.15.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.15.0)** — ワークベンチ・ピン留めリソース・共通プレビューツールバー、Pydantic 形式対応の統一 Python SDK、コンポジターアニメーションとバイトコード事前コンパイルによる高速化、安全なデスクトップ完全更新再起動、iOS インライン思考翻訳トグル。
- **2026-12-11 · [v1.14.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.14.0)** — サーバーレス P2P QUIC/TURN/メールボックスメッシュ、Windows デスクトップ・CLI の強化、エンタープライズ Postgres RLS & Redis HA、Gemini Live/Veo、GenAI OpenTelemetry + RunClient SDK。
- **2026-12-10 · [v1.12.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.12.0)** — サーバーレス P2P マルチコンピューターメッシュ、ストリーミング投機的ツール実行、開発サーバー トンネリング、ゼロシークレット遠隔 MCP 機能プロキシ。

<details>
<summary>以前のリリース</summary>

- **2026-12-09 · [v1.11.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.11.0)** — 統合 CommandPalette 検索、サイドバーのピン留め、即時アプリ内アップデート再起動、SDK ベースで再構築した Auto Research、刷新された TUI/CLI。

- **2026-12-06 · [v1.10.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.10.0)** — 確実なアプリ内シェル上書きアップデート、DMG 履歴ブリッジ、準備フェーズの進捗表示、macOS/Windows システムプロキシ統合解決。
- **2026-12-06 · [v1.9.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.9.0)** — Telegram ベースのネイティブ iOS アプリ、SQLite FTS5 セッション検索、統合権限設定ページ、安定化した内蔵 Tailscale。
- **2026-12-03 · [v1.8.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.8.0)** — オンデマンド機能による軽量インストーラー、差分アプリ更新、統合 Markdown/Mermaid/LaTeX/Diff ビューアー、セキュリティポリシー プリセット。
- **2026-11-30 · [v1.7.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.7.0)** — カスタムショートカット、外部エージェント（Claude・Codex・Cursor・Hermes・Antigravity）のリアルタイムチャット表示、対話型 MCP ビュー、省メモリ・高速化したデスクトップ App。
- **2026-11-27 · [v1.6.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.6.0)** — アプリ内差分アップデート、外部コーディングエージェント向けモデルゲートウェイ、Gemini CLI チャット、刷新されたモバイルアプリ。
- **2026-11-25 · [v1.5.1](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.5.1)** — スマートフォンや内蔵 Tailscale でどこからでもこのコンピューターに接続、Codex で動くチャット、単体のソフトウェアとして書き出せるアプリケーション、スクリーンショットツール。
- **2026-11-16 · [v1.4.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.4.0)** — プロバイダーごとに複数のキーとサインインを持ち、上限に達すると自動で切り替え。返信はタスクブロックにまとまり、スケジュールタスクに実行履歴が付きました。
- **2026-11-15 · v1.3.0** — 状態・クォータ・利用額を示すプロバイダーページ、会話で動くエージェントを Activity に一覧表示。
- **2026-11-14 · v1.2.0** — 1 つの会話のブランチを並行実行、停止は即時に反映、Windows App を提供。
- **2026-11-10 · v1.1.0** — 送信済みの任意のメッセージから巻き戻し。App が Linux に対応。
- **2026-11-06 · v1.0.0** — 1.x 系の最初のリリース：分割ビューのデスクトップ App、バックグラウンドのコンピューター操作、会議、常駐スケジューラー。
- **2026-08-17 · v0.7.0** — ファイル、チャット、ターミナルの隣に内蔵ブラウザー。エージェントが読み取り、操作できます。
- **2026-03-31 · v0.1.0** — 最初の公開リリース：エージェント関数。モデルが各ステップを実行する Python 関数で、実行はコンテキストツリーに記録されます。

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

## コントリビュート

報告、再現、テスト、ドキュメント、コードのいずれも歓迎します：[Issues](https://github.com/Fzkuji/OpenProgram/issues) · [Pull requests](https://github.com/Fzkuji/OpenProgram/pulls) · [コントリビューションガイド](../.github/CONTRIBUTING.md)。

<!-- contributors-avatars -->
<p>
<a href="https://github.com/FuzzyKuji"><img src="https://avatars.githubusercontent.com/u/9404270?v=4&amp;s=48" width="24" height="24" alt="Maintainer" /></a>
<a href="https://github.com/Qi202"><img src="https://github.com/Qi202.png?size=48" width="24" height="24" alt="Qi202" /></a>
<a href="https://github.com/GithungDang"><img src="https://github.com/GithungDang.png?size=48" width="24" height="24" alt="GithungDang" /></a>
<a href="https://github.com/basil-k-aji-dev"><img src="https://github.com/basil-k-aji-dev.png?size=48" width="24" height="24" alt="basil-k-aji-dev" /></a>
<a href="https://github.com/binyangzhu000-sudo"><img src="https://github.com/binyangzhu000-sudo.png?size=48" width="24" height="24" alt="binyangzhu000-sudo" /></a>
</p>
<!-- /contributors-avatars -->

## ライセンス

[AGPL-3.0](../LICENSE) © 2026 FuzzyKuji。
