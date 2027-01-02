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

<p align="center"><b>Alle deine Agenten in einem Fenster.</b> Claude Code, Codex, Gemini CLI und deine eigenen Agenten laufen nebeneinander, und du siehst auf einen Blick, welche arbeiten und welche auf dich warten.<br>Kostenlos und Open Source, für macOS, Windows und Linux.</p>

<p align="center">
  <a href="https://github.com/Fzkuji/OpenProgram/releases/latest"><img alt="Version" src="https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2FFzkuji%2FOpenProgram%2Fmain%2Fpyproject.toml&query=%24.project.version&label=version&color=blue&style=flat-square"></a>
  <a href="https://github.com/Fzkuji/OpenProgram/stargazers"><img alt="Stars" src="https://img.shields.io/github/stars/Fzkuji/OpenProgram?style=flat-square"></a>
  <a href="https://github.com/Fzkuji/OpenProgram/blob/main/LICENSE"><img alt="License" src="https://img.shields.io/badge/license-AGPL--3.0-green?style=flat-square"></a>
  &nbsp;
  <a href="https://openprogram.io/"><b>Website</b></a> · <a href="https://openprogram.io/docs/"><b>Dokumentation</b></a> · <a href="https://openprogram.io/docs/install/download.html"><b>App herunterladen</b></a><br>
  <a href="../README.md">English</a> · <a href="README.zh.md">简体中文</a> · <a href="README.zh-Hant.md">繁體中文</a> · <a href="README.ja.md">日本語</a> · <a href="README.ko.md">한국어</a> · <a href="README.es.md">Español</a> · <a href="README.fr.md">Français</a> · <a href="README.de.md">Deutsch</a> · <a href="README.pt-BR.md">Português</a> · <a href="README.ru.md">Русский</a>
</p>

<p align="center">
  <a href="https://openprogram.io/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="../docs/images/openprogram-tour-dark.webp">
      <source media="(prefers-color-scheme: light)" srcset="../docs/images/openprogram-tour-light.webp">
      <img src="../docs/images/openprogram-tour-light.webp" alt="OpenProgram-Rundgang: eine Aufgabe von Anfang bis Ende, dauerhaft aktive Agenten, jedes Gerät und Agenten, die alles programmieren" width="100%">
    </picture>
  </a>
</p>

<a id="install"></a>

## Installation

Lade die **Desktop-App** (empfohlen) für den vollständigen Arbeitsbereich herunter — Chats, Dateien, Terminals, integrierter Browser und Computersteuerung. Die App aktualisiert sich selbst.

| Plattform | Download |
| --- | --- |
| **macOS** (13.5+) | [Apple Silicon (`.dmg`)](https://openprogram.io/latest.html?OpenProgram-mac-arm64.dmg) · [Intel (`.dmg`)](https://openprogram.io/latest.html?OpenProgram-mac-x64.dmg) |
| **Windows** (10/11, x64) | [Installer (`.exe`)](https://openprogram.io/latest.html?OpenProgram-win-x64.exe) |
| **Linux** (glibc 2.35+) | [x86_64 `.deb`](https://openprogram.io/latest.html?OpenProgram-linux-amd64.deb) · [x86_64 `AppImage`](https://openprogram.io/latest.html?OpenProgram-linux-x86_64.AppImage) · [arm64 `.deb`](https://openprogram.io/latest.html?OpenProgram-linux-arm64.deb) · [arm64 `AppImage`](https://openprogram.io/latest.html?OpenProgram-linux-arm64.AppImage) |

Öffne die App, verbinde einen Modellanbieter und starte den Chat. Alle Pakete und Prüfsummen findest du auf [GitHub Releases](https://github.com/Fzkuji/OpenProgram/releases/latest).

<details>
<summary><b>Kommandozeile (CLI)</b> — für Terminals, Server und SSH</summary>

**macOS · Linux**

```bash
curl -fsSL https://openprogram.io/install | sh
```

**Windows (PowerShell)**

```powershell
irm https://openprogram.io/install.ps1 | iex
```

Danach:

```bash
openprogram        # Modell verbinden, danach Chat im Terminal
openprogram web    # Arbeitsbereich unter http://localhost:18100 öffnen
```

Falls die Website nicht antwortet: `curl -fsSL https://raw.githubusercontent.com/Fzkuji/OpenProgram/main/docs/_static_root/install.sh | sh`.

</details>

Weitere Optionen: [alle Downloads](https://openprogram.io/docs/install/download.html) · [Installationsanleitung](https://openprogram.io/docs/install/install.html) · [Erste Schritte](https://openprogram.io/docs/start/GETTING_STARTED.html).

## Warum OpenProgram

<p align="center"><img src="../docs/images/agents-one-window.webp" alt="Alle deine Agenten in einem Fenster." width="560"></p>

<table>
<tr><td><b>Auch deine anderen Agenten</b></td><td>Claude Code, Codex, Gemini CLI, OpenCode, Goose und weitere antworten in denselben Chats, auf diesem Computer, über SSH oder in WSL. Der Import übernimmt ihre Einrichtung und Unterhaltungen.</td></tr>
<tr><td><b>Ein Arbeitsbereich</b></td><td>Chats, Dateien, Terminals und ein integrierter Browser nebeneinander, in der Desktop-App, der Weboberfläche, einer Terminal-Oberfläche oder der CLI.</td></tr>
<tr><td><b>Agenten sind Python-Programme</b></td><td>Verzweigungen, Wiederholungen und Prüfungen sind gewöhnlicher Code; <code>self(...)</code> ist ein Modellaufruf. Das Modell entscheidet, und Python sorgt dafür, dass die nötigen Schritte ausgeführt werden.</td></tr>
<tr><td><b>Sie programmieren sich selbst</b></td><td>Ein Agent schreibt neue Methoden in seine eigene Klasse. Ab dem nächsten Zug ist jede davon ein Werkzeug, das er aufrufen kann.</td></tr>
<tr><td><b>Ein Graph statt eines Verlaufs</b></td><td>Jeder Zug, Modellaufruf und Funktionsaufruf ist ein Knoten, den du ansehen, verzweigen und erneut abspielen kannst. Sub-Agenten arbeiten auf einem eigenen Zweig und liefern nur ihr Ergebnis.</td></tr>
<tr><td><b>Geprüfte Entscheidungen</b></td><td>Das Modell wählt aus einem festen Menü, und Code prüft die Wahl, bevor etwas ausgeführt wird.</td></tr>
<tr><td><b>Bedient deinen Computer</b></td><td>Steuert Desktop-Apps, Browserseiten und entfernte VMs im Hintergrund, ohne deinen Bildschirm zu übernehmen.</td></tr>
<tr><td><b>Dauerhaft aktiv</b></td><td>Geplante Aufgaben, Ziele, die Neustarts überstehen, und Chat über Telegram, Discord, Slack und WeChat.</td></tr>
<tr><td><b>Jedes Modell</b></td><td>Über 300 Anbieter und lokale Modelle; mehrere Schlüssel je Anbieter, automatisch gewechselt bei einem Limit.</td></tr>
</table>

Alle Funktionen mit ihrem Design: [Funktionsübersicht](https://openprogram.io/docs/reference/design/README.html).

## Auf einen Blick

```python
from openprogram import Agent, Context

support = Agent(instructions="Triage support tickets concisely.", tools=[])

def triage(ticket: str) -> str:
    """Classify the ticket, then draft a reply."""
    kind = support.choose(ticket, {"bug": "Software defect", "question": "Usage question"})
    if kind == "bug":
        logs = search_logs(ticket)  # deine eigene Hilfsfunktion
        return support("Reply using the ticket and logs.", context=Context({"ticket": ticket, "logs": logs}))
    return support("Draft a short reply.", context=Context({"ticket": ticket}))
```

Siehe [Workflows schreiben](https://openprogram.io/docs/capabilities/workflows/authoring.html), [Software mit dem SDK entwickeln](https://openprogram.io/docs/capabilities/agentic-programming/embedding-in-your-own-stack.html) und [Software als Tools (`App` & `connect`)](https://openprogram.io/docs/capabilities/agentic-programming/software-as-tools.html).

## Neuigkeiten

- **2026-12-15 · [v1.15.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.15.0)** — Werkbänke, angeheftete Ressourcen und gemeinsame Vorschau-Symbolleiste, vereinheitlichtes Python-SDK mit Pydantic-Formaten, schnellere Compositor-UI und Bytecode-Vorkompilierung, sicherere Desktop-Vollupdates beim Neustart sowie iOS-Inline-Übersetzung.
- **2026-12-11 · [v1.14.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.14.0)** — Serverloses P2P-QUIC/TURN/Mailbox-Mesh, Windows-Härtung für Desktop & CLI, Enterprise Postgres RLS & Redis HA, Gemini Live/Veo sowie GenAI OpenTelemetry + RunClient SDK.
- **2026-12-10 · [v1.12.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.12.0)** — Serverloses P2P-Mesh über mehrere Rechner, spekulative Tool-Ausführung im Stream, Dev-Server-Tunneling und Remote-MCP-Proxy ohne Geheimnisse.

<details>
<summary>Früher</summary>

- **2026-12-09 · [v1.11.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.11.0)** — Einheitliche CommandPalette-Suche, angeheftete Seitenleisteneinträge, sofortiger Neustart bei App-Updates, auf dem SDK neu aufgebautes Auto Research und überarbeitete TUI/CLI.

- **2026-12-06 · [v1.10.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.10.0)** — Zuverlässige In-Place-Updates der App-Shell, DMG-Verlaufsbrücke, sichtbare Vorbereitungsphasen und einheitliche macOS/Windows-Systemproxy-Erkennung.
- **2026-12-06 · [v1.9.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.9.0)** — Native Telegram-basierte iOS-App, SQLite-FTS5-Sitzungssuche, einheitliche Berechtigungsseite und robusteres integriertes Tailscale.
- **2026-12-03 · [v1.8.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.8.0)** — Kleinerer Installer mit On-Demand-Funktionen, inkrementelle App-Updates, einheitlicher Markdown/Mermaid/LaTeX/Diff-Viewer und Sicherheitsrichtlinien-Presets.
- **2026-11-30 · [v1.7.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.7.0)** — Eigene Tastenkürzel, Live-Chats externer Agenten (Claude, Codex, Cursor, Hermes, Antigravity), interaktive MCP-Ansichten und schnellere, speicherarme Desktop-App.
- **2026-11-27 · [v1.6.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.6.0)** — Inkrementelle In-App-Updates, Modell-Gateway für externe Coding-Agenten, Gemini-CLI-Chats und neu gestaltete Mobile-App.
- **2026-11-25 · [v1.5.1](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.5.1)** — Diesen Computer vom Telefon oder per eingebautem Tailscale von überall erreichen, Chats auf Codex, Anwendungen, die sich als eigene Software exportieren lassen, und ein Screenshot-Werkzeug.
- **2026-11-16 · [v1.4.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.4.0)** — Mehrere Schlüssel und Anmeldungen je Anbieter mit automatischem Wechsel bei einem Limit, Aufgabenblöcke in Antworten und ein Ausführungsverlauf für geplante Aufgaben.
- **2026-11-15 · v1.3.0** — Anbieterseite mit Zustand, Kontingent und Kosten; die Agenten einer Unterhaltung in Activity aufgelistet.
- **2026-11-14 · v1.2.0** — Zweige einer Unterhaltung laufen nebeneinander, Stopp wirkt sofort, und die Windows-App ist da.
- **2026-11-10 · v1.1.0** — Zurückspulen von jeder gesendeten Nachricht aus; die App kommt auf Linux.
- **2026-11-06 · v1.0.0** — Erste Version der 1.x-Reihe: Desktop-App mit geteilten Ansichten, Computernutzung im Hintergrund, Meetings und ein dauerhaft laufender Planer.
- **2026-08-17 · v0.7.0** — Ein eingebauter Browser neben Dateien, Chat und Terminal, den Agenten lesen und bedienen können.
- **2026-03-31 · v0.1.0** — Erste öffentliche Version: agentische Funktionen, Python-Funktionen, deren Schritte ein Modell ausführt, aufgezeichnet in einem Kontextbaum.

</details>

## Zitieren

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

## Mitwirken

Meldungen, Reproduktionen, Tests, Dokumentation und Code sind willkommen: [Issues](https://github.com/Fzkuji/OpenProgram/issues) · [Pull Requests](https://github.com/Fzkuji/OpenProgram/pulls) · [Leitfaden für Beiträge](../.github/CONTRIBUTING.md).

<!-- contributors-avatars -->
<p>
<a href="https://github.com/FuzzyKuji"><img src="https://avatars.githubusercontent.com/u/9404270?v=4&amp;s=48" width="24" height="24" alt="Maintainer" /></a>
<a href="https://github.com/Qi202"><img src="https://github.com/Qi202.png?size=48" width="24" height="24" alt="Qi202" /></a>
<a href="https://github.com/GithungDang"><img src="https://github.com/GithungDang.png?size=48" width="24" height="24" alt="GithungDang" /></a>
<a href="https://github.com/basil-k-aji-dev"><img src="https://github.com/basil-k-aji-dev.png?size=48" width="24" height="24" alt="basil-k-aji-dev" /></a>
<a href="https://github.com/binyangzhu000-sudo"><img src="https://github.com/binyangzhu000-sudo.png?size=48" width="24" height="24" alt="binyangzhu000-sudo" /></a>
</p>
<!-- /contributors-avatars -->

## Lizenz

[AGPL-3.0](../LICENSE) © 2026 FuzzyKuji.
