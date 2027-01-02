"""Web-search provider metadata catalog.

Single source of truth for human-facing info about each backend:
description, pricing tier, where to sign up, link to OpenClaw setup
docs, and a 2-5 step "how to get this working" recipe. Consumed by:

  * ``openprogram/interfaces/server/routes/providers.py`` — surfaces the metadata
    over ``/api/search-providers/list`` so the React settings page can
    render a rich detail panel.
  * ``openprogram/interfaces/cli/setup_sections/sections.py``
    (TUI picker) — prints
    ``setup_steps`` and ``signup_url`` after the user picks an
    unconfigured backend, so the CLI flow tells you where to go next
    without trying to handle key entry itself.

Why a separate module:

  * The provider classes themselves only care about runtime config
    (env vars, endpoint URLs, HTTP transport). Stuffing freeform setup
    prose into each provider's docstring made it hard to surface
    consistently across UI surfaces; centralising here means the
    UIs can iterate independently from the search runtime.
  * Entries can exist for providers that aren't registered yet
    (moonshot / kimi / ollama-search). UI shows them as "not
    configured" with a setup hint; flipping a switch later just means
    importing the corresponding module.

URLs are sourced verbatim from the OpenClaw docs at
``references/openclaw/docs/tools/{name}-search.md`` — do **not**
fabricate signup URLs; if the upstream doc didn't include one, leave
the field as ``None`` and the UI hides the row gracefully.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field


@dataclass(frozen=True)
class ProviderInfo:
    """Display-only metadata for a search backend.

    Runtime behaviour (env vars, transport, fallback order) stays on
    the provider class. This record is pure documentation; the API
    layer flattens it with ``asdict()`` for JSON-serialisation.
    """

    name: str
    description: str
    # Short pricing/availability tier blurb. Shown as a chip in the UI
    # ("Free 1000 q/mo", "Pay-as-you-go", "Self-hosted", etc.).
    tier: str = ""
    # Where the user goes to get an API key / set up the backend. Set
    # to None when the backend doesn't need credentials (DDG, SearXNG).
    signup_url: str | None = None
    # Link to the canonical setup documentation. Right now this points
    # at openclaw's docs since they cover every backend; once we have
    # our own docs site we'd swap individual entries here.
    docs_url: str | None = None
    # 2-5 short imperative-form steps for the "how do I enable this?"
    # block. UI renders as an <ol>; TUI prints as numbered lines.
    setup_steps: list[str] = field(default_factory=list)
    # The same three in Chinese, shown when the page is in Chinese.
    description_zh: str = ""
    tier_zh: str = ""
    setup_steps_zh: list[str] = field(default_factory=list)


# Provider id -> ProviderInfo. Ids match registry names (lowercased).
# Entries for not-yet-registered providers (kimi/moonshot, ollama) are
# included so the catalog stays the single source of truth — the
# settings UI just won't render rows for ids that aren't in
# /api/search-providers/list. The TUI picker is similar.
_CATALOG: dict[str, ProviderInfo] = {
    "keenable": ProviderInfo(
        name="Keenable",
        description=(
            "Semantic web search API returning ranked pages with markdown "
            "snippets, supporting pro and realtime modes plus site and date "
            "filters."
        ),
        tier="Pay-as-you-go",
        signup_url="https://docs.keenable.ai",
        docs_url="https://docs.keenable.ai/api-reference/search",
        setup_steps=[
            "Create a Keenable API key following docs.keenable.ai",
            "Paste it into the API key field below (or set KEENABLE_API_KEY)",
        ],
        description_zh="语义网页搜索 API，返回按相关性排序的页面与 Markdown 摘要，支持 pro 与 realtime 模式及站点和日期过滤。",
        tier_zh="按量付费",
        setup_steps_zh=[
            "参考 docs.keenable.ai 创建 Keenable API key",
            "粘贴到下方的 API key 输入框（或设置 KEENABLE_API_KEY）",
        ],
    ),
    "tavily": ProviderInfo(
        name="Tavily",
        description=(
            "LLM-tuned search API. Snippets are pre-summarised for "
            "agent consumption, so follow-up web_fetch calls are usually "
            "unnecessary for short Q&A."
        ),
        tier="Free 1000 q/mo",
        signup_url="https://tavily.com/",
        docs_url=None,
        setup_steps=[
            "Sign up at tavily.com",
            "Generate an API key from the dashboard",
            "Paste it into the API key field below",
        ],
        description_zh="为 LLM 调过的搜索 API。摘要已为 Agent 整理好，简短问答通常不必再调用 web_fetch。",
        tier_zh="每月免费 1000 次",
        setup_steps_zh=[
            "在 tavily.com 注册",
            "在控制台生成 API key",
            "粘贴到下方的 API key 输入框",
        ],
    ),
    "exa": ProviderInfo(
        name="Exa",
        description=(
            "Neural search engine — finds semantically related pages "
            "that keyword engines miss. Supports content extraction "
            "(highlights, full text, AI summary) in a single call."
        ),
        tier="Pay-as-you-go",
        signup_url="https://exa.ai/",
        docs_url=None,
        setup_steps=[
            "Sign up at exa.ai",
            "Generate an API key from the dashboard",
            "Paste it into the API key field below",
        ],
        description_zh="神经网络搜索引擎，能找到关键词引擎漏掉的语义相关页面。一次调用即可提取内容（要点、全文、AI 摘要）。",
        tier_zh="按量付费",
        setup_steps_zh=[
            "在 exa.ai 注册",
            "在控制台生成 API key",
            "粘贴到下方的 API key 输入框",
        ],
    ),
    "perplexity": ProviderInfo(
        name="Perplexity",
        description=(
            "Sonar API — returns an LLM-written answer with citations "
            "instead of a raw hit list. Good for one-shot Q&A; not the "
            "right choice when you want browse-style result rows."
        ),
        tier="Pay-as-you-go",
        signup_url="https://www.perplexity.ai/settings/api",
        docs_url=None,
        setup_steps=[
            "Create a Perplexity account",
            "Generate an API key at perplexity.ai/settings/api",
            "Paste it into the API key field below",
        ],
        description_zh="Sonar API，返回带引用的 LLM 回答，而不是原始结果列表。适合一问一答；想要逐条浏览结果时不合适。",
        tier_zh="按量付费",
        setup_steps_zh=[
            "注册 Perplexity 账号",
            "在 perplexity.ai/settings/api 生成 API key",
            "粘贴到下方的 API key 输入框",
        ],
    ),
    "brave": ProviderInfo(
        name="Brave",
        description=(
            "Independent index (not bing/google rerank), privacy-first. "
            "Includes $5/mo free credit covering ~1000 queries on the "
            "Search plan."
        ),
        tier="$5/mo free credit",
        signup_url="https://brave.com/search/api/",
        docs_url=None,
        setup_steps=[
            "Sign up at brave.com/search/api",
            "Pick the Search plan and generate an API key",
            "Set a monthly usage cap in the dashboard to avoid surprise charges",
            "Paste the key into the API key field below",
        ],
        description_zh="独立索引（不是对 Bing/Google 结果重排），注重隐私。每月含 5 美元免费额度，Search 套餐约可查 1000 次。",
        tier_zh="每月 5 美元免费额度",
        setup_steps_zh=[
            "在 brave.com/search/api 注册",
            "选择 Search 套餐并生成 API key",
            "在控制台设置每月用量上限，避免意外扣费",
            "把 key 粘贴到下方的 API key 输入框",
        ],
    ),
    "google": ProviderInfo(
        name="Google PSE",
        description=(
            "Real Google index via Programmable Search Engine. Needs "
            "both an API key AND a custom search engine id (CX). Free "
            "tier: 100 queries/day."
        ),
        tier="Free 100 q/day",
        signup_url="https://programmablesearchengine.google.com/",
        docs_url="https://developers.google.com/custom-search/v1/overview",
        setup_steps=[
            "Create a Programmable Search Engine at programmablesearchengine.google.com",
            "Copy the search engine id (CX) and save it as GOOGLE_PSE_CX",
            "Enable Custom Search API in Google Cloud Console",
            "Create an API key and add it in Settings > Search",
            "Set GOOGLE_PSE_CX for the engine id; the key is managed in Settings > Search",
        ],
        description_zh="通过 Programmable Search Engine 使用真正的 Google 索引。需要 API key 和自定义搜索引擎 id（CX）两样。免费额度：每天 100 次。",
        tier_zh="每天免费 100 次",
        setup_steps_zh=[
            "在 programmablesearchengine.google.com 创建 Programmable Search Engine",
            "复制搜索引擎 id（CX），保存为 GOOGLE_PSE_CX",
            "在 Google Cloud Console 启用 Custom Search API",
            "创建 API key，并在设置 > 搜索中添加",
            "用 GOOGLE_PSE_CX 设置搜索引擎 id；密钥在设置 > 搜索中管理",
        ],
    ),
    "firecrawl": ProviderInfo(
        name="Firecrawl",
        description=(
            "Search + full-page content in one call. Handles JS-rendered "
            "and bot-protected pages, so an agent rarely needs a "
            "follow-up web_fetch."
        ),
        tier="Free 500 credits/mo",
        signup_url="https://www.firecrawl.dev/",
        docs_url=None,
        setup_steps=[
            "Sign up at firecrawl.dev",
            "Generate an API key from the dashboard",
            "Paste it into the API key field below",
        ],
        description_zh="一次调用同时返回搜索结果和整页内容。能处理 JS 渲染和有反爬保护的页面，Agent 很少需要再调用 web_fetch。",
        tier_zh="每月免费 500 积分",
        setup_steps_zh=[
            "在 firecrawl.dev 注册",
            "在控制台生成 API key",
            "粘贴到下方的 API key 输入框",
        ],
    ),
    "searxng": ProviderInfo(
        name="SearXNG",
        description=(
            "Self-hosted meta search — aggregates Google/Bing/DDG without "
            "sending your queries to them directly. Free and unlimited "
            "once you run an instance."
        ),
        tier="Self-hosted",
        # No central signup — it's open source you host yourself.
        signup_url=None,
        docs_url=None,
        setup_steps=[
            "Run a SearXNG instance: docker run -d -p 8888:8080 searxng/searxng",
            "Enable the JSON format in the instance's settings.yml",
            "Set SEARXNG_URL to the instance URL (e.g. http://localhost:8888)",
        ],
        description_zh="自托管的元搜索，汇总 Google/Bing/DDG 的结果，但不把你的查询直接发给它们。自己运行实例后免费、不限次数。",
        tier_zh="自托管",
        setup_steps_zh=[
            "运行一个 SearXNG 实例：docker run -d -p 8888:8080 searxng/searxng",
            "在实例的 settings.yml 里启用 JSON 格式",
            "把 SEARXNG_URL 设为实例地址（如 http://localhost:8888）",
        ],
    ),
    "duckduckgo": ProviderInfo(
        name="DuckDuckGo",
        description=(
            "Zero-key public fallback. Scrapes DuckDuckGo's non-JS "
            "search pages, so expect occasional CAPTCHA / HTML-change "
            "breakage. Use it as a backup, not a primary backend."
        ),
        tier="No key needed",
        signup_url=None,
        docs_url=None,
        setup_steps=[
            "No setup required — used automatically when no other backend is configured",
        ],
        description_zh="不需要 key 的公共备用后端。抓取 DuckDuckGo 的无 JS 搜索页，偶尔会遇到验证码或页面改版而失效。适合当备用，不适合当主后端。",
        tier_zh="不需要 key",
        setup_steps_zh=[
            "无需设置：没有配置其他后端时自动使用",
        ],
    ),
    "minimax": ProviderInfo(
        name="MiniMax",
        description=(
            "Structured results via MiniMax's Coding Plan search API. "
            "Auto-selects the global (api.minimax.io) or CN "
            "(api.minimaxi.com) endpoint based on MINIMAX_API_HOST."
        ),
        tier="Coding Plan subscription",
        signup_url=(
            "https://platform.minimax.io/user-center/basic-information/interface-key"
        ),
        docs_url=None,
        setup_steps=[
            "Subscribe to a MiniMax Coding Plan",
            "Copy your Coding Plan key from the dashboard",
            "Add the key in Settings > Search",
            "For CN host: set MINIMAX_API_HOST=https://api.minimaxi.com",
        ],
        description_zh="通过 MiniMax Coding Plan 的搜索 API 返回结构化结果。根据 MINIMAX_API_HOST 自动选择国际（api.minimax.io）或国内（api.minimaxi.com）地址。",
        tier_zh="Coding Plan 订阅",
        setup_steps_zh=[
            "订阅 MiniMax Coding Plan",
            "从控制台复制 Coding Plan key",
            "在设置 > 搜索中添加密钥",
            "国内地址：设置 MINIMAX_API_HOST=https://api.minimaxi.com",
        ],
    ),
    "moonshot": ProviderInfo(
        name="Moonshot Kimi",
        description=(
            "Moonshot/Kimi web search — synthesises an answer with "
            "citations using kimi-k2.5. Returns a single answer row, "
            "not an N-result list."
        ),
        tier="Pay-as-you-go",
        signup_url="https://platform.moonshot.cn/",
        docs_url=None,
        setup_steps=[
            "Create an account at platform.moonshot.cn (or platform.moonshot.ai)",
            "Generate an API key from the dashboard",
            "Add the key in Settings > Search",
            "International keys use https://api.moonshot.ai/v1; CN keys use https://api.moonshot.cn/v1",
        ],
        description_zh="Moonshot/Kimi 网页搜索，用 kimi-k2.5 写出带引用的回答。只返回一条回答，不是 N 条结果列表。",
        tier_zh="按量付费",
        setup_steps_zh=[
            "在 platform.moonshot.cn（或 platform.moonshot.ai）注册账号",
            "在控制台生成 API key",
            "在设置 > 搜索中添加密钥",
            "国际 key 用 https://api.moonshot.ai/v1，国内 key 用 https://api.moonshot.cn/v1",
        ],
    ),
    "ollama": ProviderInfo(
        name="Ollama Web Search",
        description=(
            "Web search via Ollama's experimental /api/experimental/"
            "web_search endpoint. No web-search-specific key needed if "
            "your Ollama host is reachable and signed in."
        ),
        tier="Self-hosted",
        signup_url="https://ollama.com/",
        docs_url=None,
        setup_steps=[
            "Install and start Ollama (ollama.com/download)",
            "Run `ollama signin` to authenticate",
            "Make sure the Ollama host is reachable from OpenProgram",
            "Pick `ollama` as the default search backend in Settings",
        ],
        description_zh="通过 Ollama 实验性的 /api/experimental/web_search 接口搜索。只要 Ollama 主机可访问且已登录，就不需要单独的搜索 key。",
        tier_zh="自托管",
        setup_steps_zh=[
            "安装并启动 Ollama（ollama.com/download）",
            "运行 `ollama signin` 登录",
            "确认 OpenProgram 能访问 Ollama 主机",
            "在设置里把 `ollama` 设为默认搜索后端",
        ],
    ),
    "serper": ProviderInfo(
        name="Serper",
        description=(
            "Cheapest path to real Google SERP results from an agent. "
            "Returns clean JSON with title / link / snippet plus knowledge "
            "graph / answer-box extras when Google has them."
        ),
        tier="Free 2500 q (one-shot)",
        signup_url="https://serper.dev/",
        docs_url="https://serper.dev/api-key",
        setup_steps=[
            "Sign up at serper.dev",
            "Copy the API key from the dashboard",
            "Add the key in Settings > Search",
        ],
        description_zh="让 Agent 拿到真实 Google 搜索结果最便宜的方式。返回干净的 JSON（标题 / 链接 / 摘要），Google 有知识图谱或答案框时一并返回。",
        tier_zh="一次性免费 2500 次",
        setup_steps_zh=[
            "在 serper.dev 注册",
            "从控制台复制 API key",
            "在设置 > 搜索中添加密钥",
        ],
    ),
    "youcom": ProviderInfo(
        name="You.com",
        description=(
            "Search API with sentence-level extracts (snippets array) "
            "pre-shaped for agent consumption. Cleaner than scraping "
            "general SERPs for short-answer Q&A."
        ),
        tier="Pay-as-you-go",
        signup_url="https://api.you.com/",
        docs_url="https://documentation.you.com/api-reference/search",
        setup_steps=[
            "Sign up at api.you.com",
            "Generate an API key from the Developer Console",
            "Add the key in Settings > Search",
        ],
        description_zh="搜索 API 返回句子级摘录（snippets 数组），已为 Agent 整理好。做简短问答比抓取普通搜索结果页更干净。",
        tier_zh="按量付费",
        setup_steps_zh=[
            "在 api.you.com 注册",
            "在 Developer Console 生成 API key",
            "在设置 > 搜索中添加密钥",
        ],
    ),
    "jina": ProviderInfo(
        name="Jina AI",
        description=(
            "s.jina.ai search returns markdown-formatted hit blocks "
            "optimised for LLM consumption. Authentication is required; "
            "add a key in Settings > Search before searching."
        ),
        tier="API key required",
        signup_url="https://jina.ai/",
        docs_url="https://jina.ai/reader/",
        setup_steps=[
            "Sign up at jina.ai and create an API key",
            "Add the key in Settings > Search",
        ],
        description_zh="s.jina.ai 搜索返回为 LLM 优化的 Markdown 结果块。需要认证，搜索前先在设置 > 搜索中添加密钥。",
        tier_zh="需要 API key",
        setup_steps_zh=[
            "在 jina.ai 注册并创建 API key",
            "在设置 > 搜索中添加密钥",
        ],
    ),
    "kagi": ProviderInfo(
        name="Kagi",
        description=(
            "Paid premium search — independent index plus their T-Rank "
            "re-ranking. Substantially higher quality than free engines, "
            "especially on technical / academic queries. Subscription + "
            "per-search billing."
        ),
        tier="Subscription + per-search",
        signup_url="https://kagi.com/settings/api",
        docs_url="https://help.kagi.com/kagi/api/search.html",
        setup_steps=[
            "Subscribe to Kagi (Standard plan or above)",
            "Enable API access on the Settings → API page",
            "Add credit to the API balance (usage is metered)",
            "Add the key in Settings > Search",
        ],
        description_zh="付费的高质量搜索：独立索引加 T-Rank 重排。质量明显高于免费引擎，技术和学术查询尤其如此。订阅加按次计费。",
        tier_zh="订阅 + 按次计费",
        setup_steps_zh=[
            "订阅 Kagi（Standard 或更高套餐）",
            "在 Settings → API 页面开启 API 访问",
            "给 API 余额充值（按用量计费）",
            "在设置 > 搜索中添加密钥",
        ],
    ),
    "arxiv": ProviderInfo(
        name="ArXiv",
        description=(
            "Academic paper search against export.arxiv.org. Returns "
            "title / authors / abstract / primary-category for each hit. "
            "Best for literature-review queries; general-web providers "
            "skip ArXiv's full metadata."
        ),
        tier="No key needed",
        signup_url=None,
        docs_url="https://info.arxiv.org/help/api/index.html",
        setup_steps=[
            "No setup required — endpoint is public and unauthenticated",
            "Pass `provider=arxiv` from the agent for paper-focused queries",
        ],
        description_zh="在 export.arxiv.org 搜索学术论文，每条结果返回标题 / 作者 / 摘要 / 主分类。最适合文献调研；通用网页搜索拿不到 ArXiv 的完整元数据。",
        tier_zh="不需要 key",
        setup_steps_zh=[
            "无需设置：接口公开，不需要认证",
            "做论文相关查询时，Agent 传 `provider=arxiv`",
        ],
    ),
}


def get(provider_id: str) -> ProviderInfo | None:
    """Return metadata for the given provider id, or None if unknown.

    Lookup is lowercase-id keyed; callers can pass either ``"tavily"``
    or ``"Tavily"`` since registry names are always lowercase but UI
    display names aren't.
    """

    if not provider_id:
        return None
    return _CATALOG.get(str(provider_id).strip().lower())


def get_dict(provider_id: str) -> dict | None:
    """Same as ``get`` but returns a JSON-serializable dict.

    Used by the FastAPI route so we don't expose the dataclass on the
    wire — easier to evolve the wire format without touching the
    catalog shape.
    """

    info = get(provider_id)
    if info is None:
        return None
    return asdict(info)


def all_dicts() -> dict[str, dict]:
    """Return every catalog entry as a plain dict, keyed by provider id.

    Handy for batch endpoints. The API layer prefers per-row lookup
    via ``get_dict`` so it doesn't expose entries for unregistered
    providers, but tooling and tests can use this to dump the full
    catalog.
    """

    return {pid: asdict(info) for pid, info in _CATALOG.items()}


__all__ = ["ProviderInfo", "get", "get_dict", "all_dicts"]
