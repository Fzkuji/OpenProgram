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

<p align="center"><b>Все ваши агенты в одном окне.</b> Запускайте Claude Code, Codex, Gemini CLI и собственных агентов рядом и сразу видьте, какие работают, а какие ждут вас.<br>Бесплатно и с открытым кодом, для macOS, Windows и Linux.</p>

<p align="center">
  <a href="https://github.com/Fzkuji/OpenProgram/releases/latest"><img alt="Версия" src="https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2FFzkuji%2FOpenProgram%2Fmain%2Fpyproject.toml&query=%24.project.version&label=version&color=blue&style=flat-square"></a>
  <a href="https://github.com/Fzkuji/OpenProgram/stargazers"><img alt="Stars" src="https://img.shields.io/github/stars/Fzkuji/OpenProgram?style=flat-square"></a>
  <a href="https://github.com/Fzkuji/OpenProgram/blob/main/LICENSE"><img alt="License" src="https://img.shields.io/badge/license-AGPL--3.0-green?style=flat-square"></a>
  &nbsp;
  <a href="https://openprogram.io/"><b>Сайт</b></a> · <a href="https://openprogram.io/docs/"><b>Документация</b></a> · <a href="https://openprogram.io/docs/install/download.html"><b>Скачать приложение</b></a><br>
  <a href="../README.md">English</a> · <a href="README.zh.md">简体中文</a> · <a href="README.zh-Hant.md">繁體中文</a> · <a href="README.ja.md">日本語</a> · <a href="README.ko.md">한국어</a> · <a href="README.es.md">Español</a> · <a href="README.fr.md">Français</a> · <a href="README.de.md">Deutsch</a> · <a href="README.pt-BR.md">Português</a> · <a href="README.ru.md">Русский</a>
</p>

<p align="center">
  <a href="https://openprogram.io/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="../docs/images/openprogram-tour-dark.webp">
      <source media="(prefers-color-scheme: light)" srcset="../docs/images/openprogram-tour-light.webp">
      <img src="../docs/images/openprogram-tour-light.webp" alt="Обзор OpenProgram: задача от начала до конца, постоянно работающие агенты, любые устройства и агенты, которые программируют что угодно" width="100%">
    </picture>
  </a>
</p>

<a id="install"></a>

## Установка

Скачайте **Настольное приложение** (рекомендуется), чтобы получить полное рабочее пространство — чаты, файлы, терминалы, встроенный браузер и управление компьютером. Приложение обновляется само.

| Платформа | Скачать |
| --- | --- |
| **macOS** (13.5+) | [Apple Silicon (`.dmg`)](https://openprogram.io/latest.html?OpenProgram-mac-arm64.dmg) · [Intel (`.dmg`)](https://openprogram.io/latest.html?OpenProgram-mac-x64.dmg) |
| **Windows** (10/11, x64) | [Установщик (`.exe`)](https://openprogram.io/latest.html?OpenProgram-win-x64.exe) |
| **Linux** (glibc 2.35+) | [x86_64 `.deb`](https://openprogram.io/latest.html?OpenProgram-linux-amd64.deb) · [x86_64 `AppImage`](https://openprogram.io/latest.html?OpenProgram-linux-x86_64.AppImage) · [arm64 `.deb`](https://openprogram.io/latest.html?OpenProgram-linux-arm64.deb) · [arm64 `AppImage`](https://openprogram.io/latest.html?OpenProgram-linux-arm64.AppImage) |

Откройте приложение, подключите провайдера моделей и начинайте диалог. Все пакеты и контрольные суммы находятся в [GitHub Releases](https://github.com/Fzkuji/OpenProgram/releases/latest).

<details>
<summary><b>Командная строка (CLI)</b> — для терминалов, серверов и SSH</summary>

**macOS · Linux**

```bash
curl -fsSL https://openprogram.io/install | sh
```

**Windows (PowerShell)**

```powershell
irm https://openprogram.io/install.ps1 | iex
```

Затем запустите:

```bash
openprogram        # подключите модель, затем чат в терминале
openprogram web    # открыть рабочее пространство на http://localhost:18100
```

Если сайт не отвечает: `curl -fsSL https://raw.githubusercontent.com/Fzkuji/OpenProgram/main/docs/_static_root/install.sh | sh`.

</details>

Другие варианты: [все загрузки](https://openprogram.io/docs/install/download.html) · [руководство по установке](https://openprogram.io/docs/install/install.html) · [начало работы](https://openprogram.io/docs/start/GETTING_STARTED.html).

## Почему OpenProgram

<p align="center"><img src="../docs/images/agents-one-window.webp" alt="Все ваши агенты в одном окне." width="560"></p>

<table>
<tr><td><b>И другие ваши агенты</b></td><td>Claude Code, Codex, Gemini CLI, OpenCode, Goose и другие отвечают в тех же чатах: на этом компьютере, по SSH или в WSL. Импорт переносит их настройки и диалоги.</td></tr>
<tr><td><b>Одно рабочее пространство</b></td><td>Чаты, файлы, терминалы и встроенный браузер рядом — в настольном приложении, веб-интерфейсе, терминальном интерфейсе или CLI.</td></tr>
<tr><td><b>Агенты — это программы на Python</b></td><td>Ветвления, повторы и проверки — обычный код; <code>self(...)</code> — вызов модели. Решает модель, а Python гарантирует, что нужные шаги будут выполнены.</td></tr>
<tr><td><b>Они программируют себя сами</b></td><td>Агент дописывает новые методы в свой класс. Со следующего хода каждый из них — инструмент, который агент может вызвать.</td></tr>
<tr><td><b>Граф, а не переписка</b></td><td>Каждый ход, вызов модели и вызов функции — узел, который можно изучить, разветвить и воспроизвести. Субагенты работают в своей ветке и возвращают только результат.</td></tr>
<tr><td><b>Проверяемые решения</b></td><td>Модель выбирает из фиксированного меню, а код проверяет выбор до любого выполнения.</td></tr>
<tr><td><b>Работает с вашим компьютером</b></td><td>Управляет настольными приложениями, страницами браузера и удалёнными ВМ в фоне, не занимая ваш экран.</td></tr>
<tr><td><b>Всегда на связи</b></td><td>Задачи по расписанию, цели, которые переживают перезапуск, и чат через Telegram, Discord, Slack и WeChat.</td></tr>
<tr><td><b>Любая модель</b></td><td>Более 300 провайдеров и локальные модели; несколько ключей на провайдера с автоматическим переключением при достижении лимита.</td></tr>
</table>

Все возможности и их устройство: [указатель возможностей](https://openprogram.io/docs/reference/design/README.html).

## Коротко

```python
from openprogram import Agent, Context

support = Agent(instructions="Triage support tickets concisely.", tools=[])

def triage(ticket: str) -> str:
    """Classify the ticket, then draft a reply."""
    kind = support.choose(ticket, {"bug": "Software defect", "question": "Usage question"})
    if kind == "bug":
        logs = search_logs(ticket)  # ваша собственная вспомогательная функция
        return support("Reply using the ticket and logs.", context=Context({"ticket": ticket, "logs": logs}))
    return support("Draft a short reply.", context=Context({"ticket": ticket}))
```

См. [создание workflow](https://openprogram.io/docs/capabilities/workflows/authoring.html), [разработку программ с SDK](https://openprogram.io/docs/capabilities/agentic-programming/embedding-in-your-own-stack.html) и [программы как инструменты (`App` и `connect`)](https://openprogram.io/docs/capabilities/agentic-programming/software-as-tools.html).

## Новости

- **2026-12-15 · [v1.15.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.15.0)** — Верстаки, закреплённые ресурсы и общая панель предпросмотра, единый Python SDK с форматами Pydantic, ускорение интерфейса на композиторе и предкомпиляция байт-кода, надёжный перезапуск при полном обновлении Desktop и встроенный EN/ZH-перевод в iOS.
- **2026-12-11 · [v1.14.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.14.0)** — Бессерверная P2P-сеть QUIC/TURN/слепых почтовых ящиков, укрепление Windows для Desktop и CLI, корпоративные Postgres RLS и Redis HA, Gemini Live/Veo, а также GenAI OpenTelemetry + RunClient SDK.
- **2026-12-10 · [v1.12.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.12.0)** — Бессерверная P2P-сеть между компьютерами, потоковое спекулятивное выполнение инструментов, туннелирование dev-серверов и удалённый MCP-прокси без передачи секретов.

<details>
<summary>Ранее</summary>

- **2026-12-09 · [v1.11.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.11.0)** — Единый поиск CommandPalette, закрепление элементов боковой панели, мгновенный перезапуск обновлений внутри приложения, перестроенный на SDK Auto Research и обновлённые TUI/CLI.

- **2026-12-06 · [v1.10.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.10.0)** — Надёжное обновление оболочки приложения на месте, мост истории DMG, отображение фаз подготовки и единое определение системного прокси в macOS/Windows.
- **2026-12-06 · [v1.9.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.9.0)** — Нативное iOS-приложение на базе Telegram, поиск сессий SQLite FTS5, единый раздел «Разрешения» и более устойчивый встроенный Tailscale.
- **2026-12-03 · [v1.8.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.8.0)** — Облегчённый установщик с загрузкой компонентов по требованию, инкрементальные обновления приложения, единый просмотрщик Markdown/Mermaid/LaTeX/Diff и пресеты политик безопасности.
- **2026-11-30 · [v1.7.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.7.0)** — Настраиваемые горячие клавиши, живые чаты внешних агентов (Claude, Codex, Cursor, Hermes, Antigravity), интерактивные представления MCP и более быстрое и экономичное по памяти настольное приложение.
- **2026-11-27 · [v1.6.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.6.0)** — Инкрементальные обновления внутри приложения, шлюз моделей для внешних агентов, чаты Gemini CLI и обновлённое мобильное приложение.
- **2026-11-25 · [v1.5.1](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.5.1)** — Доступ к этому компьютеру с телефона или откуда угодно через встроенный Tailscale, чаты на Codex, приложения, которые экспортируются как отдельные программы, и инструмент снимков экрана.
- **2026-11-16 · [v1.4.0](https://github.com/Fzkuji/OpenProgram/releases/tag/v1.4.0)** — Несколько ключей и входов на одного провайдера с автоматическим переключением при достижении лимита, блоки задач в ответах и история запусков у задач по расписанию.
- **2026-11-15 · v1.3.0** — Страница провайдеров с состоянием, квотой и расходами; агенты, работающие в разговоре, перечислены в Activity.
- **2026-11-14 · v1.2.0** — Ветки одного разговора выполняются параллельно, «Стоп» срабатывает сразу, вышло приложение для Windows.
- **2026-11-10 · v1.1.0** — Откат от любого отправленного сообщения; приложение появилось для Linux.
- **2026-11-06 · v1.0.0** — Первый релиз линейки 1.x: настольное приложение с разделёнными окнами, работа с компьютером в фоне, встречи и постоянно работающий планировщик.
- **2026-08-17 · v0.7.0** — Встроенный браузер рядом с файлами, чатом и терминалом; агенты могут читать его и управлять им.
- **2026-03-31 · v0.1.0** — Первый публичный релиз: агентные функции — функции Python, шаги которых выполняет модель, с записью в дерево контекста.

</details>

## Цитирование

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

## Участие

Сообщения об ошибках, воспроизведения, тесты, документация и код — всё приветствуется: [issues](https://github.com/Fzkuji/OpenProgram/issues) · [pull requests](https://github.com/Fzkuji/OpenProgram/pulls) · [руководство для участников](../.github/CONTRIBUTING.md).

<!-- contributors-avatars -->
<p>
<a href="https://github.com/FuzzyKuji"><img src="https://avatars.githubusercontent.com/u/9404270?v=4&amp;s=48" width="24" height="24" alt="Maintainer" /></a>
<a href="https://github.com/Qi202"><img src="https://github.com/Qi202.png?size=48" width="24" height="24" alt="Qi202" /></a>
<a href="https://github.com/GithungDang"><img src="https://github.com/GithungDang.png?size=48" width="24" height="24" alt="GithungDang" /></a>
<a href="https://github.com/basil-k-aji-dev"><img src="https://github.com/basil-k-aji-dev.png?size=48" width="24" height="24" alt="basil-k-aji-dev" /></a>
<a href="https://github.com/binyangzhu000-sudo"><img src="https://github.com/binyangzhu000-sudo.png?size=48" width="24" height="24" alt="binyangzhu000-sudo" /></a>
</p>
<!-- /contributors-avatars -->

## Лицензия

[AGPL-3.0](../LICENSE) © 2026 FuzzyKuji.
