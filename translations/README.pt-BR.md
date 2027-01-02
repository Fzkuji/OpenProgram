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

<p align="center"><b>Todos os seus agentes em uma só janela.</b> Execute Claude Code, Codex, Gemini CLI e seus próprios agentes lado a lado e veja de relance quais estão trabalhando e quais esperam por você.<br>Gratuito e de código aberto, para macOS, Windows e Linux.</p>

<p align="center">
  <a href="https://github.com/Fzkuji/OpenProgram/releases/latest"><img alt="Versão" src="https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2FFzkuji%2FOpenProgram%2Fmain%2Fpyproject.toml&query=%24.project.version&label=version&color=blue&style=flat-square"></a>
  <a href="https://github.com/Fzkuji/OpenProgram/stargazers"><img alt="Stars" src="https://img.shields.io/github/stars/Fzkuji/OpenProgram?style=flat-square"></a>
  <a href="https://github.com/Fzkuji/OpenProgram/blob/main/LICENSE"><img alt="License" src="https://img.shields.io/badge/license-AGPL--3.0-green?style=flat-square"></a>
  &nbsp;
  <a href="https://openprogram.io/"><b>Site</b></a> · <a href="https://openprogram.io/docs/"><b>Documentação</b></a> · <a href="https://openprogram.io/docs/install/download.html"><b>Baixar o App</b></a><br>
  <a href="../README.md">English</a> · <a href="README.zh.md">简体中文</a> · <a href="README.zh-Hant.md">繁體中文</a> · <a href="README.ja.md">日本語</a> · <a href="README.ko.md">한국어</a> · <a href="README.es.md">Español</a> · <a href="README.fr.md">Français</a> · <a href="README.de.md">Deutsch</a> · <a href="README.pt-BR.md">Português</a> · <a href="README.ru.md">Русский</a>
</p>

<p align="center">
  <a href="https://openprogram.io/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="../docs/images/openprogram-tour-dark.webp">
      <source media="(prefers-color-scheme: light)" srcset="../docs/images/openprogram-tour-light.webp">
      <img src="../docs/images/openprogram-tour-light.webp" alt="Tour pelo OpenProgram: uma tarefa do início ao fim, agentes sempre ativos, todos os dispositivos e agentes que programam qualquer coisa" width="100%">
    </picture>
  </a>
</p>

<a id="install"></a>

## Instalação

Baixe o **App de desktop** (recomendado) para ter o espaço de trabalho completo — chats, arquivos, terminais, navegador integrado e controle do computador. O App se atualiza sozinho.

| Plataforma | Download |
| --- | --- |
| **macOS** (13.5+) | [Apple Silicon (`.dmg`)](https://openprogram.io/latest.html?OpenProgram-mac-arm64.dmg) · [Intel (`.dmg`)](https://openprogram.io/latest.html?OpenProgram-mac-x64.dmg) |
| **Windows** (10/11, x64) | [Instalador (`.exe`)](https://openprogram.io/latest.html?OpenProgram-win-x64.exe) |
| **Linux** (glibc 2.35+) | [x86_64 `.deb`](https://openprogram.io/latest.html?OpenProgram-linux-amd64.deb) · [x86_64 `AppImage`](https://openprogram.io/latest.html?OpenProgram-linux-x86_64.AppImage) · [arm64 `.deb`](https://openprogram.io/latest.html?OpenProgram-linux-arm64.deb) · [arm64 `AppImage`](https://openprogram.io/latest.html?OpenProgram-linux-arm64.AppImage) |

Abra o App, conecte um provedor de modelos e comece a conversar. Todos os pacotes e somas de verificação estão em [GitHub Releases](https://github.com/Fzkuji/OpenProgram/releases/latest).

<details>
<summary><b>Linha de comando (CLI)</b> — para terminais, servidores e SSH</summary>

**macOS · Linux**

```bash
curl -fsSL https://openprogram.io/install | sh
```

**Windows (PowerShell)**

```powershell
irm https://openprogram.io/install.ps1 | iex
```

Depois rode:

```bash
openprogram        # conecte um modelo e depois converse no terminal
openprogram web    # abre o espaço de trabalho em http://localhost:18100
```

Se o site não responder: `curl -fsSL https://raw.githubusercontent.com/Fzkuji/OpenProgram/main/docs/_static_root/install.sh | sh`.

</details>

Mais opções: [todos os downloads](https://openprogram.io/docs/install/download.html) · [guia de instalação](https://openprogram.io/docs/install/install.html) · [primeiros passos](https://openprogram.io/docs/start/GETTING_STARTED.html).

## Por que OpenProgram

<p align="center"><img src="../docs/images/agents-one-window.webp" alt="Todos os seus agentes em uma só janela." width="560"></p>

<table>
<tr><td><b>Seus outros agentes também</b></td><td>Claude Code, Codex, Gemini CLI, OpenCode, Goose e outros respondem nos mesmos chats, neste computador, por SSH ou no WSL. A importação traz a configuração e as conversas deles.</td></tr>
<tr><td><b>Um só espaço de trabalho</b></td><td>Chats, arquivos, terminais e um navegador embutido lado a lado, no App de desktop, na interface web, numa interface de terminal ou na CLI.</td></tr>
<tr><td><b>Agentes são programas Python</b></td><td>Ramificações, novas tentativas e verificações são código comum; <code>self(...)</code> é uma chamada ao modelo. O modelo decide, e o Python garante que as etapas necessárias rodem.</td></tr>
<tr><td><b>Eles escrevem as próprias ferramentas</b></td><td>Um agente escreve um pequeno programa em Python com testes. Quando a verificação passa, qualquer chat pode chamá-lo.</td></tr>
<tr><td><b>Um grafo, não uma transcrição</b></td><td>Cada turno, chamada ao modelo e chamada de função é um nó que você pode inspecionar, ramificar e reproduzir. Subagentes trabalham no próprio ramo e devolvem só o resultado.</td></tr>
<tr><td><b>Decisões verificadas</b></td><td>O modelo escolhe em um menu fixo e o código valida a escolha antes de qualquer execução.</td></tr>
<tr><td><b>Opera o seu computador</b></td><td>Controla apps de desktop, páginas do navegador e VMs remotas em segundo plano, sem tomar a sua tela.</td></tr>
<tr><td><b>Sempre ativo</b></td><td>Tarefas agendadas, objetivos que sobrevivem a reinícios e chat pelo Telegram, Discord, Slack e WeChat.</td></tr>
<tr><td><b>Qualquer modelo</b></td><td>Mais de 300 provedores e modelos locais; várias chaves por provedor, com troca automática ao atingir um limite.</td></tr>
</table>

Todos os recursos, com o seu design: [índice de recursos](https://openprogram.io/docs/reference/design/README.html).

## Uma olhada rápida

```python
from openprogram import Agent, Context

support = Agent(instructions="Triage support tickets concisely.", tools=[])

def triage(ticket: str) -> str:
    """Classify the ticket, then draft a reply."""
    kind = support.choose(ticket, {"bug": "Software defect", "question": "Usage question"})
    if kind == "bug":
        logs = search_logs(ticket)  # sua própria função auxiliar
        return support("Reply using the ticket and logs.", context=Context({"ticket": ticket, "logs": logs}))
    return support("Draft a short reply.", context=Context({"ticket": ticket}))
```

Veja [como escrever workflows](https://openprogram.io/docs/capabilities/workflows/authoring.html), [desenvolver software com o SDK](https://openprogram.io/docs/capabilities/agentic-programming/embedding-in-your-own-stack.html) e [software como ferramentas (`App` e `connect`)](https://openprogram.io/docs/capabilities/agentic-programming/software-as-tools.html).

## Novidades

- **2026-12-15 · [v1.15.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.15.0)** — Bancadas, recursos fixados e barra de visualização compartilhada, Python SDK unificado com formatos Pydantic, UI mais rápida no compositor e pré-compilação de bytecode, reinícios mais seguros em atualizações completas no Desktop e tradução inline EN/ZH no iOS.
- **2026-12-11 · [v1.14.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.14.0)** — Malha P2P sem servidor QUIC/TURN/caixa postal cega, endurecimento no Windows para Desktop e CLI, Postgres RLS e Redis HA corporativos, Gemini Live/Veo e OpenTelemetry GenAI + RunClient SDK.
- **2026-12-10 · [v1.12.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.12.0)** — Malha P2P multicomputador sem servidor, execução especulativa em streaming de ferramentas, tunelamento de servidor dev e proxy remoto de capacidades MCP sem segredos.

<details>
<summary>Anteriores</summary>

- **2026-12-09 · [v1.11.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.11.0)** — Busca unificada no CommandPalette, itens fixados na barra lateral, reinício imediato em atualizações no App, Auto Research reconstruído no SDK e TUI/CLI renovados.

- **2026-12-06 · [v1.10.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.10.0)** — Atualizações confiáveis no local para o shell do App, ponte de histórico DMG, fases visíveis de preparação e resolução unificada de proxy do sistema no macOS/Windows.
- **2026-12-06 · [v1.9.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.9.0)** — App iOS nativo baseado no Telegram, busca de sessões com SQLite FTS5, página unificada de Permissões e Tailscale integrado mais resiliente.
- **2026-12-03 · [v1.8.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.8.0)** — Instalador menor com recursos sob demanda, atualizações incrementais do App, visualizador unificado Markdown/Mermaid/LaTeX/Diff e predefinições de segurança.
- **2026-11-30 · [v1.7.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.7.0)** — Atalhos de teclado personalizados, chats ao vivo de agentes externos (Claude, Codex, Cursor, Hermes, Antigravity), visualizações MCP interativas e App de desktop mais rápido e leve em memória.
- **2026-11-27 · [v1.6.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.6.0)** — Atualizações incrementais no App, gateway de modelos para agentes externos, chats no Gemini CLI e aplicativo móvel redesenhado.
- **2026-11-25 · [v1.5.1](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.5.1)** — Acesse este computador pelo celular ou de qualquer lugar com o Tailscale integrado, conversas no Codex, aplicativos exportáveis como software próprio e uma ferramenta de captura de tela.
- **2026-11-16 · [v1.4.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.4.0)** — Várias chaves e logins por provedor, com troca automática ao atingir um limite; blocos de tarefas nas respostas e histórico de execuções para tarefas agendadas.
- **2026-11-15 · v1.3.0** — Página de provedores com estado, cota e gasto; os agentes que trabalham em uma conversa listados em Activity.
- **2026-11-14 · v1.2.0** — Ramos de uma conversa rodam lado a lado, Parar age na hora e chega o App para Windows.
- **2026-11-10 · v1.1.0** — Voltar a partir de qualquer mensagem enviada; o App chega ao Linux.
- **2026-11-06 · v1.0.0** — Primeira versão da linha 1.x: App de desktop com visões divididas, uso do computador em segundo plano, reuniões e um agendador sempre ativo.
- **2026-08-17 · v0.7.0** — Um navegador integrado ao lado dos arquivos, do chat e do terminal, que os agentes podem ler e operar.
- **2026-03-31 · v0.1.0** — Primeira versão pública: funções agênticas, funções Python cujos passos um modelo executa, registradas em uma árvore de contexto.

</details>

## Citação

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

## Como contribuir

Relatos, reproduções, testes, documentação e código são bem-vindos: [issues](https://github.com/Fzkuji/OpenProgram/issues) · [pull requests](https://github.com/Fzkuji/OpenProgram/pulls) · [guia de contribuição](../.github/CONTRIBUTING.md).

<!-- contributors-avatars -->
<p>
<a href="https://github.com/FuzzyKuji"><img src="https://avatars.githubusercontent.com/u/9404270?v=4&amp;s=48" width="24" height="24" alt="Maintainer" /></a>
<a href="https://github.com/Qi202"><img src="https://github.com/Qi202.png?size=48" width="24" height="24" alt="Qi202" /></a>
<a href="https://github.com/GithungDang"><img src="https://github.com/GithungDang.png?size=48" width="24" height="24" alt="GithungDang" /></a>
<a href="https://github.com/basil-k-aji-dev"><img src="https://github.com/basil-k-aji-dev.png?size=48" width="24" height="24" alt="basil-k-aji-dev" /></a>
<a href="https://github.com/binyangzhu000-sudo"><img src="https://github.com/binyangzhu000-sudo.png?size=48" width="24" height="24" alt="binyangzhu000-sudo" /></a>
</p>
<!-- /contributors-avatars -->

## Licença

[AGPL-3.0](../LICENSE) © 2026 FuzzyKuji.
