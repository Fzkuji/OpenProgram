"""Single source of truth for user-editable settings.

Every surface that views or edits settings — the ``setup`` CLI sections,
the ``openprogram ports`` command, the TUI settings screen, the web pages
— renders from the one ``SETTINGS`` list here and writes through
``set_setting`` instead of poking the config dict directly. Adding a
setting = one ``SettingSpec``, and it shows up everywhere.

Modelled on openclaw's ``parseConfigPath`` / ``setConfigValueAtPath``
(dot-path access with a prototype-pollution blocklist) and opencode's
typed config service. Per-setting ``apply`` says whether a change takes
effect immediately (``"live"``) or only on the next worker/web start
(``"next_start"``), so the editor can tell the user the truth instead of
implying everything is instant.

A value only a layer above state can judge (a bind host, the outbound URL
policy, a replay recording) is checked through the rules that layer
registers in ``state.setting_rules``; the Providers status rows come from
``state.model_facts``.

See ``docs/design/cli/redesign.md``.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import logging
import math
import os
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Optional

from openprogram.host._platform.language import tr
from openprogram.state.user import config as user_config, preferences
from openprogram.state.sandbox import settings as sandbox_settings
from openprogram.state.facts import setting_rules
from openprogram.state.facts import model as model_facts

_log = logging.getLogger(__name__)

# openclaw's isBlockedObjectKey — never let a dot-path write reach these.
_BLOCKED_KEYS = frozenset({"__proto__", "constructor", "prototype"})

APPLY_LIVE = "live"
APPLY_NEXT_START = "next_start"

@dataclass(frozen=True)
class SettingSpec:
    key: str                              # stable id, e.g. "ui.web_port"
    path: tuple[str, ...]                 # dot-path into config.json
    group: str                            # "Ports" | "Memory" | ...
    label: str
    widget: str                           # "number" | "toggle" | "enum"
    apply: str                            # APPLY_LIVE | APPLY_NEXT_START
    default: Any = None
    choices: Optional[Callable[[], list[str]]] = None   # enum options, lazy
    validate: Optional[Callable[[Any], Optional[str]]] = None  # -> error|None
    choice_labels: Optional[dict[str, tuple[str, str]]] = None  # value -> (en, zh) label
    help: str = ""
    # The label and help in Chinese, for a page in Chinese; the English shows where they are empty.
    label_zh: str = ""
    help_zh: str = ""
    secret: bool = False
    minimum: int | None = None
    # The default read from the stored config, for one that depends on another setting.
    default_from: Optional[Callable[[dict], Any]] = None
    # Optional value coercer overriding the widget's default coercion (e.g. decimal ratios or mode aliases).
    coerce: Optional[Callable[[Any], Any]] = None


# validators / choice providers


def _validate_port(v: Any) -> Optional[str]:
    try:
        p = int(v)
    except (TypeError, ValueError):
        return tr("must be a whole number", "必须是整数")
    if not 1 <= p <= 65535:
        return tr("must be in 1–65535", "必须在 1–65535 之间")
    return None


def _validate_mcp_exposed_tools(value: Any) -> Optional[str]:
    if not isinstance(value, list) or not all(
        isinstance(name, str) for name in value
    ):
        return tr("must be a JSON list of tool-name strings", "必须是由工具名称组成的 JSON 列表")
    return None


def _validate_fallback_models(value: Any) -> Optional[str]:
    if not isinstance(value, list) or not all(
        isinstance(spec, str) and spec.count("/") >= 1 and spec.split("/", 1)[0] and spec.split("/", 1)[1]
        for spec in value
    ):
        return tr('must be a JSON list of "provider/model" strings', '必须是由 "provider/model" 组成的 JSON 列表')
    return None


def _validate_compared_models(value: Any) -> Optional[str]:
    if not isinstance(value, list) or len(value) > 4 or not all(
        isinstance(entry, dict) and isinstance(entry.get("model"), str)
        and all(entry["model"].partition("/")[::2]) and (entry.get("effort") is None or isinstance(entry["effort"], str))
        for entry in value
    ):
        return tr('must be a JSON list of at most four {"model": "provider/model", "effort": "high"} objects', '必须是 JSON 列表，最多四个 {"model": "provider/model", "effort": "high"} 对象')
    return None


def _validate_otlp_endpoint(v: Any) -> Optional[str]:
    if not isinstance(v, str):
        return tr("must be an http:// or https:// address", "必须是 http:// 或 https:// 地址")
    text = v.strip()
    if text and not re.fullmatch(r"https?://[^\s/?#]+(/[^\s?#]*)?", text):
        return tr("must be an http:// or https:// address", "必须是 http:// 或 https:// 地址")
    return None


def _validate_otlp_headers(v: Any) -> Optional[str]:
    if not isinstance(v, dict) or not all(
        isinstance(k, str) and k.strip() and isinstance(val, str) for k, val in v.items()
    ):
        return tr('must be a JSON object of header names to strings', '必须是 JSON 对象，把请求头名称对应到字符串')
    return None


def _search_choices() -> list[str]:
    """``auto`` + every registered web_search provider. Best-effort: with
    no Programs loaded, or a failing provider, it degrades to just ``auto``
    rather than breaking the whole settings read."""
    try:
        from openprogram.state.facts.program import web_search_provider_names
        return ["auto"] + [n for n in web_search_provider_names() if n]
    except Exception:
        return ["auto"]


def _output_styles() -> list[str]:
    """Every discovered output style, ``default`` first; on the command line
    with the trusted ones of the folder it runs in. Best-effort: a broken
    discovery degrades to just ``default``."""
    try:
        from openprogram.state.output_style import DEFAULT_STYLE, list_styles
        names = sorted(n for n in list_styles(os.getcwd()) if n != DEFAULT_STYLE)
        return [DEFAULT_STYLE] + names
    except Exception:
        return ["default"]


def _update_channels() -> list[str]:
    """The channel names ``update.channel`` may take."""
    from openprogram.state.user.update_channels import CHANNELS
    return sorted(CHANNELS)


def _coerce(widget: str, value: Any) -> Any:
    if widget == "number":
        if isinstance(value, bool):
            raise ValueError("boolean is not a whole number")
        if isinstance(value, float) and not value.is_integer():
            raise ValueError("fractional value is not a whole number")
        if isinstance(value, str):
            stripped = value.strip()
            if not re.fullmatch(r"[+-]?\d+", stripped):
                raise ValueError("value is not a whole number")
            value = stripped
        return int(value)
    if widget == "toggle":
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if widget == "json":
        import json
        return json.loads(value) if isinstance(value, str) else value
    return str(value)


def _validate_model_ref(v: Any) -> Optional[str]:
    if not isinstance(v, str) or (v and ("/" not in v or v.startswith("/") or v.endswith("/"))):
        return tr("must be empty or provider/model", "必须为空，或写成 provider/model")
    return None


def _validate_auto_compact_percent(v: Any) -> Optional[str]:
    if not isinstance(v, int) or not 50 <= v <= 95:
        return tr("must be a whole number from 50 to 95", "必须是 50 到 95 之间的整数")
    return None


#: Where automatic compaction runs at the latest, in tokens, on a window whose
#: share is more. Claude Code starts near 400,000 on a one-million window,
#: OpenCode at 367,200.
AUTO_COMPACT_TOKEN_LIMIT = 400_000
#: A compaction can leave some 85,000 tokens on a long window, so a lower limit
#: would compact over and over; Claude Code's least is the same.
AUTO_COMPACT_TOKEN_LIMIT_MIN = 100_000


def _validate_auto_compact_token_limit(v: Any) -> Optional[str]:
    if type(v) is not int or (v != 0 and v < AUTO_COMPACT_TOKEN_LIMIT_MIN):
        return tr(f"must be 0 (no limit) or a whole number from {AUTO_COMPACT_TOKEN_LIMIT_MIN}", f"必须是 0（不限制），或不小于 {AUTO_COMPACT_TOKEN_LIMIT_MIN} 的整数")
    return None


def _default_auto_compact_token_limit(cfg: dict) -> int:
    """No limit beside a compaction share the user set: theirs alone holds."""
    try:
        own = _coerce("number", _get_at(cfg, ("context", "auto_compact_percent"), None))
    except (TypeError, ValueError):
        return AUTO_COMPACT_TOKEN_LIMIT
    return AUTO_COMPACT_TOKEN_LIMIT if _validate_auto_compact_percent(own) else 0


#: Supported compaction modes. ``clm_epoch`` is the default CLM-Epoch hybrid
#: mode; ``classic`` keeps legacy rolling summaries; ``clm_immediate`` enables
#: mid-epoch edits on serving stacks that support suffix cache reuse (SCR).
COMPACTION_MODES: tuple[str, ...] = ("clm_epoch", "classic", "clm_immediate")
DEFAULT_COMPACTION_MODE = "clm_epoch"

CLM_SOFT_WARN_RATIO_DEFAULT = 0.65
CLM_SOFT_WARN_RATIO_MIN = 0.30
CLM_SOFT_WARN_RATIO_MAX = 0.90

CLM_SOFT_COMMIT_RATIO_DEFAULT = 0.85
CLM_SOFT_COMMIT_RATIO_MIN = 0.50
CLM_SOFT_COMMIT_RATIO_MAX = 0.98

CLM_RATIO_MIN_GAP = 0.05

CLM_MAX_WORKING_STATE_TOKENS_DEFAULT = 8_000
CLM_MAX_WORKING_STATE_TOKENS_MIN = 1_000
CLM_MAX_WORKING_STATE_TOKENS_MAX = 64_000

CLM_MAX_PINNED_TOKENS_DEFAULT = 12_000
CLM_MAX_PINNED_TOKENS_MIN = 0
CLM_MAX_PINNED_TOKENS_MAX = 96_000

CLM_MIN_SAVED_TOKENS_DEFAULT = 2_048
CLM_MIN_SAVED_TOKENS_MIN = 256
CLM_MIN_SAVED_TOKENS_MAX = 65_536

CLM_MAX_INDEX_EPOCHS_DEFAULT = 16
CLM_MAX_INDEX_EPOCHS_MIN = 4
CLM_MAX_INDEX_EPOCHS_MAX = 128

CLM_ROLLUP_BATCH_SIZE_DEFAULT = 8
CLM_ROLLUP_BATCH_SIZE_MIN = 2
CLM_ROLLUP_BATCH_SIZE_MAX = 32

ANTHROPIC_CONTEXT_EDITS_MODES: tuple[str, ...] = ("off", "auto", "tools_only")
DEFAULT_ANTHROPIC_CONTEXT_EDITS_MODE = "off"

OPENAI_RESPONSES_COMPACT_MODES: tuple[str, ...] = ("off", "reactive")
DEFAULT_OPENAI_RESPONSES_COMPACT_MODE = "off"


def _coerce_anthropic_context_edits(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("Anthropic context editing mode must be a string")
    return value.strip().lower()


def _coerce_openai_responses_compact(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("OpenAI Responses compaction mode must be a string")
    return value.strip().lower()


def _coerce_compaction_mode(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("compaction mode must be a string")
    text = value.strip().lower()
    if text == "hybrid_clm":
        return DEFAULT_COMPACTION_MODE
    return text


def _coerce_ratio(value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError("boolean is not a decimal ratio")
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError("ratio cannot be empty")
        value = stripped
    out = float(value)
    if not math.isfinite(out):
        raise ValueError("ratio must be finite")
    return out


def _validate_clm_soft_warn_ratio(v: Any) -> Optional[str]:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
        return tr(
            f"must be a decimal ratio from {CLM_SOFT_WARN_RATIO_MIN:.2f} to {CLM_SOFT_WARN_RATIO_MAX:.2f}",
            f"必须是 {CLM_SOFT_WARN_RATIO_MIN:.2f} 到 {CLM_SOFT_WARN_RATIO_MAX:.2f} 之间的小数比例",
        )
    if not CLM_SOFT_WARN_RATIO_MIN <= float(v) <= CLM_SOFT_WARN_RATIO_MAX:
        return tr(
            f"must be a decimal ratio from {CLM_SOFT_WARN_RATIO_MIN:.2f} to {CLM_SOFT_WARN_RATIO_MAX:.2f}",
            f"必须是 {CLM_SOFT_WARN_RATIO_MIN:.2f} 到 {CLM_SOFT_WARN_RATIO_MAX:.2f} 之间的小数比例",
        )
    return None


def _validate_clm_soft_commit_ratio(v: Any) -> Optional[str]:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
        return tr(
            f"must be a decimal ratio from {CLM_SOFT_COMMIT_RATIO_MIN:.2f} to {CLM_SOFT_COMMIT_RATIO_MAX:.2f}",
            f"必须是 {CLM_SOFT_COMMIT_RATIO_MIN:.2f} 到 {CLM_SOFT_COMMIT_RATIO_MAX:.2f} 之间的小数比例",
        )
    if not CLM_SOFT_COMMIT_RATIO_MIN <= float(v) <= CLM_SOFT_COMMIT_RATIO_MAX:
        return tr(
            f"must be a decimal ratio from {CLM_SOFT_COMMIT_RATIO_MIN:.2f} to {CLM_SOFT_COMMIT_RATIO_MAX:.2f}",
            f"必须是 {CLM_SOFT_COMMIT_RATIO_MIN:.2f} 到 {CLM_SOFT_COMMIT_RATIO_MAX:.2f} 之间的小数比例",
        )
    return None


def _default_clm_soft_warn_ratio(cfg: dict) -> float:
    """Honor legacy ``context.clm_soft_nudge_percent`` when ratio is unset."""
    legacy = _get_at(cfg, ("context", "clm_soft_nudge_percent"), None)
    if legacy is not None:
        try:
            ratio = _coerce_ratio(legacy) / 100.0
        except (TypeError, ValueError):
            return CLM_SOFT_WARN_RATIO_DEFAULT
        if _validate_clm_soft_warn_ratio(ratio) is None:
            return round(ratio, 4)
    return CLM_SOFT_WARN_RATIO_DEFAULT


def _validate_int_range(lo: int, hi: int) -> Callable[[Any], Optional[str]]:
    def _check(v: Any) -> Optional[str]:
        if type(v) is not int or not lo <= v <= hi:
            return tr(f"must be a whole number from {lo} to {hi}", f"必须是 {lo} 到 {hi} 之间的整数")
        return None
    return _check


def _default_clm_max_index_epochs(cfg: dict) -> int:
    """Honor legacy ``context.lcm_max_index_epochs`` when the canonical key is unset."""
    legacy = _get_at(cfg, ("context", "lcm_max_index_epochs"), None)
    if legacy is not None:
        try:
            n = _coerce("number", legacy)
        except (TypeError, ValueError):
            return CLM_MAX_INDEX_EPOCHS_DEFAULT
        if CLM_MAX_INDEX_EPOCHS_MIN <= n <= CLM_MAX_INDEX_EPOCHS_MAX:
            return n
    return CLM_MAX_INDEX_EPOCHS_DEFAULT


@dataclass(frozen=True)
class CLMCompactionSettings:
    """Validated, safely clamped CLM-Epoch compaction settings snapshot."""

    compaction_mode: str = DEFAULT_COMPACTION_MODE
    clm_soft_warn_ratio: float = CLM_SOFT_WARN_RATIO_DEFAULT
    clm_soft_commit_ratio: float = CLM_SOFT_COMMIT_RATIO_DEFAULT
    clm_max_working_state_tokens: int = CLM_MAX_WORKING_STATE_TOKENS_DEFAULT
    clm_max_pinned_tokens: int = CLM_MAX_PINNED_TOKENS_DEFAULT
    clm_min_saved_tokens: int = CLM_MIN_SAVED_TOKENS_DEFAULT
    clm_max_index_epochs: int = CLM_MAX_INDEX_EPOCHS_DEFAULT
    clm_rollup_batch_size: int = CLM_ROLLUP_BATCH_SIZE_DEFAULT


def _validate_limit(v: Any) -> Optional[str]:
    """A collaboration budget: any whole number ≥ 0, where 0 = no limit."""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return tr("must be a whole number (0 = no limit)", "必须是整数（0 表示不限制）")
    if n < 0:
        return tr("must be 0 (no limit) or a positive whole number", "必须是 0（不限制）或正整数")
    return None


def _validate_nonnegative_number(v: Any) -> Optional[str]:
    """A spend limit: any number >= 0, where 0 = no limit."""
    if isinstance(v, bool):
        return tr("must be a number (0 = no limit)", "必须是数字（0 表示不限制）")
    try:
        n = float(v)
    except (TypeError, ValueError):
        return tr("must be a number (0 = no limit)", "必须是数字（0 表示不限制）")
    if n != n or n < 0 or n == float("inf"):
        return tr("must be 0 (no limit) or a positive number", "必须是 0（不限制）或正数")
    return None


def _validate_positive_optional(v: Any) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
        return tr("must be empty (inherit/unlimited) or a positive whole number", "必须为空（继承或不限制）或正整数")
    return None


def _validate_positive_decimal_optional(v: Any) -> Optional[str]:
    if v is None:
        return None
    if not isinstance(v, str):
        return tr("must be a decimal string", "必须是写成字符串的十进制数")
    try:
        value = Decimal(v)
    except InvalidOperation:
        return tr("must be a decimal string", "必须是写成字符串的十进制数")
    if not value.is_finite() or value <= 0 or value.as_tuple().exponent < -6:
        return tr("must be positive with at most 6 decimal places", "必须是正数，最多 6 位小数")
    return None


def _validate_memory_writer_trigger(v: Any) -> Optional[str]:
    if v not in {8_000, 16_000, 32_000}:
        return tr("must be one of 8000, 16000, 32000", "必须是 8000、16000、32000 之一")
    return None


def _validate_memory_trigger_turns(v: Any) -> Optional[str]:
    if isinstance(v, bool) or not isinstance(v, int) or (v != 0 and not 4 <= v <= 200):
        return tr("must be 0 (off) or a whole number from 4 to 200", "必须是 0（关闭）或 4 到 200 之间的整数")
    return None


def _validate_memory_idle_minutes(v: Any) -> Optional[str]:
    if isinstance(v, bool) or not isinstance(v, int) or not 5 <= v <= 10_080:
        return tr("must be a whole number of minutes from 5 to 10080 (7 days)", "必须是 5 到 10080（7 天）之间的整数分钟")
    return None


def _validate_memory_daily_tokens(v: Any) -> Optional[str]:
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 1_000_000_000:
        return tr("must be a whole number from 0 (no cap) to 1000000000", "必须是 0（不限制）到 1000000000 之间的整数")
    return None


def _validate_memory_top_k(v: Any) -> Optional[str]:
    if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 10:
        return tr("must be a whole number in 1–10", "必须是 1–10 之间的整数")
    return None


def _validate_memory_recent_limit(v: Any) -> Optional[str]:
    if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 500:
        return tr("must be a whole number in 1–500", "必须是 1–500 之间的整数")
    return None


def _validate_memory_core_max_tokens(v: Any) -> Optional[str]:
    if isinstance(v, bool) or not isinstance(v, int) or (v != 0 and not 200 <= v <= 16_000):
        return tr(
            "must be 0 (disable core render) or a whole number in 200–16000",
            "必须是 0（关闭核心渲染）或 200–16000 之间的整数",
        )
    return None


AUTO_MODE_MAX_RULES = 50
AUTO_MODE_MAX_RULE_CHARS = 500
AUTO_MODE_MAX_ENV_CHARS = 2000


def _validate_auto_mode_rules_list(v: Any) -> Optional[str]:
    if not isinstance(v, list):
        return tr(
            f"must be a JSON list of up to {AUTO_MODE_MAX_RULES} non-empty rule strings",
            f"必须是 JSON 字符串列表，最多 {AUTO_MODE_MAX_RULES} 条非空规则",
        )
    if len(v) > AUTO_MODE_MAX_RULES:
        return tr(
            f"must contain at most {AUTO_MODE_MAX_RULES} rules",
            f"最多只能包含 {AUTO_MODE_MAX_RULES} 条规则",
        )
    for item in v:
        if not isinstance(item, str) or not item.strip():
            return tr(
                "each rule must be a non-empty string",
                "每条规则都必须是非空字符串",
            )
        if len(item.strip()) > AUTO_MODE_MAX_RULE_CHARS:
            return tr(
                f"each rule must be at most {AUTO_MODE_MAX_RULE_CHARS} characters",
                f"每条规则不能超过 {AUTO_MODE_MAX_RULE_CHARS} 个字符",
            )
    return None


def _validate_auto_mode_environment(v: Any) -> Optional[str]:
    if not isinstance(v, str):
        return tr(
            f"must be a string of at most {AUTO_MODE_MAX_ENV_CHARS} characters",
            f"必须是字符串，且不超过 {AUTO_MODE_MAX_ENV_CHARS} 个字符",
        )
    if len(v.strip()) > AUTO_MODE_MAX_ENV_CHARS:
        return tr(
            f"must be at most {AUTO_MODE_MAX_ENV_CHARS} characters",
            f"不能超过 {AUTO_MODE_MAX_ENV_CHARS} 个字符",
        )
    return None


def _validate_hooks(v: Any) -> Optional[str]:
    if not isinstance(v, dict):
        return tr('must be a JSON object: {"<event>": [{"command": "...", "timeout": 60}]}', '必须是 JSON 对象：{"<event>": [{"command": "...", "timeout": 60}]}')
    for event, entries in v.items():
        if not isinstance(entries, list):
            return tr(f"{event}: must map to a list of entries", f"{event}：必须对应一个条目列表")
        for e in entries:
            if not isinstance(e, dict):
                return tr(f'{event}: each entry must be a JSON object', f"{event}：每个条目都必须是 JSON 对象")
            hook_type = e.get("type")
            if hook_type is not None and hook_type not in ("command", "http", "prompt", "agent"):
                return tr(
                    f'{event}: type must be "command", "http", "prompt", or "agent"',
                    f'{event}：type 必须是 "command"、"http"、"prompt" 或 "agent"',
                )
            needs = {"http": "url", "prompt": "prompt", "agent": "prompt"}.get(hook_type, "command")
            if not isinstance(e.get(needs), str) or not e[needs].strip():
                return tr(f'{event}: each entry needs a non-empty "{needs}" string', f'{event}：每个条目都需要非空的字符串 "{needs}"')
            if (m := e.get("matcher")) is not None:
                try:
                    re.compile(m if m != "*" else "")
                except (re.error, TypeError):
                    return tr(f'{event}: matcher must name tools ("Bash|Edit") or be a regular expression', f'{event}：matcher 必须写明工具（"Bash|Edit"）或是正则表达式')
            if e.get("if") is not None and not isinstance(e["if"], str):
                return tr(f'{event}: if must be a permission rule such as "Bash(git *)"', f'{event}：if 必须是权限规则，例如 "Bash(git *)"')
            if e.get("enabled") is not None and not isinstance(e["enabled"], bool):
                return tr(f"{event}: enabled must be true or false", f"{event}：enabled 必须是 true 或 false")
            if e.get("cwd") is not None and not isinstance(e["cwd"], str):
                return tr(f"{event}: cwd must be a folder", f"{event}：cwd 必须是文件夹")
            if e.get("shell") is not None and e.get("shell") not in ("bash", "powershell"):
                return tr(f'{event}: shell must be "bash" or "powershell"', f'{event}：shell 必须是 "bash" 或 "powershell"')
            a = e.get("args")
            if a is not None and not (isinstance(a, list) and all(isinstance(x, str) for x in a)):
                return tr(f"{event}: args must be a list of strings", f"{event}：args 必须是字符串列表")
            t = e.get("timeout")
            if t is not None and (not isinstance(t, int) or isinstance(t, bool)
                                  or not 1 <= t <= 300):
                return tr(f"{event}: timeout must be a whole number from 1 to 300 seconds", f"{event}：timeout 必须是 1 到 300 之间的整数，以秒为单位")
            mt = e.get("max_turns")
            if mt is not None and (not isinstance(mt, int) or isinstance(mt, bool)
                                   or not 1 <= mt <= 10):
                return tr(f"{event}: max_turns must be a whole number from 1 to 10", f"{event}：max_turns 必须是 1 到 10 之间的整数")
            mdl = e.get("model")
            if mdl is not None:
                if not isinstance(mdl, str):
                    return tr(f'{event}: model must be empty or "provider/model"', f'{event}：model 必须为空或写成 "provider/model"')
                clean_mdl = mdl.strip()
                if clean_mdl and (
                    "/" not in clean_mdl
                    or not all(part.strip() for part in clean_mdl.split("/", 1))
                    or any(ch.isspace() for ch in clean_mdl)
                ):
                    return tr(f'{event}: model must be empty or "provider/model"', f'{event}：model 必须为空或写成 "provider/model"')
    return None


# the registry

SETTINGS: list[SettingSpec] = [
    SettingSpec(
        key="execution.prevent_idle_sleep", path=("execution", "prevent_idle_sleep"),
        group="Execution", label="Prevent idle system sleep", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="Prevent idle system sleep during active agent execution. Disabled by default. "
             "Read at the next execution; the display may still sleep. Linux needs systemd-inhibit, "
             "and a suspend you ask for waits for the execution there.",
        label_zh="执行时阻止系统休眠",
        help_zh="Agent 执行期间阻止系统因空闲而休眠。默认关闭。下一次执行时读取；显示器仍可能熄灭。Linux 需要 systemd-inhibit，你主动要求的休眠会等执行结束。",
    ),
    SettingSpec(
        key="execution.instant_steer", path=("execution", "instant_steer"),
        group="Execution", label="Steer interrupts the current response", widget="toggle",
        apply=APPLY_LIVE, default=True,
        help="On by default. A message sent while the agent is replying stops the response being "
             "generated (text, reasoning or a tool call still being written) and continues with your "
             "message. Tools that already started still finish first. Off: the message waits until the "
             "current response ends.",
        label_zh="新消息打断当前回复",
        help_zh="默认开启。Agent 回复期间发来的消息会停止正在生成的回复（文字、思考或还没写完的工具调用），接着处理你的消息；已经开始的工具会先完成。关闭：消息等当前回复结束后再处理。",
    ),
    SettingSpec(
        key="execution.code_change_policy", path=("execution", "code_change_policy"),
        group="Execution", label="Function code after restart", widget="enum",
        apply=APPLY_LIVE, default="keep_original", choices=lambda: ["keep_original", "use_latest"],
        help="Durable functions keep their original code by default. use_latest resumes with current code "
             "and saved step results. Incompatible progress requires explicit recovery. "
             "An individual Continue command can override this choice.",
        label_zh="重启后的函数代码",
        help_zh="持久执行的函数默认继续用原来的代码。使用最新代码则用当前代码和已保存的步骤结果继续；进度不兼容时需要明确恢复。单次继续命令可以改用另一种。",
        choice_labels={
            "keep_original": ("Keep the original code", "保留原代码"),
            "use_latest": ("Use the latest code", "使用最新代码"),
        },
    ),
    SettingSpec(
        key="execution.auto_resume_window_seconds", path=("execution", "auto_resume_window_seconds"),
        group="Execution", label="Automatic restart window (seconds)", widget="number",
        apply=APPLY_LIVE, default=-1, minimum=-1,
        validate=lambda v: None if type(v) is int and v >= -1 else tr("must be -1 or a nonnegative whole number", "必须是 -1 或非负整数"),
        help="Automatically continue restart-owned checkpoints after interruption. "
             "Default: -1 (no time limit). Zero disables automatic restart; positive values set a deadline in seconds. Existing deadlines never extend; "
             "user pauses, cancellation and unconfirmed external operations require explicit recovery.",
        label_zh="自动续跑时限（秒）",
        help_zh="中断后自动继续由重启负责的检查点。默认 -1（不限时）；0 关闭自动续跑；正数为期限的秒数。已有期限不会延长；用户暂停、取消和未确认的外部操作需要明确恢复。",
    ),
    SettingSpec(
        key="execution.native_delete", path=("execution", "native_delete"),
        group="Execution", label="Delete without the trash", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="Off by default: files the agent deletes (rm, rmdir, unlink, find -delete, git clean, "
             "and Python and Node delete calls) move to a trash that `openprogram trash restore` "
             "brings back, on this computer, in Docker containers and on SSH hosts. On: commands "
             "started from then on delete for good. The sandbox and permission rules are unchanged.",
        label_zh="删除时不经过回收站",
        help_zh="默认关闭：Agent 删除的文件（rm、rmdir、unlink、find -delete、git clean，以及 Python 和 Node 的删除调用）移入回收站，可用 `openprogram trash restore` 恢复，本机、Docker 容器和 SSH 主机上都如此。开启：此后启动的命令会永久删除。沙箱和权限规则不变。",
    ),
    SettingSpec(
        key="execution.file_snapshots", path=("execution", "file_snapshots"),
        group="Execution", label="Record files around commands", widget="enum",
        apply=APPLY_LIVE, default="snapshots", choices=lambda: ["snapshots", "compare", "scan"],
        choice_labels={"snapshots": ("Snapshots of the project", "项目快照"),
                       "compare": ("Both, and log differences", "两种都做并记录差异"),
                       "scan": ("Scan for small files", "扫描小文件")},
        help="How the files a command, a tool of an MCP server or a plugin, or an outside agent such as Claude Code "
             "deletes or overwrites are kept for Rewind. snapshots: a copy of the project folder before and after each command or turn, for 30 days. "
             "scan: only files up to 512 KB, 64 for each command or turn. compare: both, and what only the scan found is written to the log.",
        label_zh="记录命令前后的文件",
        help_zh="命令、MCP 服务器或插件的工具、外部 Agent（例如 Claude Code）删除或覆盖的文件怎样保存，供回退使用。"
                "snapshots：每条命令或每一轮前后各保存一份项目文件夹的快照，保留 30 天。"
                "scan：只保存 512 KB 以内的文件，每条命令或每一轮最多 64 个。compare：两种都做，只有扫描发现的改动写入日志。",
    ),
    SettingSpec(
        key="execution.trash_retention_days", path=("execution", "trash_retention_days"),
        group="Storage", label="Keep deleted files (days)", widget="number",
        apply=APPLY_LIVE, default=30, minimum=0,
        validate=lambda v: None if type(v) is int and v >= 0 else tr("must be 0 (keep) or a positive whole number", "必须是 0（保留）或正整数"),
        help="A run's deleted files are removed from the trash this many days after its last "
             "deletion. Default 30; 0 keeps them until the size limit applies.",
        label_zh="已删除文件保留天数",
        help_zh="一次运行删除的文件，在它最后一次删除后过这么多天从回收站清除。默认 30；0 表示一直保留，直到超过大小上限。",
    ),
    SettingSpec(
        key="execution.trash_max_mb", path=("execution", "trash_max_mb"),
        group="Storage", label="Trash size limit (MB)", widget="number",
        apply=APPLY_LIVE, default=5120, minimum=0,
        validate=lambda v: None if type(v) is int and v >= 0 else tr("must be 0 (no limit) or a positive whole number", "必须是 0（不限制）或正整数"),
        help="When the trash on this computer holds more than this, the deleted files of a run that alone "
             "exceeds it go first, then the oldest. What was deleted in the last 24 hours stays. "
             "Default 5120 (5 GB); 0 means no limit.",
        label_zh="回收站大小上限（MB）",
        help_zh="本机回收站超过这个大小时，先清除单独就超过上限的运行所删除的文件，再从最早的开始清除。"
                "最近 24 小时内删除的内容会保留。默认 5120（5 GB）；0 表示不限。",
    ),
    SettingSpec(
        key="ui.web_port", path=("ui", "web_port"), group="Ports",
        minimum=1,
        label="Frontend port", widget="number",
        apply=APPLY_NEXT_START, default=preferences.DEFAULT_WEB_PORT,
        validate=_validate_port,
        help="The port the web UI itself is served on — the address you open "
             "in the browser. Must differ from the backend port.",
        label_zh="前端端口",
        help_zh="网页界面本身使用的端口，也就是在浏览器里打开的地址。必须和后端端口不同。",
    ),
    SettingSpec(
        key="ui.open_browser", path=("ui", "open_browser"), group="Ports",
        label="Auto-open browser", widget="toggle",
        apply=APPLY_NEXT_START, default=True,
        help="When you run `openprogram web`, also pop open a browser window "
             "pointed at the UI. Turn off to start the server only and open "
             "the address yourself (e.g. on a headless server).",
        label_zh="自动打开浏览器",
        help_zh="运行 `openprogram web` 时，同时打开一个指向界面的浏览器窗口。关闭后只启动服务器，地址自己打开（比如在没有显示器的服务器上）。",
    ),
    SettingSpec(
        key="web.host", path=("web", "host"), group="Ports",
        label="Bind address", widget="text",
        apply=APPLY_NEXT_START, default="127.0.0.1",
        validate=setting_rules.validator("web.host"),
        help="Network interface the server listens on. The default only "
             "accepts connections from this machine. Setting 0.0.0.0 exposes "
             "the authenticated UI to other interfaces and requires at least "
             "one exact web.allowed_origins entry. Prefer HTTPS through a "
             "same-host reverse proxy for any untrusted network.",
        label_zh="监听地址",
        help_zh="服务器监听的网络接口。默认只接受本机连接。设为 0.0.0.0 会把需要登录的界面开放给其他网络接口，并且至少要填一个精确的 web.allowed_origins。不可信的网络上，优先通过同机的反向代理走 HTTPS。",
    ),
    SettingSpec(
        key="web.allowed_origins", path=("web", "allowed_origins"),
        group="Ports", label="Allowed browser origins", widget="json",
        apply=APPLY_NEXT_START, default=[],
        validate=setting_rules.validator("web.allowed_origins"),
        help="Exact browser Origins allowed to address this OpenProgram "
             "instance. Each value is scheme://host[:port], such as "
             "https://agent.example.com. This is a request-Origin and Host "
             "allowlist, not a CORS list for cross-origin frontends.",
        label_zh="允许的浏览器来源",
        help_zh="允许访问这个 OpenProgram 的浏览器 Origin，需精确匹配。每项写成 scheme://host[:port]，如 https://agent.example.com。这是请求 Origin 和 Host 的允许名单，不是给跨域前端用的 CORS 列表。",
    ),
    SettingSpec(
        key="web.anywhere", path=("web", "anywhere"), group="Ports",
        label="Open from anywhere", widget="toggle",
        apply=APPLY_NEXT_START, default=False,
        help="Publish this OpenProgram at a public https://<name>.ts.net "
             "address through the Tailscale built into OpenProgram, so "
             "other devices reach it from any network with no app. Every "
             "device still pairs with a one-time code. Settings → Devices "
             "switches it at once; set here, it applies on the next "
             "start.",
        label_zh="随处访问",
        help_zh="通过 OpenProgram 内置的 Tailscale，把这个 OpenProgram 发布到公开的 https://<name>.ts.net 地址，其他设备在任何网络下都能访问，不用装 App。每台设备仍要用一次性验证码配对。在 设置 → 设备 里切换立即生效；在这里设置，下次启动时生效。",
    ),
    SettingSpec(
        key="own_computers.give_keys", path=("own_computers", "give_keys"), group="Security",
        label="Let my paired computers copy the keys here", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="Another computer of yours that is paired with this one can keep its setup the same as here. With this "
             "on, and only when Keys is chosen there and the connection is encrypted, that includes the API keys of "
             "model services and the secrets of MCP servers. A computer that is not among your devices gets none. "
             "Sign-ins are never copied. Off: the keys stay on this computer.",
        label_zh="允许我配对的电脑复制这里的密钥",
        help_zh="与这台电脑配对的、你自己的其他电脑可以保持与这里相同的配置。打开后，如果那台电脑选择了“密钥”且连接已加密，"
                "模型服务的 API 密钥和 MCP 服务器的机密也包括在内。不在你的设备中的电脑不会得到。登录状态从不复制。关闭时，密钥只留在这台电脑上。",
    ),
    SettingSpec(
        key="projects.auto_generate_logo",
        path=("projects", "auto_generate_logo"),
        group="Projects",
        label="Auto-generate project logos",
        label_zh="自动生成项目 Logo",
        widget="toggle",
        apply=APPLY_LIVE,
        default=True,
        help="When a text-to-image model is configured, automatically generate a unified flat-style logo in the background whenever a new project folder is added.",
        help_zh="已配置文生图大模型时，新增项目文件夹后自动在后台生成统一扁平化风格的项目 Logo。",
    ),
    SettingSpec(
        key="sessions.auto_archive_after_days",
        path=("sessions", "auto_archive_after_days"),
        group="Sessions",
        label="Auto-archive inactive chats (days)",
        label_zh="自动归档不活跃对话（天数）",
        widget="enum",
        apply=APPLY_LIVE,
        default="0",
        choices=lambda: ["0", "14", "30", "90"],
        choice_labels={
            "0": ("Off", "关闭"),
            "14": ("14 days", "14 天"),
            "30": ("30 days", "30 天"),
            "90": ("90 days", "90 天"),
        },
        help="Automatically archive inactive chats after this many days (0 turns it off). Pinned, unread, running, and active Always-on Goal sessions are never auto-archived.",
        help_zh="超过设定天数无活动的对话将自动归档（0 表示关闭）。置顶、未读、运行中及含活跃 Always-on Goal 的对话不会被自动归档。",
    ),
    SettingSpec(
        key="sessions.auto_archive_sync_external",
        path=("sessions", "auto_archive_sync_external"),
        group="Sessions",
        label="Sync auto-archive to external CLIs",
        label_zh="自动归档同步到外部 CLI",
        widget="toggle",
        apply=APPLY_LIVE,
        default=False,
        help="When enabled, background auto-archiving also schedules archive sync for imported external sessions (Claude Code, Codex, etc.). Off by default to avoid background notice noise.",
        help_zh="开启后，后台自动归档也会同步归档导入的外部对话（Claude Code、Codex 等）。默认关闭以避免后台提示干扰。",
    ),
    SettingSpec(
        key="mcp_server.exposed_tools",
        path=("mcp_server", "exposed_tools"),
        group="MCP server",
        label="Exposed Runtime tools",
        widget="json",
        apply=APPLY_NEXT_START,
        default=[],
        validate=_validate_mcp_exposed_tools,
        help="Runtime tools available to authenticated MCP clients. Empty by "
             "default; changes apply on the next server start.",
        label_zh="对外提供的 Runtime 工具",
        help_zh="已认证的 MCP 客户端可以使用的 Runtime 工具。默认为空；更改在服务器下次启动时生效。",
    ),
    SettingSpec(
        key="mcp_server.live_control",
        path=("mcp_server", "live_control"),
        group="MCP server",
        label="Allow local MCP clients to request Live Control",
        label_zh="允许本机 MCP 客户端请求实时控制",
        widget="toggle",
        apply=APPLY_LIVE,
        default=False,
        help="When enabled, local loopback HTTP MCP clients can inspect Live Control status, draw 5-second screen annotations (max 20/min), and give a running Live Control plain-text tasks, which it does without asking you. Off by default; never exposed over stdio or non-loopback connections.",
        help_zh="开启后，本机回环 HTTP MCP 客户端可查看实时控制状态、绘制 5 秒自动消失的屏幕标注（每分钟最多 20 次），并把纯文本任务交给正在运行的实时控制，直接执行、不再询问。默认关闭，绝不通过 stdio 或非本机连接开放。",
    ),
    SettingSpec(
        key="security.outbound_url",
        path=("security", "outbound_url"),
        group="Security",
        label="Outbound URL security",
        widget="json",
        apply=APPLY_LIVE,
        default={"exceptions": []},
        validate=setting_rules.validator("security.outbound_url"),
        help="Owner-only exact Origin or CIDR exceptions for declared "
             "configured-service consumers, plus an optional policy proxy "
             "that explicitly asserts target-policy enforcement.",
        label_zh="出站网址安全",
        help_zh="仅限所有者：为已声明的服务使用方设置精确的 Origin 或 CIDR 例外，以及一个可选的、明确声明会执行目标策略的代理。",
    ),
    SettingSpec(
        key="security.outbound_url.model_tools",
        path=("security", "outbound_url", "model_tools"),
        group="Security", label="Model tool fetches", widget="enum",
        apply=APPLY_LIVE, default="open", choices=lambda: ["open", "strict"],
        help="What web_fetch and image downloads may reach in the owner's own "
             "turns. `open` (default) reaches any address, including this "
             "machine and the private network. `strict` blocks private "
             "addresses and unusual ports. Everyone else's turns are always "
             "strict.",
        label_zh="模型工具的访问范围",
        help_zh="在所有者自己的回合里，web_fetch 和图片下载可以访问哪里。开放（默认）可访问任何地址，包括本机和内网；严格会阻止内网地址和不常见的端口。其他人的回合始终严格。",
        choice_labels={
            "open": ("Open", "开放"),
            "strict": ("Strict", "严格"),
        },
    ),
    SettingSpec(
        key="voice.engine", path=("voice", "engine"),
        group="Voice", label="Speech-to-text engine", widget="enum",
        apply=APPLY_LIVE, default="auto",
        choices=lambda: ["auto", "openai", "groq", "local"],
        help="Turns the composer microphone's recording into text. `auto` uses local "
             "whisper.cpp when its model is downloaded, then OpenAI, then Groq. "
             "`local` keeps audio on this computer; whisper.cpp and its model download on "
             "first use (an Intel Mac needs `brew install whisper-cpp`).",
        label_zh="语音转文字引擎",
        help_zh="把输入框麦克风的录音转成文字。自动：本机 whisper.cpp 的模型已下载时用它，否则用 OpenAI，再否则用 Groq。本机：音频不离开这台电脑，whisper.cpp 和模型在首次使用时下载（Intel Mac 需要 `brew install whisper-cpp`）。",
        choice_labels={
            "auto": ("Auto", "自动"),
            "openai": ("OpenAI", "OpenAI"),
            "groq": ("Groq", "Groq"),
            "local": ("Local whisper.cpp", "本机 whisper.cpp"),
        },
    ),
    SettingSpec(
        key="voice.language", path=("voice", "language"),
        group="Voice", label="Spoken language", widget="enum",
        apply=APPLY_LIVE, default="auto",
        choices=lambda: ["auto", "zh", "en", "ja", "ko", "fr", "de", "es"],
        help="`auto` lets the engine detect the language of each phrase.",
        label_zh="说话语言",
        help_zh="自动：由引擎识别每句话的语言。",
        choice_labels={
            "auto": ("Detect automatically", "自动识别"),
            "zh": ("Chinese", "中文"),
            "en": ("English", "英语"),
            "ja": ("Japanese", "日语"),
            "ko": ("Korean", "韩语"),
            "fr": ("French", "法语"),
            "de": ("German", "德语"),
            "es": ("Spanish", "西班牙语"),
        },
    ),
    SettingSpec(
        key="voice.model", path=("voice", "model"),
        group="Voice", label="Speech model", widget="text",
        apply=APPLY_LIVE, default="",
        help="Empty uses the engine's default: gpt-4o-mini-transcribe (OpenAI), "
             "whisper-large-v3-turbo (Groq), large-v3-turbo-q5_0 (local). Applies only when an engine is chosen.",
        label_zh="语音模型",
        help_zh="留空使用引擎的默认模型：gpt-4o-mini-transcribe（OpenAI）、whisper-large-v3-turbo（Groq）、large-v3-turbo-q5_0（本机）。只在指定了引擎时生效。",
    ),
    SettingSpec(
        key="voice.cloud_policy", path=("voice", "cloud_policy"),
        group="Voice", label="Cloud audio privacy policy", label_zh="云端语音隐私策略", widget="enum",
        apply=APPLY_LIVE, default="ask_before_cloud",
        choices=lambda: ["local_only", "ask_before_cloud", "cloud_allowed"],
        choice_labels={
            "local_only": ("Local only", "仅本机处理"),
            "ask_before_cloud": ("Ask before cloud", "云端前询问"),
            "cloud_allowed": ("Allow cloud", "允许云端"),
        },
        help="Controls whether recorded audio and speech may leave this computer. "
             "`local_only` forbids every remote STT/TTS upload. `ask_before_cloud` uses a ready local "
             "engine silently and asks before sending audio to an unapproved cloud provider. "
             "`cloud_allowed` permits configured cloud engines.",
        help_zh="控制录音与语音是否可以离开本机。仅本机处理：禁止任何远程 STT/TTS 上传；"
                "云端前询问：本地模型就绪时静默走本机，发往未授权云端服务前先确认；"
                "允许云端：按配置自动使用云端语音服务。",
    ),
    SettingSpec(
        key="voice.cloud_approved_providers", path=("voice", "cloud_approved_providers"),
        group="Voice", label="Approved cloud voice providers", label_zh="已授权的云端语音服务商", widget="json",
        apply=APPLY_LIVE, default=[],
        validate=lambda v: None if isinstance(v, list) and all(isinstance(x, str) for x in v)
        else tr("must be a JSON list of provider IDs", "必须是服务商 ID 的 JSON 列表"),
        help="Cloud speech providers explicitly approved under `ask_before_cloud` (for example `[\"openai\"]`).",
        help_zh="在“云端前询问”策略下已明确授权的云端语音服务商列表（例如 `[\"openai\"]`）。",
    ),
    SettingSpec(
        key="voice.auto_transcribe_voice_messages", path=("voice", "auto_transcribe_voice_messages"),
        group="Voice", label="Automatically transcribe voice messages", label_zh="自动转写语音消息", widget="toggle",
        apply=APPLY_LIVE, default=True,
        help="Automatically transcribe incoming voice notes from iOS and chat channels according to the privacy policy.",
        help_zh="按隐私策略自动转写来自 iOS 与聊天渠道的入站语音条。",
    ),
    SettingSpec(
        key="voice.max_auto_transcribe_minutes", path=("voice", "max_auto_transcribe_minutes"),
        group="Voice", label="Maximum automatic transcription length (minutes)", label_zh="自动转写最大时长（分钟）",
        widget="number", apply=APPLY_LIVE, default=30, minimum=1,
        validate=lambda v: None if type(v) is int and 1 <= v <= 240 else tr("must be an integer between 1 and 240", "必须是 1 到 240 之间的整数"),
        help="Recordings longer than this limit are kept as files without automatic transcription. Default: 30 minutes.",
        help_zh="超过此时长的录音只保留原文件，不自动转写。默认 30 分钟。",
    ),
    SettingSpec(
        key="voice.audio_attachment_mode", path=("voice", "audio_attachment_mode"),
        group="Voice", label="Uploaded audio attachment handling", label_zh="上传音频附件处理方式", widget="enum",
        apply=APPLY_LIVE, default="auto",
        choices=lambda: ["auto", "transcribe", "native", "path_only"],
        choice_labels={
            "auto": ("Auto", "自动"),
            "transcribe": ("Transcribe to text", "转写为文字"),
            "native": ("Native audio when supported", "优先原生音频"),
            "path_only": ("Keep file path only", "仅保留文件路径"),
        },
        help="How uploaded audio files (MP3, WAV, M4A, OGG, FLAC) are supplied to the model. "
             "`path_only` stores files without automatic transcription or inline audio delivery.",
        help_zh="控制用户主动上传的音频文件（MP3、WAV、M4A、OGG、FLAC）如何提供给模型。"
                "仅保留文件路径：只落盘保存，不自动转写也不内联发送音频。",
    ),
    SettingSpec(
        key="tts.provider", path=("tts", "provider"),
        group="Voice", label="Text-to-speech engine", label_zh="文字转语音服务", widget="enum",
        apply=APPLY_LIVE, default="none",
        choices=lambda: ["none", "openai", "elevenlabs"],
        choice_labels={"none": ("None", "无"), "openai": ("OpenAI", "OpenAI"), "elevenlabs": ("ElevenLabs", "ElevenLabs")},
        help="Reads answers aloud. `none` uses the voices of the operating system in the App and the browser; "
             "any other engine also speaks each reply of the terminal's plain chat. `openai` and `elevenlabs` "
             "need a key and receive the text.",
        help_zh="朗读回答。`none` 在 App 和浏览器里使用操作系统的语音；选择其他服务后，终端的纯文本聊天也会读出每条回复。"
                "`openai` 和 `elevenlabs` 需要 API key 并会收到文字。",
    ),
    SettingSpec(
        key="tts.voice", path=("tts", "voice"),
        group="Voice", label="Text-to-speech voice", label_zh="朗读语音", widget="text",
        apply=APPLY_LIVE, default="",
        help="The engine's voice name or id. Empty uses the engine's default: alloy (OpenAI) or Rachel "
             "(ElevenLabs). The system voices of the App and the browser are chosen in Settings > Voice, per device.",
        help_zh="该服务的语音名称或 ID。留空使用默认语音：alloy（OpenAI）、Rachel（ElevenLabs）。"
                "App 和浏览器的系统语音在 设置 > 语音 里按设备选择。",
    ),
    SettingSpec(
        key="backup.automatic", path=("backup", "automatic"),
        group="Backup", label="Automatic backup", label_zh="自动备份", widget="enum",
        apply=APPLY_LIVE, default="weekly",
        choices=lambda: ["off", "daily", "weekly"],
        choice_labels={"off": ("Off", "关闭"), "daily": ("Daily", "每天"), "weekly": ("Weekly", "每周")},
        help="Makes a backup without keys or sign-ins when no task is running, and keeps the newest two automatic ones.",
        help_zh="在没有任务运行时自动创建一份不含密钥和登录信息的备份，只保留最新的两份自动备份。",
    ),
    SettingSpec(
        key="knowledge.automatic_update", path=("knowledge", "automatic_update"),
        group="Knowledge", label="Update collections when they are searched", label_zh="搜索时更新知识库", widget="toggle",
        apply=APPLY_LIVE, default=True,
        help="A conversation that searches a knowledge collection has its files looked at again when the last look is "
             "older than ten minutes, and its web pages fetched again once a day. Off: only the update on the Knowledge "
             "page and openprogram knowledge update read them again.",
        help_zh="对话搜索知识库时，若距上次检查已超过十分钟，会重新检查其中的文件，网页每天重新抓取一次。关闭后，只有知识库页面上的更新和 "
                "openprogram knowledge update 会重新读取。",
    ),
    SettingSpec(
        key="storage.warn_free_gb", path=("storage", "warn_free_gb"),
        group="Storage", label="Warn when less than this is free (GB)", label_zh="可用空间低于此值时提醒（GB）",
        widget="number", apply=APPLY_LIVE, default=2, minimum=0,
        validate=_validate_nonnegative_number,
        help="OpenProgram says when the disk that holds its data has less free space than this. 0 turns the "
             "warning off. With less than 50 MB free no message is sent, because the reply might not fit any more.",
        help_zh="存放 OpenProgram 数据的磁盘可用空间低于此值时会提醒。0 表示不提醒。可用空间不足 50 MB 时不会发送消息，"
                "因为回复可能已经存不下。",
    ),
    SettingSpec(
        key="documents.glossary", path=("documents", "glossary"),
        group="Documents", label="Glossary for translations", label_zh="翻译术语表", widget="text",
        apply=APPLY_LIVE, default="",
        help="Terms with a fixed translation, used whenever a document is translated: one `term = translation` on each line, "
             "or several with semicolons between them. A term is used for the texts that have it.",
        help_zh="翻译文档时固定使用的译法：每行一条 `术语 = 译文`，也可以用分号隔开。只用于包含该术语的文字。",
    ),
    SettingSpec(
        key="documents.language", path=("documents", "language"),
        group="Documents", label="Translate documents into", label_zh="文档翻译的目标语言", widget="text",
        apply=APPLY_LIVE, default="",
        help="The language that is offered when a document is translated, such as `German` or `zh-CN`. Empty: the language "
             "of the interface. The one chosen last is kept here.",
        help_zh="翻译文档时默认选中的语言，例如 `德语` 或 `zh-CN`。留空时为界面语言。上次选择的语言会保存在这里。",
    ),
    SettingSpec(
        key="live_control.vision_model", path=("live_control", "vision_model"),
        group="Voice", label="Live Control target location", label_zh="实时控制目标定位", widget="text",
        apply=APPLY_LIVE, default="auto",
        validate=lambda v: None if v in ("auto", "local") else _validate_model_ref(v),
        help="After local matching, locate graphics in one image with the working model (auto), "
             "an image model (provider/model), or local matching alone (local). Applies to the next session.",
        help_zh="本机匹配后，可用任务模型（auto）或指定图像模型（provider/model）定位单张画面中的目标。"
                "local 表示只在本机匹配。下次实时控制开始时生效。",
    ),
    SettingSpec(
        key="live_control.voice_model", path=("live_control", "voice_model"),
        group="Voice", label="Live Control voice model", widget="enum",
        label_zh="实时控制语音模型",
        apply=APPLY_LIVE, default="auto",
        choices=lambda: ["auto", "openai/gpt-realtime-2.1", "google/gemini-live-1", "cascaded"],
        choice_labels={
            "auto": ("Auto (prefer OpenAI Realtime)", "自动（优先 OpenAI 实时语音）"),
            "openai/gpt-realtime-2.1": ("OpenAI Realtime (gpt-realtime-2.1)", "OpenAI 实时语音 (gpt-realtime-2.1)"),
            "google/gemini-live-1": ("Google Gemini Live (Unverified)", "Google Gemini 实时语音（未验证）"),
            "cascaded": ("Turn-by-turn transcription", "逐句转写"),
        },
        help="Voice model for the Live Control bar. `auto` selects `openai/gpt-realtime-2.1` when an OpenAI API key "
             "is configured, otherwise falls back to turn-by-turn transcription (`google/gemini-live-1` is currently "
             "unverified and not selected by default unless verified or explicitly chosen). Note: on Google's free "
             "tier, audio and screen frames sent to Gemini may be used by Google to improve its products. `cascaded` "
             "always uses turn-by-turn transcription.",
        help_zh="实时控制悬浮条使用的语音模型。`auto` 在配置了 OpenAI API 密钥时优先选择 "
                "`openai/gpt-realtime-2.1`，否则回退到逐句转写（`google/gemini-live-1` 目前未验证，不会作为默认选项，可手动选择）。"
                "注意：使用 Google 免费额度时，发送给 Gemini 的音频与屏幕画面可能会被 Google 用于改进产品；"
                "`cascaded` 始终使用逐句转写。",
    ),
    SettingSpec(
        key="computer_use.refused_apps", path=("computer_use", "refused_apps"),
        group="Computer use", label="Refused apps", widget="json",
        apply=APPLY_LIVE, default=[],
        validate=lambda v: (None if isinstance(v, list) and all(isinstance(x, str) for x in v)
                            else tr("must be a JSON list of app names or bundle ids", "必须是由 App 名称或 bundle ID 组成的 JSON 列表")),
        help="Applications computer_use refuses to read or operate, as a JSON list of names or bundle ids. "
             "On Windows a name is the program's (chrome) or the one in the Start menu (Google Chrome), and an "
             "id is the application id list_apps shows. Empty by default. For example com.bitwarden.desktop.",
        label_zh="拒绝操作的应用",
        help_zh="computer_use 拒绝读取和操作的应用，写成名称或 bundle id 的 JSON 列表。Windows 上名称是程序名（chrome）或开始菜单里的名称（Google Chrome），id 是 list_apps 显示的应用 id。默认为空，例如 com.bitwarden.desktop。",
    ),
    SettingSpec(
        key="computer_use.whole_screen", path=("computer_use", "whole_screen"),
        group="Computer use", label="Whole screen", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="When on, computer_use also offers type=\"screen\": a whole display of this computer, "
             "operated with your real pointer and keyboard. It works on macOS, Windows 10 version 2004 and "
             "later, and Linux under X11. Off by default: the agent operates one application at a time.",
        label_zh="整个屏幕",
        help_zh="开启后，computer_use 还提供 type=\"screen\"：用你真实的指针和键盘操作这台电脑的整个显示器。支持 macOS、Windows 10 2004 及以上，以及 X11 下的 Linux。默认关闭：Agent 一次只操作一个应用。",
    ),
    SettingSpec(
        key="computer_use.locked_use", path=("computer_use", "locked_use"),
        group="Computer use", label="Work while the screen is locked", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="When on (macOS), a computer_use turn you attend, such as one you start from your phone, unlocks "
             "the locked Mac to operate its applications: every display shows that OpenProgram is using it, any "
             "key or pointer touch locks it again, and it locks when the turn ends. Scheduled runs never unlock "
             "it. Turning it on installs an unlock plug-in and asks for an administrator's password; off removes "
             "it. Off by default.",
        label_zh="锁屏时继续工作",
        help_zh="开启后（macOS），由你参与的 computer_use 回合（例如从手机发起的）会解锁已锁屏的 Mac 来操作应用：所有显示器都会显示 OpenProgram 正在使用，碰一下键盘或指针就会重新锁定，回合结束时也会锁定。定时任务不会解锁。开启时会安装解锁插件并要求管理员密码；关闭会移除它。默认关闭。",
    ),
    SettingSpec(
        key="computer_use.paired_devices", path=("computer_use", "paired_devices"),
        group="Computer use", label="Let paired devices operate this computer", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="When on, a computer paired with this one can send computer_use calls here: they run on this "
             "computer, under its own settings, permissions and rules (its whole screen stays off unless turned "
             "on here). Off by default.",
        label_zh="允许已配对的设备操作这台电脑",
        help_zh="开启后，与这台电脑配对的电脑可以把 computer_use 调用发到这里：它们在这台电脑上按本机的设置、权限和规则运行（整个屏幕仍须在这里单独开启）。默认关闭。",
    ),
    SettingSpec(
        key="computer_use.allow_any_app", path=("computer_use", "allow_any_app"),
        group="Computer use", label="Allow operating any application", widget="toggle",
        apply=APPLY_LIVE, default=True,
        help="When on, computer_use operates local desktop applications without asking per application. "
             "Password fields, system authentication windows, OpenProgram's own windows, browsers, "
             "and apps in refused_apps remain protected or still ask. On by default.",
        label_zh="允许操作任何应用",
        help_zh="开启后，computer_use 操作本机桌面应用时不再逐个询问。密码框、系统认证窗口、OpenProgram 自己的窗口、浏览器和拒绝列表里的应用仍受保护或仍会询问。默认开启。",
    ),
    SettingSpec(
        key="computer_use.ask_on_sensitive_pages", path=("computer_use", "ask_on_sensitive_pages"),
        group="Computer use", label="Ask on sign-in and payment pages", widget="toggle",
        label_zh="登录页和付款页先询问",
        apply=APPLY_LIVE, default=False,
        help="When on, computer_use asks before it opens, reads or acts on a sign-in or payment page in the "
             "built-in browser or your own browser, in every permission mode. A page counts by its address "
             "(/login, /checkout, accounts.google.com, paypal.com) and, in the built-in browser, by a visible "
             "password or card field. A website set to Allow is not asked about. Off by default.",
        help_zh="打开后，computer_use 在内置浏览器或你自己的浏览器里打开、读取或操作登录页、付款页之前先询问，"
                "在每种权限模式下都是如此。按地址判断（/login、/checkout、accounts.google.com、paypal.com），"
                "内置浏览器里还看页面上可见的密码框或银行卡输入框。设为“允许”的网站不询问。默认关闭。",
    ),
    SettingSpec(
        key="computer_use.chrome_extension_token", path=("computer_use", "chrome_extension_token"),
        group="Computer use", label="Playwright Extension token", widget="text",
        apply=APPLY_LIVE, default="", secret=True,
        help="The token shown by the Playwright Extension in your Chromium browser (Chrome, Edge, Brave, Vivaldi, "
             "Opera, Arc or Chromium). With it, computer_use with that browser as app (app=\"chrome\", "
             "app=\"brave\", ...) connects to it without asking which tab to share; empty asks each time. Each "
             "browser's extension shows its own token. Safari and Firefox need no token.",
        label_zh="Playwright 扩展令牌",
        help_zh="Chromium 类浏览器（Chrome、Edge、Brave、Vivaldi、Opera、Arc 或 Chromium）里的 Playwright 扩展显示的令牌。填写后，以该浏览器为应用（app=\"chrome\"、app=\"brave\" 等）的 computer_use 连接时不再询问共享哪个标签页；留空则每次询问。每个浏览器的扩展显示各自的令牌。Safari 和 Firefox 不需要。",
    ),
    SettingSpec(
        key="computer_use.delivery_mode", path=("computer_use", "delivery_mode"),
        group="Computer use", label="Input delivery mode", widget="enum",
        apply=APPLY_LIVE, default="background",
        choices=lambda: ["background", "foreground_when_needed"],
        help="How computer_use sends keyboard input on macOS. `background` (default) never activates the "
             "target application. `foreground_when_needed` briefly brings a window forward for a single "
             "keyboard step only when macOS drops background keys (a window on another Space or an open "
             "system file dialog), then restores the previous front application and window order.",
        label_zh="键盘输入方式",
        help_zh="computer_use 在 macOS 上如何发送键盘输入。后台（默认）从不激活目标应用。必要时切到前台：只有当 macOS 丢弃后台按键时（窗口在另一个空间，或打开了系统文件对话框），才为单个键盘步骤短暂把窗口移到前面，然后恢复原来的前台应用和窗口顺序。",
        choice_labels={
            "background": ("In the background", "后台"),
            "foreground_when_needed": ("In front when needed", "必要时切到前台"),
        },
    ),
    SettingSpec(
        key="live_control.mode", path=("live_control", "mode"),
        group="Computer use", label="Live Control default mode", widget="enum",
        apply=APPLY_LIVE, default="background",
        choices=lambda: ["background", "dry-run"],
        help="Default mode when opening Live Control: `background` operates the target window without moving "
             "your pointer or taking focus (on Windows, a program that takes only real input comes forward for a "
             "moment while you use neither the mouse nor the keyboard); `dry-run` (Guide) only highlights targets on "
             "screen without clicking. Drive mode is never remembered and always requires consent per session.",
        label_zh="实时控制默认模式",
        help_zh="打开实时控制时的默认模式。后台：操作目标窗口，不移动你的指针，也不抢占焦点；在 Windows 上，只接受真实输入的程序会在你没有使用鼠标和键盘时短暂切换到前台。引导：只在屏幕上高亮目标，不点击。接管模式不会被记住，每次都需要同意。",
        choice_labels={
            "background": ("In the background", "后台"),
            "dry-run": ("Guide", "引导"),
        },
    ),
    SettingSpec(
        key="search.default_provider", path=("search", "default_provider"),
        group="Search", label="Default web-search provider", widget="enum",
        apply=APPLY_LIVE, default="auto", choices=_search_choices,
        help="`auto` picks the highest-priority configured provider.",
        label_zh="默认网页搜索服务",
        help_zh="自动：选择已配置服务中优先级最高的。",
        choice_labels={
            "auto": ("Auto", "自动"),
        },
    ),
    SettingSpec(
        key="memory.backend", path=("memory", "backend"), group="Memory",
        label="Memory backend", widget="enum", apply=APPLY_NEXT_START,
        default="local", choices=lambda: ["local", "none"],
        help="`local` = on-disk memory tool; `none` = disabled.",
        label_zh="记忆存储",
        help_zh="本地：保存在磁盘上的记忆工具；无：关闭记忆。",
        choice_labels={
            "local": ("Local", "本地"),
            "none": ("None", "无"),
        },
    ),
    SettingSpec(
        key="memory.writer.model", path=("memory", "writer", "model"),
        group="Memory", label="Memory writer model", widget="text",
        apply=APPLY_LIVE, default="",
        help="Empty writes each conversation on the model it chatted with, "
             "and organizes on the last used model, then the default "
             "Agent's. Set provider/model to use one model for all "
             "background memory writing and organizing.",
        label_zh="记忆写入模型",
        help_zh="留空：每段对话用它自己聊天的模型写入，整理时用最近使用的模型，再否则用默认 Agent 的模型。填写 provider/model 则所有后台写入和整理都用这一个模型。",
    ),
    SettingSpec(
        key="memory.writer.extract_model",
        path=("memory", "writer", "extract_model"),
        group="Memory", label="Extraction model", widget="text",
        apply=APPLY_LIVE, default="",
        help="Optional lightweight provider/model used only for Phase-1 fact "
             "extraction before writing. Empty reuses the writer model.",
        label_zh="事实提取模型",
        help_zh="可选：仅用于第一阶段事实提取的轻量模型（provider/model），可大幅降低后台写入成本。留空则复用写入模型。",
    ),
    SettingSpec(
        key="memory.writer.enabled", path=("memory", "writer", "enabled"),
        group="Memory", label="Automatic writing", widget="toggle",
        apply=APPLY_LIVE, default=True,
        help="Turn completed conversations into Topic records in the background.",
        label_zh="自动写入",
        help_zh="在后台把已完成的对话整理为主题记录。",
    ),
    SettingSpec(
        key="memory.writer.verify", path=("memory", "writer", "verify"),
        group="Memory", label="Verify after writing", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="After a background write, ask a question about one fact it "
             "recorded, search Memory for the answer, and repair the Topics "
             "when the answer cannot be found. Costs several extra model "
             "calls per write.",
        label_zh="写入后校验",
        help_zh="后台写入后，就写下的一条内容提一个问题并在记忆里检索，找不到答案时修复主题。每次写入会多几次模型调用。",
    ),
    SettingSpec(
        key="memory.writer.trigger_tokens",
        path=("memory", "writer", "trigger_tokens"),
        group="Memory", label="Write frequency", widget="number",
        apply=APPLY_LIVE, default=16_000,
        validate=_validate_memory_writer_trigger,
        help="Conversation tokens accumulated before a background write.",
        label_zh="写入频率",
        help_zh="累计多少 token 的对话后进行一次后台写入。",
    ),
    SettingSpec(
        key="memory.writer.trigger", path=("memory", "writer", "trigger"),
        group="Memory", label="Write trigger", widget="enum",
        label_zh="写入时机",
        apply=APPLY_LIVE, default="auto",
        choices=lambda: ["auto", "compaction", "tokens"],
        help_zh="进行中的对话何时写入记忆。auto（默认）：上下文压缩、累积一定轮次或达到写入频率时及时写入；"
                "compaction：等到对话上下文被压缩时再写；tokens：每积累到“写入频率”的量就写一次。"
                "无论哪种，对话闲置超过“闲置多久后写入”也会写（自动跳过单轮寒暄）。",
        help="When a conversation in progress is written. auto (default) writes "
             "on compaction, after enough substantive turns gather, or when "
             "Write frequency tokens accumulate; compaction waits until context "
             "compaction; tokens writes each time Write frequency gathers. A "
             "conversation left idle is written after the idle delay either way "
             "(skipping trivial one-turn greetings).",
        choice_labels={
            "auto": ("Automatic (prompt capture)", "自动（及时捕获）"),
            "compaction": ("When the context is compacted", "上下文压缩时"),
            "tokens": ("By the amount of conversation", "按对话量"),
        },
    ),
    SettingSpec(
        key="memory.writer.trigger_turns",
        path=("memory", "writer", "trigger_turns"),
        group="Memory", label="Turns before live write", widget="number",
        label_zh="自动写入轮次阈值",
        apply=APPLY_LIVE, default=12,
        validate=_validate_memory_trigger_turns,
        help="Unwritten conversation turns (user and assistant messages) before "
             "auto mode flushes an uncompacted conversation. Default 12 (about 6 "
             "exchanges); 0 disables the turn-count trigger.",
        help_zh="自动模式下，未压缩对话积累多少条未写入消息（用户与助手回复合计）后及时写入记忆。"
                "默认 12（约 6 轮问答）；设为 0 关闭按轮次触发。",
    ),
    SettingSpec(
        key="memory.writer.idle_minutes",
        path=("memory", "writer", "idle_minutes"),
        group="Memory", label="Idle delay before writing", widget="number",
        label_zh="闲置多久后写入",
        help_zh="对话无人操作多少分钟后，把还没写入记忆的部分写进去（默认 20 分钟）。",
        apply=APPLY_LIVE, default=20,
        validate=_validate_memory_idle_minutes,
        help="Minutes a conversation stays untouched before what it still "
             "owes Memory is written (default 20).",
    ),
    SettingSpec(
        key="memory.writer.imported_sessions",
        path=("memory", "writer", "imported_sessions"),
        group="Memory", label="Write imported conversations", widget="toggle",
        label_zh="写入导入的对话",
        help_zh="是否把从其他工具（Claude Code、Codex、Cursor 等）导入的对话内容也写入记忆。"
                "关闭时只写在 OpenProgram 里说的话；导入的对话仍可作为对话阅读和搜索。",
        apply=APPLY_LIVE, default=False,
        help="Also write the turns imported from other tools' histories "
             "(Claude Code, Codex, Cursor and others). Off, only what was "
             "said in OpenProgram is written; imported conversations stay "
             "readable and searchable as conversations.",
    ),
    SettingSpec(
        key="memory.organize.daily_tokens",
        path=("memory", "organize", "daily_tokens"),
        group="Memory", label="Daily organizing cap", widget="number",
        apply=APPLY_LIVE, default=300_000,
        validate=_validate_memory_daily_tokens,
        help="Tokens each memory (personal, each project's, each Agent's) "
             "may spend organizing per day. Once one reaches it, its "
             "organizing waits for the next day and resumes where it "
             "stopped; writing is not limited. 0 turns the cap off.",
        label_zh="每日整理上限",
        help_zh="每份记忆（个人、每个项目、每个 Agent）每天整理时最多使用的 token 数。达到后等到第二天从停下的地方继续；写入不受限制。0 表示不设上限。",
    ),
    SettingSpec(
        key="memory.retrieval.method",
        path=("memory", "retrieval", "method"),
        group="Memory", label="Recall method", widget="enum",
        apply=APPLY_LIVE, default="auto",
        choices=lambda: ["auto", "agent", "bm25", "embedding", "hybrid"],
        help="Retrieval used for automatic recall and Memory search. `auto` "
             "activates hybrid BM25 + local embeddings whenever embeddings "
             "are installed locally, and falls back cleanly to BM25 + CJK "
             "tokenization otherwise.",
        label_zh="检索方法",
        help_zh="自动检索和记忆搜索使用的方法。`auto` 在本机已安装嵌入模型时自动启用混合检索，"
                "未安装或离线时回退到关键词（BM25 + 中日韩分词）。",
        choice_labels={
            "auto": ("Auto (hybrid when available)", "自动（可用时混合检索）"),
            "agent": ("Agent, on demand", "Agent 按需查看"),
            "bm25": ("Keywords (BM25)", "关键词（BM25）"),
            "embedding": ("Meaning (embeddings)", "语义（向量）"),
            "hybrid": ("Hybrid", "混合"),
        },
    ),
    SettingSpec(
        key="memory.retrieval.embedding_model",
        path=("memory", "retrieval", "embedding_model"),
        group="Memory", label="Embedding model", widget="text",
        apply=APPLY_LIVE, default="",
        help="Optional local ONNX embedding model preset (`multilingual-e5-small`, "
             "`bge-small-zh`, `paraphrase-multilingual-minilm`), Hugging Face repo "
             "ID, or local ONNX directory path. Empty uses the default encoder.",
        label_zh="嵌入模型",
        help_zh="可选的本机 ONNX 嵌入模型预设（`multilingual-e5-small`、`bge-small-zh`、"
                "`paraphrase-multilingual-minilm`）、Hugging Face 仓库 ID 或本机 ONNX 目录路径。"
                "留空使用默认编码器。",
    ),
    SettingSpec(
        key="memory.retrieval.hybrid.weighting",
        path=("memory", "retrieval", "hybrid", "weighting"),
        group="Memory", label="Hybrid weighting", widget="enum",
        apply=APPLY_LIVE, default="auto",
        choices=lambda: ["auto", "keyword", "balanced", "semantic"],
        help="How hybrid recall weighs keywords against meaning. `auto` "
             "favours keywords for queries with a date, a quoted phrase or "
             "a name, and balances them otherwise.",
        label_zh="混合权重",
        help_zh="混合检索中关键词与语义的比重。自动：查询含日期、引号短语或人名时偏向关键词，其他情况均衡。",
        choice_labels={
            "auto": ("Auto", "自动"),
            "keyword": ("Keywords first", "关键词优先"),
            "balanced": ("Balanced", "均衡"),
            "semantic": ("Meaning first", "语义优先"),
        },
    ),
    SettingSpec(
        key="memory.retrieval.hybrid.file_boost",
        path=("memory", "retrieval", "hybrid", "file_boost"),
        group="Memory", label="Favour well-matched Topics", widget="toggle",
        apply=APPLY_LIVE, default=True,
        help="In hybrid recall, raise the best paragraph of a Topic that "
             "several matches come from.",
        label_zh="同主题加权",
        help_zh="混合检索时，多条匹配来自同一主题时，提高其中最佳段落的排名。",
    ),
    SettingSpec(
        key="memory.retrieval.top_k",
        path=("memory", "retrieval", "top_k"),
        group="Memory", label="Recall depth", widget="number",
        apply=APPLY_LIVE, default=5, validate=_validate_memory_top_k,
        help="Maximum matching records added automatically to a turn.",
        label_zh="检索数量",
        help_zh="每个回合自动加入的最大匹配记录数。",
    ),
    SettingSpec(
        key="memory.layers.project", path=("memory", "layers", "project"),
        group="Memory", label="Project memory", widget="toggle",
        apply=APPLY_LIVE, default=True,
        help="A conversation in a project also reads that project's own "
             "Memory, kept in ~/.openprogram/projects/<project>/memory.",
        label_zh="项目记忆",
        help_zh="项目中的对话同时读取该项目自己的记忆，存放在 ~/.openprogram/projects/<project>/memory。",
    ),
    SettingSpec(
        key="memory.layers.project_writes",
        path=("memory", "layers", "project_writes"),
        group="Memory", label="Write to project memory", widget="toggle",
        apply=APPLY_LIVE, default=True,
        help="With Project memory on, write what a project's conversations "
             "record into that project's Memory instead of the personal one.",
        label_zh="写入项目记忆",
        help_zh="项目记忆开启时，把项目对话要记下的内容写入该项目的记忆，而不是个人记忆。",
    ),
    SettingSpec(
        key="memory.core.inject", path=("memory", "core", "inject"),
        group="Memory", label="Core Memory in every chat", widget="toggle",
        apply=APPLY_LIVE, default=True,
        help="Inject the compact Core view into each system prompt.",
        label_zh="每次对话注入核心记忆",
        help_zh="把精简的核心视图加入每次的系统提示词。",
    ),
    SettingSpec(
        key="memory.core.max_tokens", path=("memory", "core", "max_tokens"),
        group="Memory", label="Core Memory token budget", widget="number",
        apply=APPLY_LIVE, default=2_000,
        validate=_validate_memory_core_max_tokens,
        help="Maximum stripped tokens rendered from topics/core.md into "
             "MEMORY.md (default 2000). Footnotes do not count toward this budget.",
        label_zh="核心记忆 Token 预算",
        help_zh="从 topics/core.md 渲染进 MEMORY.md 的正文 Token 上限（默认 2000），来源脚注不计入预算。",
    ),
    SettingSpec(
        key="memory.recent.limit", path=("memory", "recent", "limit"),
        group="Memory", label="Recent view size", widget="number",
        apply=APPLY_LIVE, default=50,
        validate=_validate_memory_recent_limit,
        help="Latest records retained in the Recent derived view.",
        label_zh="近期记忆条数",
        help_zh="近期视图保留的最新记录数量。",
    ),
    SettingSpec(
        key="record_replay.mode", path=("record_replay", "mode"),
        group="Recordings", label="Provider record/replay mode", widget="enum",
        apply=APPLY_NEXT_START, default="off",
        choices=lambda: ["off", "record", "replay"],
        help="Record or strictly replay all LLM provider calls on the next process start.",
        label_zh="模型调用录制与回放",
        help_zh="下次进程启动后，录制所有模型调用，或严格按录制回放。",
        choice_labels={
            "off": ("Off", "关闭"),
            "record": ("Record", "录制"),
            "replay": ("Replay", "回放"),
        },
    ),
    SettingSpec(
        key="record_replay.file", path=("record_replay", "file"),
        group="Recordings", label="Provider recording selector", widget="text",
        apply=APPLY_NEXT_START, default="",
        help="Managed recording ID or an explicit replay file path; record mode accepts IDs only.",
        label_zh="使用的录制",
        help_zh="受管理的录制 ID，或明确的回放文件路径；录制时只接受 ID。",
    ),
    SettingSpec(
        key="model_fallback.mode", path=("model_fallback", "mode"),
        group="Models", label="Fallback models", widget="enum",
        apply=APPLY_LIVE, default="off",
        choices=lambda: ["off", "same-provider", "list"],
        help="When a reply fails before any text arrives because the model is "
             "rate limited, overloaded, down or unreachable, try another model. "
             "`same-provider` tries up to two other enabled models of the same "
             "provider; `list` tries the Fallback model list in order. `off` "
             "shows the error instead.",
        label_zh="备用模型",
        help_zh="模型限流、过载、宕机或连不上，导致回复在出现任何文字之前就失败时，改用另一个模型。`same-provider` 最多再试同一服务商的两个已启用模型；`list` 按备用模型列表依次尝试；`off` 直接显示错误。",
        choice_labels={
            "off": ("Off", "关闭"),
            "same-provider": ("Same provider", "同一服务商"),
            "list": ("Fallback model list", "备用模型列表"),
        },
    ),
    SettingSpec(
        key="model_fallback.models", path=("model_fallback", "models"),
        group="Models", label="Fallback model list", widget="json",
        apply=APPLY_LIVE, default=[],
        validate=_validate_fallback_models,
        help='Used when Fallback models is `list`: "provider/model" ids tried '
             'in order, for example ["anthropic/claude-sonnet-5-5"].',
        label_zh="备用模型列表",
        help_zh="备用模型设为 `list` 时使用：按顺序尝试的 \"provider/model\" id，例如 [\"anthropic/claude-sonnet-5-5\"]。",
    ),
    SettingSpec(
        key="auto_model.exclude", path=("auto_model", "exclude"),
        group="Models", label="Models Auto does not use", widget="json",
        apply=APPLY_LIVE, default=[],
        validate=_validate_fallback_models,
        help="Auto picks one of your enabled models for each message. The \"provider/model\" ids "
             "here are left out; a model you enable later may be used. "
             "`openprogram models auto` lists each model with its class.",
        label_zh="自动不使用的模型",
        help_zh="“自动”为每条消息从已启用的模型里选一个。这里列出的 \"provider/model\" id 不参与选择；"
                "以后启用的模型默认可以使用。`openprogram models auto` 列出每个模型和它的等级。",
    ),
    SettingSpec(
        key="compare.tools", path=("compare", "tools"),
        group="Models", label="Tools when comparing models", widget="enum",
        apply=APPLY_LIVE, default="none", choices=lambda: ["none", "read_only"],
        choice_labels={"none": ("Off", "关闭"), "read_only": ("Read only", "只读")},
        help="What the models may use when one message goes to several of them (/compare). Off: they only "
             "answer. Read only: they may also read files and the web. Tools that change something are never "
             "offered there, because every model would make the same change.",
        label_zh="比较模型时的工具",
        help_zh="一条消息发给多个模型（/compare）时，这些模型可以使用什么。关闭：只回答。只读：还可以读取文件和网页。"
                "会改动内容的工具在比较时始终不提供，因为每个模型都会做同样的改动。",
    ),
    SettingSpec(
        key="compare.models", path=("compare", "models"),
        group="Models", label="Models compared last", widget="json",
        apply=APPLY_LIVE, default=[],
        validate=_validate_compared_models,
        help="The models offered first the next time you compare, each with its thinking effort, for example "
             '[{"model": "anthropic/claude-sonnet-5-5", "effort": "high"}]. Set by each comparison; empty: the '
             "conversation's model and one of another provider.",
        label_zh="上次比较的模型",
        help_zh="下次比较时先列出的模型和各自的思考强度，例如 "
                '[{"model": "anthropic/claude-sonnet-5-5", "effort": "high"}]。每次比较后自动更新；'
                "为空时先列出对话当前的模型和另一家服务商的一个模型。",
    ),
    SettingSpec(
        key="research.review_plan", path=("research", "review_plan"),
        group="Research", label="Show the plan before researching", widget="toggle", apply=APPLY_LIVE, default=True,
        help="/research shows its plan, which you can change, and waits until you start it. Off: it begins at "
             "once; /research --now does that for one research.",
        label_zh="研究前先显示计划",
        help_zh="/research 先显示计划，你可以修改，由你开始后才进行研究。关闭后立即开始；只想让某一次立即开始时用 /research --now。",
    ),
    SettingSpec(
        key="research.ask_first", path=("research", "ask_first"),
        group="Research", label="Ask back before planning", widget="toggle", apply=APPLY_LIVE, default=True,
        help="When the answer would change what is researched, the agent asks up to three questions before it writes the plan.",
        label_zh="制定计划前可以提问",
        help_zh="如果回答会影响研究内容，Agent 在写计划之前最多问三个问题。",
    ),
    SettingSpec(
        key="research.max_minutes", path=("research", "max_minutes"),
        group="Research", label="Time limit (minutes)", widget="number", apply=APPLY_LIVE, default=30, minimum=0,
        validate=_validate_nonnegative_number,
        help="How long a research may search and read. Then the report is written from what was read. 0 means no limit. "
             "Each research can have its own limits.",
        label_zh="时间上限（分钟）",
        help_zh="一次研究可以搜索和阅读多久。到时间后根据已阅读的内容写报告。0 表示不限。每次研究可以单独设置上限。",
    ),
    SettingSpec(
        key="research.max_cost_usd", path=("research", "max_cost_usd"),
        group="Research", label="Cost limit (USD)", widget="number", apply=APPLY_LIVE, default=5, minimum=0,
        validate=_validate_nonnegative_number,
        help="What the models of a research may cost you before the report is written. The report itself comes on "
             "top. Calls a subscription covers and models without a known price do not count. 0 means no limit.",
        label_zh="费用上限（美元）",
        help_zh="一次研究的模型实际花费达到此值后开始写报告，写报告本身的费用另计。订阅覆盖的调用和没有价格信息的模型不计入。0 表示不限。",
    ),
    SettingSpec(
        key="research.max_sources", path=("research", "max_sources"),
        group="Research", label="Sources at most", widget="number", apply=APPLY_LIVE, default=60, minimum=0,
        validate=_validate_nonnegative_number,
        help="How many pages and files a research reads at most before the report is written. 0 means no limit.",
        label_zh="来源数量上限",
        help_zh="一次研究最多阅读多少个网页和文件，然后开始写报告。0 表示不限。",
    ),
    SettingSpec(
        key="limits.auto_continue", path=("limits", "auto_continue"),
        group="Models", label="Continue after a usage limit resets", widget="toggle",
        apply=APPLY_LIVE, default=True,
        help="On by default. When a plan or rate limit ends a reply and says when it resets, "
             "the conversation continues by itself then, at most three times in a row, also "
             "after a restart. Holds for OpenProgram's own models and for Claude Code, Codex "
             "and the other agents that run in it. A scheduled task's run starts again then. "
             "The reply's card shows the time and cancels it.",
        label_zh="用量限制重置后继续",
        help_zh="默认开启。套餐用量或速率限制中断了回复、并且给出重置时间时，对话到时间后自动继续，连续最多三次，重启后仍然有效。对 OpenProgram 自己的模型和在其中运行的 Claude Code、Codex 等 Agent 都有效。定时任务的那一次运行也会重新开始。回复的卡片会显示时间，也可以在那里取消。",
    ),
    SettingSpec(
        key="context.auto_compact_percent", path=("context", "auto_compact_percent"),
        group="Models", label="Summarize long conversations at (% full)", widget="number",
        apply=APPLY_LIVE, default=80, minimum=50,
        validate=_validate_auto_compact_percent,
        help="When a conversation fills this much of what the model can hold, "
             "its older messages are replaced by a short summary so it can "
             "keep going. Lower: each message uses fewer tokens, but the model "
             "loses details sooner. Higher: the model remembers more, but each "
             "message uses more tokens. Most people can leave this at 80.",
        label_zh="对话占满多少时自动摘要（%）",
        help_zh="对话占到模型能容纳内容的这个比例时，较早的消息会换成一段简短摘要，让对话能继续下去。调低：每条消息用的 token 更少，但模型更早丢失细节。调高：模型记得更多，但每条消息用的 token 更多。大多数人保持 80 即可。",
    ),
    SettingSpec(
        key="context.auto_compact_token_limit", path=("context", "auto_compact_token_limit"),
        group="Models", label="Summarize long conversations no later than (tokens)", widget="number",
        apply=APPLY_LIVE, default=AUTO_COMPACT_TOKEN_LIMIT, minimum=0,
        validate=_validate_auto_compact_token_limit,
        default_from=_default_auto_compact_token_limit,
        help="For models that can hold very long conversations, such as one million tokens: "
             "the summary is made at this many tokens even when the percentage above is not "
             "reached, because every message sends the whole conversation again. Models with "
             "smaller windows follow the percentage alone. 0 turns the limit off. Once you set "
             "the percentage yourself, it is used alone until you set a limit here too.",
        label_zh="对话最迟到多少 token 时自动摘要",
        help_zh="用于能容纳很长对话的模型，例如一百万 token：即使还没达到上面的比例，对话到这个 token 数时也会摘要，因为每条消息都会重新发送整个对话。窗口较小的模型只按比例。填 0 关闭这个上限。你自己设置过比例后，只按你的比例，除非你在这里也设置上限。",
    ),
    SettingSpec(
        key="context.compaction_mode", path=("context", "compaction_mode"),
        group="Models", label="Context compaction mode", widget="enum",
        apply=APPLY_LIVE, default=DEFAULT_COMPACTION_MODE,
        choices=lambda: list(COMPACTION_MODES),
        coerce=_coerce_compaction_mode,
        help="How long conversations compact older turns. `clm_epoch` (default) uses prefix-safe "
             "model-authored epoch commits with verbatim pinned evidence and a deterministic "
             "fallback. `classic` uses legacy rolling summaries. `clm_immediate` allows immediate "
             "mid-epoch edits on serving stacks that support suffix cache reuse (SCR).",
        label_zh="上下文压缩模式",
        help_zh="长对话压缩较早轮次的方式。`clm_epoch`（默认）使用前缀缓存安全的模型纪元提交、原文固定证据与确定性兜底摘要；`classic` 使用传统滚动摘要；`clm_immediate` 允许在支持后缀缓存复用（SCR）的服务栈上执行纪元内即时编辑。",
        choice_labels={
            "clm_epoch": ("CLM-Epoch hybrid", "CLM-Epoch 混合模式"),
            "classic": ("Classic summary", "经典摘要"),
            "clm_immediate": ("CLM immediate (SCR)", "CLM 即时编辑（SCR）"),
        },
    ),
    SettingSpec(
        key="context.clm_soft_warn_ratio", path=("context", "clm_soft_warn_ratio"),
        group="Models", label="CLM soft warning threshold (ratio of compact limit)", widget="text",
        apply=APPLY_LIVE, default=CLM_SOFT_WARN_RATIO_DEFAULT,
        coerce=_coerce_ratio,
        validate=_validate_clm_soft_warn_ratio,
        default_from=_default_clm_soft_warn_ratio,
        help="Fraction of the effective auto-compact limit (0.30–0.90, default 0.65) where an "
             "append-only budget warning cue is shown so the model can stage notes and plan an "
             "epoch commit without breaking the prompt cache. Must be less than the soft commit ratio.",
        label_zh="CLM 软提醒阈值比例",
        help_zh="达到有效自动压缩上限的该比例（0.30–0.90，默认 0.65）时，以追加方式发出预算提醒，便于模型暂存记录并规划纪元提交而不破坏提示词缓存。必须低于软提交阈值比例。",
    ),
    SettingSpec(
        key="context.clm_soft_commit_ratio", path=("context", "clm_soft_commit_ratio"),
        group="Models", label="CLM soft commit threshold (ratio of compact limit)", widget="text",
        apply=APPLY_LIVE, default=CLM_SOFT_COMMIT_RATIO_DEFAULT,
        coerce=_coerce_ratio,
        validate=_validate_clm_soft_commit_ratio,
        help="Fraction of the effective auto-compact limit (0.50–0.98, default 0.85) where a "
             "stronger cue advises committing an epoch before hard compaction fires. Must be "
             "greater than the soft warning ratio.",
        label_zh="CLM 软提交阈值比例",
        help_zh="达到有效自动压缩上限的该比例（0.50–0.98，默认 0.85）时，发出更强提示建议模型在强制压缩触发前提交纪元。必须高于软提醒阈值比例。",
    ),
    SettingSpec(
        key="context.clm_max_working_state_tokens", path=("context", "clm_max_working_state_tokens"),
        group="Models", label="CLM max working state (tokens)", widget="number",
        apply=APPLY_LIVE, default=CLM_MAX_WORKING_STATE_TOKENS_DEFAULT,
        minimum=CLM_MAX_WORKING_STATE_TOKENS_MIN,
        validate=_validate_int_range(CLM_MAX_WORKING_STATE_TOKENS_MIN, CLM_MAX_WORKING_STATE_TOKENS_MAX),
        help="Maximum tokens permitted in the model-authored working-context zone of one CLM epoch "
             "(1000–64000, default 8000).",
        label_zh="CLM 工作上下文上限（token）",
        help_zh="单个 CLM 纪元中模型撰写的工作上下文区域允许的最大 token 数（1000–64000，默认 8000）。",
    ),
    SettingSpec(
        key="context.clm_max_pinned_tokens", path=("context", "clm_max_pinned_tokens"),
        group="Models", label="CLM max pinned evidence (tokens)", widget="number",
        apply=APPLY_LIVE, default=CLM_MAX_PINNED_TOKENS_DEFAULT,
        minimum=CLM_MAX_PINNED_TOKENS_MIN,
        validate=_validate_int_range(CLM_MAX_PINNED_TOKENS_MIN, CLM_MAX_PINNED_TOKENS_MAX),
        help="Maximum tokens of runtime-verified verbatim pinned excerpts carried in one CLM epoch "
             "(0–96000, default 12000; 0 disables pinning).",
        label_zh="CLM 固定证据上限（token）",
        help_zh="单个 CLM 纪元中由运行时校验并原样携带的固定证据最大 token 数（0–96000，默认 12000；0 表示不固定）。",
    ),
    SettingSpec(
        key="context.clm_min_saved_tokens", path=("context", "clm_min_saved_tokens"),
        group="Models", label="CLM minimum tokens saved per epoch commit", widget="number",
        apply=APPLY_LIVE, default=CLM_MIN_SAVED_TOKENS_DEFAULT,
        minimum=CLM_MIN_SAVED_TOKENS_MIN,
        validate=_validate_int_range(CLM_MIN_SAVED_TOKENS_MIN, CLM_MIN_SAVED_TOKENS_MAX),
        help="Minimum token reduction required by the CLM edit gate before accepting a self-initiated "
             "epoch commit (256–65536, default 2048).",
        label_zh="CLM 单次纪元提交最少节省（token）",
        help_zh="CLM 编辑闸门接受模型主动提交纪元所需的最小 token 缩减量（256–65536，默认 2048）。",
    ),
    SettingSpec(
        key="context.clm_max_index_epochs", path=("context", "clm_max_index_epochs"),
        group="Models", label="CLM max archive index epochs", widget="number",
        apply=APPLY_LIVE, default=CLM_MAX_INDEX_EPOCHS_DEFAULT,
        minimum=CLM_MAX_INDEX_EPOCHS_MIN,
        validate=_validate_int_range(CLM_MAX_INDEX_EPOCHS_MIN, CLM_MAX_INDEX_EPOCHS_MAX),
        default_from=_default_clm_max_index_epochs,
        help="Maximum epoch entries kept in the archive index before older entries roll up into "
             "higher-depth summary entries (4–128, default 16).",
        label_zh="CLM 归档索引最大纪元数",
        help_zh="归档索引中保留的最大纪元条目数，超出后较早条目会合并为更高层级的汇总条目（4–128，默认 16）。",
    ),
    SettingSpec(
        key="context.clm_rollup_batch_size", path=("context", "clm_rollup_batch_size"),
        group="Models", label="CLM epoch rollup batch size", widget="number",
        apply=APPLY_LIVE, default=CLM_ROLLUP_BATCH_SIZE_DEFAULT,
        minimum=CLM_ROLLUP_BATCH_SIZE_MIN,
        validate=_validate_int_range(CLM_ROLLUP_BATCH_SIZE_MIN, CLM_ROLLUP_BATCH_SIZE_MAX),
        help="Number of oldest epoch entries rolled up together when the archive index exceeds "
             "its limit (2–32, default 8). Must not exceed the maximum archive index epochs.",
        label_zh="CLM 纪元合并批次大小",
        help_zh="归档索引超出上限时，每次合并的最早纪元条目数量（2–32，默认 8）。不能超过归档索引最大纪元数。",
    ),
    SettingSpec(
        key="context.anthropic_context_edits", path=("context", "anthropic_context_edits"),
        group="Models", label="Anthropic server-side context editing", widget="enum",
        apply=APPLY_LIVE, default=DEFAULT_ANTHROPIC_CONTEXT_EDITS_MODE,
        choices=lambda: list(ANTHROPIC_CONTEXT_EDITS_MODES),
        coerce=_coerce_anthropic_context_edits,
        help="Opt-in Anthropic server-side context editing (`clear_tool_uses_20250919` and "
             "`clear_thinking_20251015`) on supported first-party API-key models. `off` (default) "
             "relies exclusively on CLM-Epoch compaction; `auto` clears old tool results and "
             "thinking blocks past the threshold while preserving recent turns and prefix cache; "
             "`tools_only` enables only threshold-gated tool result clearing.",
        label_zh="Anthropic 服务端上下文编辑",
        help_zh="在支持的第一方 API 密钥模型上按需启用 Anthropic 服务端上下文编辑（`clear_tool_uses_20250919` 与 `clear_thinking_20251015`）。`off`（默认）仅使用 CLM-Epoch 压缩；`auto` 在超过阈值后清理较早的工具结果与思考块，同时保留近期轮次与前缀缓存；`tools_only` 仅启用按阈值触发的工具结果清理。",
        choice_labels={
            "off": ("Off (CLM-Epoch only)", "关闭（仅 CLM-Epoch）"),
            "auto": ("Auto (tool uses and thinking at threshold)", "自动（超阈值清理工具结果与思考）"),
            "tools_only": ("Tool uses only (at threshold)", "仅工具结果（超阈值清理）"),
        },
    ),
    SettingSpec(
        key="context.openai_responses_compact", path=("context", "openai_responses_compact"),
        group="Models", label="OpenAI /responses/compact reactive fast-path", widget="enum",
        apply=APPLY_LIVE, default=DEFAULT_OPENAI_RESPONSES_COMPACT_MODE,
        choices=lambda: list(OPENAI_RESPONSES_COMPACT_MODES),
        coerce=_coerce_openai_responses_compact,
        help="Opt-in OpenAI `/responses/compact` fast-path on first-party OpenAI Responses API-key "
             "models when a request overflows the context window. `off` (default) always uses "
             "local text summaries and CLM-Epoch; `reactive` tries `/responses/compact` first on "
             "request overflow and falls back automatically on any error or unsupported model.",
        label_zh="OpenAI /responses/compact 溢出快速路径",
        help_zh="在第一方 OpenAI Responses API 密钥模型上，当请求超出上下文窗口时按需启用 `/responses/compact` 快速路径。`off`（默认）始终使用本地文本摘要与 CLM-Epoch；`reactive` 在请求溢出时优先尝试 `/responses/compact`，遇到错误或不支持的模型时自动回退。",
        choice_labels={
            "off": ("Off (CLM-Epoch and text summary)", "关闭（CLM-Epoch 与文本摘要）"),
            "reactive": ("Reactive overflow fast-path", "请求溢出快速路径"),
        },
    ),
    SettingSpec(
        key="models.prompt_cache_ttl", path=("models", "prompt_cache_ttl"),
        group="Models", label="Anthropic conversation cache", widget="enum",
        apply=APPLY_LIVE, default="5m",
        choices=lambda: ["5m", "1h"],
        help="Only matters when you use Anthropic models. Between messages, "
             "Anthropic can keep your conversation ready so the next message "
             "costs less. 5 minutes suits back-and-forth chats. 1 hour costs "
             "more up front and is worth it if you often return to a "
             "conversation after a break of more than five minutes.",
        label_zh="Anthropic 对话缓存",
        help_zh="只在使用 Anthropic 模型时有用。两条消息之间，Anthropic 可以把对话保持在就绪状态，下一条消息就更便宜。来回聊天选 5 分钟。1 小时前期花费更多，如果你常隔五分钟以上才回到对话，就值得。",
        choice_labels={
            "5m": ("5 minutes", "5 分钟"),
            "1h": ("1 hour", "1 小时"),
        },
    ),
    SettingSpec(
        key="models.prompt_cache_refresh", path=("models", "prompt_cache_refresh"),
        group="Models", label="Keep the 5-minute cache while you pause", widget="toggle",
        apply=APPLY_LIVE, default=True,
        help="For Anthropic models, including through Amazon Bedrock. While a "
             "conversation rests, its last request is sent again every few "
             "minutes, for 30 minutes at most, so your next message still reads "
             "it from the cache. This happens only when it can save at least "
             "$0.05, and as often as your own pauses of the last 30 days make "
             "worthwhile. Token usage lists these requests as Keeping the prompt cache.",
        label_zh="暂停期间保持 5 分钟缓存",
        help_zh="用于 Anthropic 模型，包括通过 Amazon Bedrock 使用时。对话暂停期间，每隔几分钟重新发送一次它的上一个请求，最长 30 分钟，这样你的下一条消息仍能从缓存读取。只在至少能省 $0.05 时才发送，次数按你最近 30 天的实际停顿决定。用量页把这些请求记为“保持提示词缓存”。",
    ),
    SettingSpec(
        key="models.document_delivery", path=("models", "document_delivery"),
        group="Models", label="PDF and document attachment delivery", widget="enum",
        apply=APPLY_LIVE, default="auto",
        choices=lambda: ["auto", "path_only"],
        help="Controls how attached PDF documents are sent to models. "
             "Auto sends PDFs natively as document blocks when the selected model "
             "and API support document input within size limits, and falls back to "
             "path references otherwise. Path only always passes file paths so "
             "tools read them on demand.",
        label_zh="PDF 与文档附件传递方式",
        help_zh="控制附加的 PDF 文档如何传给模型。自动模式在所选模型和接口支持文档输入且未超过大小限制时，以原生文档块发送，否则回退为路径引用。仅路径模式始终只传文件路径，由工具按需读取。",
        choice_labels={
            "auto": ("Auto (native when supported)", "自动（支持时原生发送）"),
            "path_only": ("Path only (read with tools)", "仅路径（工具按需读取）"),
        },
    ),
    SettingSpec(
        key="usage.third_party_harnesses", path=("usage", "third_party_harnesses"),
        group="Harnesses", label="Read Claude Code, Codex and Antigravity sessions", widget="toggle",
        apply=APPLY_LIVE, default=True,
        help="Read the session files Claude Code, Codex and Antigravity keep on this computer "
             "and show their sessions, tokens, estimated cost and Codex plan quota "
             "on the Third-Party Clients page. Read only; the files never leave this computer.",
        label_zh="读取 Claude Code、Codex 和 Antigravity 的对话",
        help_zh="读取 Claude Code、Codex 和 Antigravity 在这台电脑上保存的对话文件，在“第三方客户端”页显示它们的对话、token、估算费用和 Codex 套餐额度。只读；文件不会离开这台电脑。",
    ),
    # The model each harness uses outside a chat (Settings → Third-Party
    # Harnesses → Models; routes/settings/harness_models.py). "" is the
    # harness's own sign-in; otherwise a provider/model ref answered by the
    # model gateway (models/gateway). Edited on that page, which also writes
    # the harness's own config when "terminal" is on, so the group is not
    # one of the schema-rendered ones.
    SettingSpec(
        key="harnesses.codex.model", path=("harnesses", "codex", "model"),
        group="Harness Models", label="Codex model", widget="text",
        apply=APPLY_LIVE, default="", validate=lambda v: _validate_model_ref(v),
        help="Empty for Codex's own sign-in, or an OpenProgram model as provider/model.",
        label_zh="Codex 模型",
        help_zh="留空使用 Codex 自己的登录，或填 provider/model 使用 OpenProgram 的模型。",
    ),
    SettingSpec(
        key="harnesses.codex.follow_cli_enabled", path=("harnesses", "codex", "follow_cli_enabled"),
        group="Harness Models", label="Codex App follows Codex CLI", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="Use Codex CLI's model source and default model in Codex App. Chats can still choose another model.",
        label_zh="Codex App 跟随 Codex CLI",
        help_zh="在 Codex App 中使用 Codex CLI 的模型来源和默认模型。对话仍可单独选择其他模型。",
    ),
    SettingSpec(
        key="harnesses.codex.terminal", path=("harnesses", "codex", "terminal"),
        group="Harness Models", label="Codex in the terminal", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="Whether ~/.codex/config.toml points Codex at OpenProgram's model.",
        label_zh="终端里的 Codex",
        help_zh="~/.codex/config.toml 是否让 Codex 使用 OpenProgram 的模型。",
    ),
    SettingSpec(
        key="harnesses.codex.tiers", path=("harnesses", "codex", "tiers"),
        group="Harness Models", label="Codex subagent and memory models, what it applies to, and background compaction", widget="json",
        apply=APPLY_LIVE, default={},
        validate=lambda v: (None if isinstance(v, dict) and all(
            (k in {"subagent", "memories"} and not _validate_model_ref(m)) or (k == "scope" and m == "profile")
            or (k == "async" and m in {"on", "50", "75", "85"})
            for k, m in v.items())
            else "must map subagent and memories to provider/model refs, scope to profile, "
                 "and async to on, 50, 75 or 85"),
        help="The model Codex's subagents start on and the one it writes its memories with, each "
             "left out for Codex's own; scope profile wires only `codex -p openprogram`; async turns on "
             "Codex's background compaction, at its own 65% of the window or at the share given.",
        label_zh="Codex 子 Agent 与记忆模型、适用范围和后台压缩",
        help_zh="Codex 的子 Agent 起始所用的模型和它写记忆所用的模型，省略则用 Codex 自己的；scope 为 profile 时只接入 `codex -p openprogram`；async 开启 Codex 的后台压缩，按它自己的 65% 窗口或给定的比例触发。",
    ),
    SettingSpec(
        key="harnesses.claude_code.model", path=("harnesses", "claude_code", "model"),
        group="Harness Models", label="Claude Code model", widget="text",
        apply=APPLY_LIVE, default="", validate=lambda v: _validate_model_ref(v),
        help="Empty for Claude Code's own sign-in, or an OpenProgram model as provider/model.",
        label_zh="Claude Code 模型",
        help_zh="留空使用 Claude Code 自己的登录，或填 provider/model 使用 OpenProgram 的模型。",
    ),
    SettingSpec(
        key="harnesses.claude_desktop.follow_cli_enabled", path=("harnesses", "claude_desktop", "follow_cli_enabled"),
        group="Harness Models", label="Claude Desktop follows Claude Code", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="Use Claude Code's model source and default model in Claude Desktop. Chats can still choose another model.",
        label_zh="Claude Desktop 跟随 Claude Code",
        help_zh="在 Claude Desktop 中使用 Claude Code 的模型来源和默认模型。对话仍可单独选择其他模型。",
    ),
    SettingSpec(
        key="harnesses.claude_code.tiers", path=("harnesses", "claude_code", "tiers"),
        group="Harness Models", label="Claude Code Opus, Sonnet, Haiku and subagent models", widget="json",
        apply=APPLY_LIVE, default={},
        validate=lambda v: (None if isinstance(v, dict) and all(
            k in {"opus", "sonnet", "haiku", "subagent"} and not _validate_model_ref(m) for k, m in v.items())
            else "must map opus, sonnet, haiku and subagent to provider/model refs"),
        help="The model each Claude Code tier and its subagents run on; one left out uses the Claude Code model.",
        label_zh="Claude Code 的 Opus、Sonnet、Haiku 和子 Agent 模型",
        help_zh="Claude Code 各档位及其子 Agent 所用的模型；省略的使用 Claude Code 模型。",
    ),
    SettingSpec(
        key="harnesses.claude_code.terminal", path=("harnesses", "claude_code", "terminal"),
        group="Harness Models", label="Claude Code in the terminal", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="Whether ~/.claude/settings.json points Claude Code at OpenProgram's model.",
        label_zh="终端里的 Claude Code",
        help_zh="~/.claude/settings.json 是否让 Claude Code 使用 OpenProgram 的模型。",
    ),
    # The longest context window an outside agent is told of any model
    # (models/gateway/agents/context_cap.py; magpie settings.ContextCap).
    # A backend setting with no page of its own.
    SettingSpec(
        key="harnesses.context_cap", path=("harnesses", "context_cap"),
        group="Harness Models", label="Longest context window told to outside agents (tokens)", widget="number",
        apply=APPLY_LIVE, default=0, minimum=0,
        validate=lambda v: None if type(v) is int and v >= 0 else tr("must be 0 (no cap) or a positive whole number", "必须是 0（不限制）或正整数"),
        help="Every model's window an outside agent is told is held to this many tokens at most, a model "
             "whose window isn't known included (the agent's own default for one, such as ZCode's 200000). "
             "It only lowers: a shorter window is told as it is. 0 is no cap.",
        label_zh="告知外部 Agent 的最大上下文窗口（token）",
        help_zh="告知外部 Agent 的每个模型窗口最多为这么多 token，窗口未知的模型也一样（按该 Agent 自己的默认值，例如 ZCode 的 200000）。只会降低：更短的窗口照原样告知。0 表示不设上限。",
    ),
    SettingSpec(
        key="harnesses.sync_archive", path=("harnesses", "sync_archive"),
        group="Harnesses", label="Sync archive, name and pin to other apps", widget="toggle",
        apply=APPLY_LIVE, default=True,
        label_zh="把归档、名称和置顶同步到其他应用",
        help="Archiving, renaming or pinning a conversation here also changes it in the app it belongs to: "
             "Codex (archive, name), Antigravity App (archive, name, pin), Claude Desktop (archive, name) and "
             "DeepSeek Harness (archive). Claude Desktop and DeepSeek Harness get it once they are closed, "
             "Antigravity once it is open.",
        help_zh="在这里归档、改名或置顶一个对话，也会改它所属应用里的那一个：Codex（归档、名称）、"
                "Antigravity App（归档、名称、置顶）、Claude Desktop（归档、名称）、DeepSeek Harness（归档）。"
                "Claude Desktop 和 DeepSeek Harness 在关闭后更新，Antigravity 在打开后更新。",
    ),
    SettingSpec(
        key="harnesses.sync_sessions", path=("harnesses", "sync_sessions"),
        group="Harnesses", label="Sync conversations from other apps", widget="toggle",
        apply=APPLY_LIVE, default=True,
        label_zh="同步其他应用里的对话",
        help="Follow the conversations of Claude Code, Codex, Antigravity, Cursor, Hermes and DeepSeek "
             "Harness on this machine and show them here as they are written. Off: nothing new comes in "
             "and nothing here is archived after its app; conversations already synced stay, and "
             "`openprogram sessions import` still imports by hand.",
        help_zh="跟随本机 Claude Code、Codex、Antigravity、Cursor、Hermes、DeepSeek Harness 里的对话，"
                "并在这里实时显示。关闭后不再同步新内容，也不再跟随这些应用归档；已同步的对话保留，"
                "仍可用 `openprogram sessions import` 手动导入。",
    ),
    SettingSpec(
        key="bus.expose_to_harnesses", path=("bus", "expose_to_harnesses"),
        group="Harnesses", label="Expose session collaboration bus tools to external harnesses", widget="toggle",
        apply=APPLY_LIVE, default=True,
        label_zh="向外部 Agent 提供跨会话协作工具",
        help="On by default. Exposes OpenProgram's cross-session collaboration tools (list_agents, "
             "send_message, read_conversation, agent, close_agent, manage_session) on the per-turn "
             "conversation MCP server given to external harnesses such as Codex, Claude Code, Gemini CLI, "
             "DeepSeek Harness, Hermes, and ACP agents. Turn off to limit external harnesses to base project tools.",
        help_zh="默认开启。通过每轮对话的 MCP 服务器向 Codex、Claude Code、Gemini CLI、DeepSeek Harness、"
                "Hermes 和 ACP Agent 等外部执行引擎提供跨会话协作工具（list_agents、send_message、"
                "read_conversation、agent、close_agent、manage_session）。关闭后仅向外部引擎提供基础项目工具。",
    ),
    SettingSpec(
        key="security.injection_keywords_escalate", path=("security", "injection_keywords_escalate"),
        group="Security", label="Treat injection-like wording as suspicious", widget="toggle",
        apply=APPLY_LIVE, default=False,
        label_zh="把疑似注入的措辞当作可疑内容",
        help="Off: a page or file whose text matches the prompt-injection wording list (\"you are now\", "
             "\"new instructions:\", \"exfiltration\") gets a notice in front of it for the model, and "
             "nothing else. On: the conversation is also marked suspicious from then on, and later "
             "network calls and sends are reviewed or asked about. Secrets leaving, and external text "
             "copied into an outbound call, are acted on either way.",
        help_zh="关闭：网页或文件里的文字命中提示注入词表（“you are now”“new instructions:”“exfiltration”）时，"
                "只在内容前加一条给模型看的提示。开启：对话从此还会被标记为可疑，之后的联网调用和发送会被审查或询问。"
                "密钥外泄、外部文字被原样带进对外调用，这两种情况不受此开关影响，始终处理。",
    ),
    SettingSpec(
        key="privacy.redact_requests", path=("privacy", "redact_requests"),
        group="Models", label="Redact secrets in requests", widget="toggle",
        apply=APPLY_LIVE, default=True,
        help="Before a request goes to the model provider, replace API keys, "
             "tokens, passwords and private keys with placeholders such as "
             "[[SECRET_3f9a1c2b]], and put the real values back into the reply "
             "and the tool calls it makes. Files and commands always get the "
             "real values.",
        label_zh="隐去请求里的密钥",
        help_zh="请求发给模型服务商之前，把 API key、token、密码和私钥换成 [[SECRET_3f9a1c2b]] 这样的占位符，再把真实值放回回复和它发起的工具调用里。文件和命令得到的始终是真实值。",
    ),
    SettingSpec(
        key="privacy.redact_emails", path=("privacy", "redact_emails"),
        group="Models", label="Redact email addresses in requests", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="With secret redaction on, also replace email addresses with "
             "placeholders such as [[EMAIL_3f9a1c2b]] and put them back the same way.",
        label_zh="隐去请求里的邮箱地址",
        help_zh="隐去密钥已开启时，把邮箱地址也换成 [[EMAIL_3f9a1c2b]] 这样的占位符，并以同样方式放回。",
    ),
    SettingSpec(
        key="agent.output_style", path=("agent", "output_style"),
        group="Agent", label="Output style", widget="enum",
        apply=APPLY_LIVE, default="default", choices=_output_styles,
        help="Appends a block of guidance to the system prompt describing how "
             "replies should be written. `default` appends nothing. Drop a "
             "`<name>.md` file in `~/.openprogram/output-styles/` to add your "
             "own; one in a project's `output-styles/` counts there once you "
             "trust it with `openprogram projects trust`.",
        label_zh="输出风格",
        help_zh="在系统提示词后附加一段说明，规定回复怎样写。默认不附加。把 `<name>.md` 放进 `~/.openprogram/output-styles/` 可添加自己的风格；项目的 `output-styles/` 里的风格，在用 `openprogram projects trust` 信任该项目后于该项目中可用。",
        choice_labels={
            "default": ("Default", "默认"),
            "concise": ("Concise", "简洁"),
            "detailed": ("Detailed", "详细"),
            "direct": ("Direct", "直接"),
            "explanatory": ("Explanatory", "讲解"),
        },
    ),
    SettingSpec(
        key="agent.max_spawn_depth", path=("agent", "max_spawn_depth"),
        group="Agent", label="Max spawn depth", widget="number",
        apply=APPLY_LIVE, default=3, validate=_validate_limit,
        help="How many generations of NEW agents one chain may create. "
             "3 (default): helpers may delegate up to three levels deep for "
             "multi-step work. 1 limits delegation to one level; 0 = no limit. "
             "Only creating an agent counts, so an agent that reads a helper's "
             "result can still create the next wave.",
        label_zh="新建 Agent 的最大层数",
        help_zh="一条链最多可以创建几代新 Agent。3（默认）：助手可按需向下委派，最多三层。1 表示只允许主 Agent 委派一层；0 表示不限。只计算创建，读取了助手结果的 Agent 仍可创建下一批。",
    ),
    SettingSpec(
        key="agent.max_messages", path=("agent", "max_messages"),
        group="Agent", label="Max messages per chain", widget="number",
        apply=APPLY_LIVE, default=0, validate=_validate_limit,
        help="Older limit on how many messages one collaboration chain may "
             "pass. Still honoured when set; agent.max_hops and "
             "agent.max_sends_per_hour now bound agent-to-agent messages. "
             "0 (default) = no limit.",
        label_zh="每条链的最大消息数",
        help_zh="较早的限制：一条协作链最多可以传递多少条消息。设置后仍然有效；Agent 之间的消息现在由 agent.max_hops 和 agent.max_sends_per_hour 限制。0（默认）表示不限。",
    ),
    SettingSpec(
        key="agent.max_hops", path=("agent", "max_hops"),
        group="Agent", label="Max message hops", widget="number",
        apply=APPLY_LIVE, default=8, validate=_validate_limit,
        help="How many times one chain of work may pass a message on to "
             "another agent with send_message (A to B to C counts 2). A "
             "reply coming back does not count. 8 (default); 0 = no limit.",
        label_zh="消息最大转发次数",
        help_zh="一条工作链最多可以用 send_message 把消息转给其他 Agent 多少次（A 到 B 到 C 计为 2 次）。返回的回复不计。默认 8；0 表示不限。",
    ),
    SettingSpec(
        key="agent.max_sends_per_hour", path=("agent", "max_sends_per_hour"),
        group="Agent", label="Max messages per agent per hour", widget="number",
        apply=APPLY_LIVE, default=60, validate=_validate_limit,
        help="How many messages one conversation may send to other agents "
             "with send_message in an hour. 60 (default); 0 = no limit.",
        label_zh="每个 Agent 每小时最多消息数",
        help_zh="一个对话每小时最多用 send_message 向其他 Agent 发送多少条消息。默认 60；0 表示不限。",
    ),
    SettingSpec(
        key="agent.max_running_agents", path=("agent", "max_running_agents"),
        group="Agent", label="Max running agents per conversation", widget="number",
        apply=APPLY_LIVE, default=6, validate=_validate_limit,
        help="How many helper agents one conversation runs at the same "
             "time; more wait in a queue and start as others finish. The "
             "worker pool (OPENPROGRAM_JOB_WORKERS, 8 by default) still "
             "bounds all conversations together. 6 (default); 0 = only the "
             "pool bounds it.",
        label_zh="每个对话同时运行的 Agent 数",
        help_zh="一个对话同时运行多少个助手 Agent；其余排队，等其他完成后再开始。所有对话合计仍受工作池限制（OPENPROGRAM_JOB_WORKERS，默认 8）。默认 6；0 表示只受工作池限制。",
    ),
    SettingSpec(
        key="agent.max_tree_usd", path=("agent", "max_tree_usd"),
        group="Agent", label="Max spend per delegation (USD)", widget="number",
        apply=APPLY_LIVE, default=20.0, validate=_validate_nonnegative_number,
        help="How much the helpers started from one turn may spend together, "
             "in US dollars. Once reached, no new helper starts from that "
             "turn, the running ones are stopped and the conversation is "
             "told. Calls a subscription covers and usage whose price is unknown "
             "do not count. 20 (default); "
             "0 = no limit.",
        label_zh="每次委派的花费上限（美元）",
        help_zh="从一个回合启动的助手合计最多可以花多少美元。达到后，该回合不再启动新助手，正在运行的会停止，并告知对话。订阅覆盖的调用和价格未知的用量不计。默认 20；0 表示不限。",
    ),
    SettingSpec(
        key="agent.stall_minutes", path=("agent", "stall_minutes"),
        group="Agent", label="Stalled after (minutes)", widget="number",
        apply=APPLY_LIVE, default=10, validate=_validate_limit,
        help="A helper agent with no model or tool activity for this long is "
             "marked stalled and the conversation that started it is told; it "
             "keeps running. 10 (default); 0 = never.",
        label_zh="判定停滞的时间（分钟）",
        help_zh="助手 Agent 这么久没有模型或工具活动时，会被标为停滞并告知启动它的对话；它会继续运行。默认 10；0 表示从不。",
    ),
    SettingSpec(
        key="agent.max_agent_hours", path=("agent", "max_agent_hours"),
        group="Agent", label="Stop helpers after (hours)", widget="number",
        apply=APPLY_LIVE, default=2, validate=_validate_limit,
        help="A helper agent still running after this many hours is stopped "
             "and reported as timed out. 2 (default); 0 = no limit.",
        label_zh="助手最长运行时间（小时）",
        help_zh="助手 Agent 运行超过这么多小时会被停止，并报告为超时。默认 2；0 表示不限。",
    ),
    SettingSpec(
        key="agent.max_spawn_fanout", path=("agent", "max_spawn_fanout"),
        group="Agent", label="Max spawn fan-out", widget="number",
        apply=APPLY_LIVE, default=0, validate=_validate_limit,
        help="How many agents ONE turn may create, counted per (session, "
             "turn). The chain budgets bound how deep and how far a chain "
             "goes, not how wide one turn opens it. 0 (default) = no limit; "
             "the task pool still bounds how many run at once. A spawn past "
             "the limit is refused and points the agent at the ones it "
             "already has.",
        label_zh="单个回合最多创建的 Agent 数",
        help_zh="一个回合最多可以创建多少个 Agent，按（对话，回合）计算。链的限制管的是深度和距离，不是一个回合同时展开多少。0（默认）表示不限；任务池仍限制同时运行的数量。超出时创建会被拒绝，并提示 Agent 使用已有的那些。",
    ),
    *[
        SettingSpec(
            key=f"agent.resource_limits.{name}",
            path=("agent", "resource_limits", name),
            group="Agent resources", label=label,
            widget="text" if name == "max_cost_usd" else "number",
            apply=APPLY_LIVE, default=None,
            minimum=1,
            validate=(
                _validate_positive_decimal_optional
                if name == "max_cost_usd" else _validate_positive_optional
            ),
            help="Empty means inherit or unlimited; non-empty values must be positive."
                 + (" Calls a subscription covers and models without a known price do not count."
                    if name == "max_cost_usd" else ""),
            label_zh=label_zh,
            help_zh="留空表示继承或不限；填写时必须是正数。"
                    + ("订阅覆盖的调用和没有价格信息的模型不计入。" if name == "max_cost_usd" else ""),
        )
        for name, label, label_zh in (
            ("max_live_per_session", "Max live jobs per session", "每个对话的最大运行任务数"),
            ("max_queued_per_session", "Max queued jobs per session", "每个对话的最大排队任务数"),
            ("max_jobs_per_session", "Max admitted jobs per session", "每个对话的最大任务总数"),
            ("max_total_tokens", "Max total tokens", "最大 token 总数"),
            ("max_cost_usd", "Max cost (USD)", "最大费用（美元）"),
            ("max_runtime_seconds", "Max runtime seconds", "最长运行时间（秒）"),
            ("idle_timeout_seconds", "Idle timeout seconds", "空闲超时（秒）"),
        )
    ],
    SettingSpec(
        key="hooks", path=("hooks",), group="Hooks",
        label="Event hook commands", widget="json", label_zh="事件钩子命令",
        apply=APPLY_LIVE, default={},
        validate=_validate_hooks,
        help='What runs at an event of a conversation, as {"<event>": '
             '[{"command": "...", "timeout": 60}]}. Instead of a command an entry may have '
             '"type": "http" with a "url", "prompt" with a "prompt" a model decides by, or "agent" '
             'with a "prompt" a read-only sub-agent checks. An entry may add '
             '"matcher": "Bash|Edit" to run for these tools only, '
             '"shell": "bash" (the default) or "powershell", or "args": '
             '[...] to run the command directly without a shell, "if": "Bash(git *)" '
             'to narrow it to the calls a permission rule names, or "enabled": false '
             "to keep it without running it. The event arrives as "
             "JSON on the command's stdin. Gate events (tool.before, "
             "tool.finished, permission.request, turn.before, turn.stop) follow the Claude Code hooks "
             "exit-code protocol: "
             "exit 0 allows, exit 2 denies with stderr as the reason, any "
             'other exit code is ignored (fail-open) unless the entry has "fail_closed": true. Notify events '
             "(turn.failed, file.changed, session.end, worktree.created) run the "
             "command in the background and ignore the exit code. Timeout "
             "defaults to 60 seconds. A change applies within "
             "seconds. A project's own hooks are in its .openprogram/hooks.json, which runs once you trust it.",
        help_zh='在对话的事件发生时运行的内容，写作 {"<事件>": [{"command": "...", "timeout": 60}]}。'
                '每项也可以不写命令，改用 "type": "http" 和 "url"，"prompt" 和由模型判断的规则 "prompt"，'
                '或 "agent" 和由只读子 Agent 检查的 "prompt"。'
                '每项可以加上 "matcher": "Bash|Edit"（只对这些工具运行）、"shell": "bash"（默认）或 "powershell"，'
                '用 "args": [...] 不经 shell 直接运行，用 "if": "Bash(git *)" 限定为权限规则所指的调用，'
                '或用 "enabled": false 保留但不运行。事件以 JSON 从命令的标准输入传入。'
                "可拦截的事件（tool.before、tool.finished、permission.request、turn.before、turn.stop）按退出码决定：0 放行；2 拒绝，标准错误的内容作为理由；"
                '其他退出码不影响执行，除非该项写了 "fail_closed": true。'
                "其余事件（turn.failed、file.changed、session.end、worktree.created）在后台运行命令，"
                "不看退出码。默认最长 60 秒。修改在几秒内生效。项目自己的 hook 写在 .openprogram/hooks.json 中，在你信任它之后运行。",
    ),
    SettingSpec(
        key="tools.default_permission_mode", path=("tools", "default_permission_mode"),
        group="Security", label="Default permission mode", widget="enum", apply=APPLY_LIVE,
        label_zh="默认权限模式",
        default="bypass", choices=lambda: ["bypass", "auto", "ask", "plan"],
        help="Fallback permission mode when neither the conversation nor its project sets one. Product default is bypass.",
        help_zh="当对话和项目都未单独设置权限模式时使用的全局默认模式。产品默认为 bypass。",
        choice_labels={
            "bypass": ("Bypass permissions", "完全访问"),
            "auto": ("Auto", "自动"),
            "ask": ("Ask", "每次询问"),
            "plan": ("Plan", "规划"),
        },
    ),
    SettingSpec(
        key="tools.auto_mode_review", path=("tools", "auto_mode_review"),
        group="Security", label="How Auto decides", widget="enum", apply=APPLY_LIVE,
        label_zh="Auto 模式如何判定",
        default="rules", choices=lambda: ["rules", "model"],
        help="rules: fixed rules, no model call. Reads, edits inside the working directories and ordinary "
             "commands run; a known-dangerous command (sudo, deleting a home or system folder, forced push, "
             "hard reset), a file that a tool or a command writes, moves or deletes outside the working "
             "directories and the folder for temporary files, a destructive connected-service tool and a "
             "send on your behalf ask you. What a script does inside is not checked: Sandbox limits that. model: the calls the rules do not settle are reviewed by "
             "the conversation's model first, which costs a model call each.",
        help_zh="rules：按固定规则判定，不调用模型。读取、工作目录内的编辑和普通命令直接运行；已知危险的命令"
                "（sudo、删除主目录或系统目录、强制推送、硬重置）、由工具或命令在工作目录和临时文件夹之外写入、移动或删除文件、"
                "破坏性的外部服务工具和代你发送会问你。脚本内部做了什么不检查，由沙箱限制。"
                "model：规则定不下来的调用先交给对话所用的模型审查，每次多一次模型调用。",
        choice_labels={
            "rules": ("Fixed rules", "固定规则"),
            "model": ("Reviewed by the model", "由模型审查"),
        },
    ),
    SettingSpec(
        key="tools.auto_mode_model", path=("tools", "auto_mode_model"),
        group="Security", label="Auto review model", widget="text", apply=APPLY_LIVE,
        label_zh="Auto 审查模型",
        default="",
        validate=lambda v: (
            None
            if not str(v or "").strip()
            or (
                "/" in str(v).strip()
                and all(part.strip() for part in str(v).strip().split("/", 1))
                and not any(ch.isspace() for ch in str(v).strip())
            )
            else tr(
                "must be empty or provider/model (for example anthropic/claude-haiku-4-5)",
                "必须留空或写成 provider/model（例如 anthropic/claude-haiku-4-5）",
            )
        ),
        help="Empty uses the conversation's own model with reasoning turned off, then the last used model. "
             "Set provider/model (for example a fast model) to run Auto mode classifier reviews on that model first.",
        help_zh="留空时优先使用当前对话模型（关闭思考推理），再回退到最近使用的模型。"
                "填写 provider/model（例如轻量快速模型）则优先用该模型执行 Auto 模式分类审查。",
    ),
    SettingSpec(
        key="tools.auto_mode_allow", path=("tools", "auto_mode_allow"),
        group="Security", label="Auto mode allow rules", widget="json", apply=APPLY_LIVE,
        label_zh="Auto 模式放行规则",
        default=[],
        validate=_validate_auto_mode_rules_list,
        help="Natural-language guidance listing routine operations the Auto mode classifier should treat as "
             "acceptable (JSON list of up to 50 non-empty strings, max 500 characters each). Never overrides "
             "hard deny rules, Plan mode, sandbox boundaries, or non-bypassable approval prompts.",
        help_zh="以自然语言列出 Auto 模式分类器可视为常规可接受操作的指引（JSON 字符串列表，最多 50 条，每条非空且不超过 500 个字符）。"
                "绝不会覆盖硬拒绝规则、Plan 模式、沙箱边界或不可绕过的审批提示。",
    ),
    SettingSpec(
        key="tools.auto_mode_soft_deny", path=("tools", "auto_mode_soft_deny"),
        group="Security", label="Auto mode soft-deny rules", widget="json", apply=APPLY_LIVE,
        label_zh="Auto 模式软拒绝规则",
        default=[],
        validate=_validate_auto_mode_rules_list,
        help="Natural-language guidance listing operations the Auto mode classifier should escalate for explicit "
             "confirmation or block (JSON list of up to 50 non-empty strings, max 500 characters each).",
        help_zh="以自然语言列出 Auto 模式分类器应升级为人工确认或拦截的操作指引（JSON 字符串列表，最多 50 条，每条非空且不超过 500 个字符）。",
    ),
    SettingSpec(
        key="tools.auto_mode_environment", path=("tools", "auto_mode_environment"),
        group="Security", label="Auto mode environment context", widget="text", apply=APPLY_LIVE,
        label_zh="Auto 模式环境说明",
        default="",
        validate=_validate_auto_mode_environment,
        help="Optional natural-language description of your workspace and infrastructure environment for the "
             "Auto mode classifier (max 2000 characters, for example staging buckets, internal domains, or "
             "safe local services).",
        help_zh="供 Auto 模式分类器参考的工作区与基础设施环境自然语言说明（可选，最多 2000 个字符，例如测试环境存储桶、内部域名或安全的本地服务）。",
    ),
    SettingSpec(
        key="tools.review_new_folders", path=("tools", "review_new_folders"),
        group="Security", label="Review the files of new folders", widget="toggle", apply=APPLY_LIVE,
        label_zh="查看新文件夹中的文件", default=False,
        help="Off by default: workspace files (AGENTS.md, skills, slash commands, agents, and the hooks and MCP servers "
             "of outside agents) take effect at once in every folder without review; only OpenProgram's own hooks of a "
             "project (.openprogram/hooks.json) wait for your answer. Turn on to hold newly opened or changed "
             "folder files until you review and trust them.",
        help_zh="默认关闭：工作区文件（AGENTS.md、技能、斜杠命令、Agent，以及外部 Agent 的 hook 和 MCP 服务器）在每个文件夹中立即生效，不经审查；"
                "只有项目中 OpenProgram 自己的 hook（.openprogram/hooks.json）等待你的确认。"
                "开启后，首次打开或发生改动的文件夹文件会先暂停生效，等你查看并信任后再启用。",
    ),
    SettingSpec(
        key="sandbox.mode", path=("sandbox", "mode"), group="Sandbox",
        label="Sandbox mode", widget="enum", apply=APPLY_LIVE,
        label_zh="沙箱模式",
        help_zh="`off`（默认）不在沙箱中运行本地命令，除非对话中打开了 Sandbox 开关；`auto` 在平台或内核支持时对所有对话启用系统沙箱（macOS Seatbelt / Linux bwrap 或 Landlock / Windows WSL2）；`workspace-write` 强制启用系统原生沙箱，没有 WSL2 的 Windows 上只限制写入（工作目录和一个临时文件夹），不限制读取和网络；`danger-full-access` 以完整用户权限运行命令。实时生效。",
        default=sandbox_settings.MODE_OFF, choices=lambda: list(sandbox_settings.MODES),
        help="`off` (the default) runs local commands without a sandbox unless a "
             "conversation turns Sandbox on in its composer menu. "
             "`auto` confines local commands in every conversation when an "
             "OS sandbox backend is available (macOS sandbox-exec, Linux "
             "bubblewrap or kernel Landlock fallback, Windows WSL2 bubblewrap) "
             "and stays usable otherwise. "
             "`danger-full-access` runs local model-driven commands with "
             "your full user authority. "
             "`workspace-write` enforces the host-native sandbox, restricts writes "
             "to the working directory and configured roots, blocks the paths "
             "listed under Blocked read paths, and disables network. On Windows "
             "without WSL2 it limits writing only: to the working directory, "
             "configured roots and a temporary folder. Read per "
             "command, so a change applies to the next command everywhere "
             "— including background threads and spawned subprocesses.",
        choice_labels={
            "off": ("Off", "关闭"),
            "auto": ("Auto", "自动"),
            "danger-full-access": ("Full access", "完全访问"),
            "workspace-write": ("Write to the workspace only", "只能写入工作区"),
        },
    ),
    SettingSpec(
        key="sandbox.writable_roots", path=("sandbox", "writable_roots"),
        group="Sandbox", label="Extra writable roots", widget="json",
        label_zh="额外可写目录",
        help_zh="除了工作目录外，沙箱命令允许写入的其他目录列表（JSON 数组，`~` 会自动展开）。",
        apply=APPLY_LIVE, default=[],
        validate=lambda v: (None if isinstance(v, list)
                            and all(isinstance(x, str) for x in v)
                            else tr("must be a JSON list of directory paths", "必须是由文件夹路径组成的 JSON 列表")),
        help="Directories a sandboxed command may write besides the "
             "working directory, as a JSON list. `~` is expanded.",
    ),
    SettingSpec(
        key="sandbox.deny_read", path=("sandbox", "deny_read"),
        group="Sandbox", label="Blocked read paths", widget="json",
        label_zh="禁止读取路径",
        help_zh="沙箱命令禁止读取的路径模式列表（JSON 数组），默认包含 SSH/AWS/Kube/OpenProgram 令牌与 .env 密钥文件。",
        apply=APPLY_LIVE, default=list(sandbox_settings.DEFAULT_DENY_READ),
        validate=lambda v: (None if isinstance(v, list)
                            and all(isinstance(x, str) for x in v)
                            else tr("must be a JSON list of glob patterns", "必须是由 glob 模式组成的 JSON 列表")),
        help="Globs a sandboxed command cannot read, as a JSON list. "
             "Ships loaded with the credential paths, because a command "
             "that reads a key can still deliver it without any network: "
             "the memory writer's output returns to a later session's "
             "context. `**` matches any depth; on Linux a pattern "
             "containing a wildcard in the middle has no equivalent and "
             "is skipped, since bubblewrap masks paths rather than "
             "matching them. Protect sensitive Linux content with an "
             "exact path or a directory-level deny whose prefix is "
             "concrete, such as `/absolute/path/to/secrets/**`; do not "
             "rely on `**/.env` there.",
    ),
    SettingSpec(
        key="sandbox.allow_read", path=("sandbox", "allow_read"),
        group="Sandbox", label="Re-opened read paths", widget="json",
        label_zh="重新放行读取的路径",
        help_zh="在更宽泛的 `sandbox.deny_read` 规则下例外放行的具体路径列表（JSON 数组）；无法重新放行 ~/.openprogram/auth 或 agentics 目录。",
        apply=APPLY_LIVE, default=[],
        validate=lambda v: (None if isinstance(v, list)
                            and all(isinstance(x, str) for x in v)
                            else tr("must be a JSON list of paths", "必须是由路径组成的 JSON 列表")),
        help="Concrete paths re-opened inside a wider sandbox.deny_read "
             "entry. Narrower path wins; an equally-specific deny still "
             "blocks. Cannot open ~/.openprogram/auth or the agentics "
             "directory.",
    ),
    SettingSpec(
        key="sandbox.deny_write", path=("sandbox", "deny_write"),
        group="Sandbox", label="Blocked write paths", widget="json",
        label_zh="禁止写入路径",
        help_zh="即使在工作目录内也禁止沙箱命令写入的路径模式列表（JSON 数组）。Shell 启动脚本、git hooks 与配置、编辑器任务目录和 OpenProgram 状态目录默认受保护。",
        apply=APPLY_LIVE, default=list(sandbox_settings.DEFAULT_DENY_WRITE),
        validate=lambda v: (None if isinstance(v, list)
                            and all(isinstance(x, str) for x in v)
                            else tr("must be a JSON list of glob patterns", "必须是由 glob 模式组成的 JSON 列表")),
        help="Globs a sandboxed command cannot write even inside the "
             "working directory, as a JSON list — the paths that arrange "
             "for code to run later outside the sandbox. Shell startup "
             "files, the repository's git hooks and config, editor task folders and "
             "OpenProgram's state folder are always blocked too. Empty "
             "otherwise.",
    ),
    SettingSpec(
        key="sandbox.network", path=("sandbox", "network"), group="Sandbox",
        label="Allow network inside the sandbox", widget="toggle",
        label_zh="允许沙箱内访问网络",
        help_zh="关闭时沙箱命令完全断网，防止读取本地信息后外泄；开启后允许安装包下载等所有出站网络请求。",
        apply=APPLY_LIVE, default=False,
        help="Off means a sandboxed command has no network at all, which "
             "is what stops anything it read from leaving the machine. "
             "Turn it on and sandboxed package downloads work again, along "
             "with every other outbound connection.",
    ),
    SettingSpec(
        key="sandbox.network_domains", path=("sandbox", "network_domains"), group="Sandbox",
        label="Allowed and denied network domains", widget="json", apply=APPLY_LIVE, default=None,
        label_zh="网络域名黑白名单",
        help_zh="可选的 macOS 域名映射，例如 {\"example.com\": \"allow\", \"*.example.org\": \"deny\"}。需先开启网络；null 保持普通放行，空对象拒绝所有出站。",
        validate=setting_rules.validator("sandbox.network_domains"),
        help="Optional macOS-only domain map, for example {\"example.com\": \"allow\", \"*.example.org\": \"deny\"}. "
             "Requires network enabled. Null preserves ordinary network mode; an empty map denies all. "
             "Deny wins. Only public HTTP port 80 and HTTPS CONNECT port 443 are supported. "
             "Commands cannot bypass the managed proxy; unsupported platforms fail closed.",
    ),
    SettingSpec(
        key="sandbox.pass_env", path=("sandbox", "pass_env"), group="Sandbox",
        label="Extra environment variables to pass", widget="json",
        label_zh="额外透传的环境变量",
        help_zh="沙箱命令默认仅继承 PATH、HOME、SHELL 等基础环境变量以隔离敏感 API 密钥；需要透传的额外变量名写在此 JSON 数组中。",
        apply=APPLY_LIVE, default=[],
        validate=lambda v: (None if isinstance(v, list)
                            and all(isinstance(x, str) for x in v)
                            else tr("must be a JSON list of variable names", "必须是由变量名组成的 JSON 列表")),
        help="A sandboxed command inherits only PATH, HOME, SHELL, USER, "
             "LOGNAME, TERM, TMPDIR, TZ, PWD, LANG and LC_*, so API keys "
             "in your environment do not reach it. Name any additional "
             "variables here.",
    ),
    SettingSpec(
        key="sandbox.unavailable_policy", path=("sandbox", "unavailable_policy"),
        group="Sandbox", label="When the sandbox cannot run", widget="enum",
        label_zh="沙箱不可用时的策略",
        help_zh="当开启沙箱但当前平台缺少隔离后端时的处理方式：`refuse` 拒绝执行命令并说明原因；`warn` 降级为无沙箱运行并记录警告。",
        apply=APPLY_LIVE, default="refuse",
        choices=lambda: list(sandbox_settings.UNAVAILABLE_POLICY),
        help="What happens when the mode is on but the platform backend is "
             "missing or cannot create its required isolation. `refuse` "
             "fails the command and says why. `warn` "
             "runs it unsandboxed and logs a warning — convenient, and "
             "the reason a security setting can end up doing nothing "
             "without anyone noticing. The default is `refuse`.",
        choice_labels={
            "refuse": ("Refuse the command", "拒绝执行"),
            "warn": ("Run it and warn", "执行并警告"),
        },
    ),
    SettingSpec(
        key="shell.windows_bash_path", path=("shell", "windows_bash_path"),
        group="Execution", label="Bash for commands on Windows", widget="text",
        apply=APPLY_LIVE, default="",
        validate=lambda v: None if isinstance(v, str) else tr("must be a path to bash.exe", "必须是 bash.exe 的路径"),
        help="The bash.exe commands, hooks and the environment block use on "
             "Windows, for a Git or MSYS2 installed where it is not found on "
             "its own. The environment variable OPENPROGRAM_GIT_BASH_PATH "
             "wins over this setting. A path that is not a file is passed "
             "over: the shell is looked for as usual and `openprogram "
             "doctor` says the path is not used. Ignored on macOS and Linux.",
        label_zh="Windows 上命令使用的 Bash",
        help_zh="Windows 上命令、钩子和环境信息所用的 bash.exe，用于 Git 或 MSYS2 装在无法自动找到的位置时。环境变量 OPENPROGRAM_GIT_BASH_PATH 优先于此设置。路径不是文件时会被忽略：仍按通常方式查找，`openprogram doctor` 会说明该路径没有使用。macOS 和 Linux 上忽略。",
    ),
    SettingSpec(
        key="telemetry.otel.enabled", path=("telemetry", "otel", "enabled"),
        group="Telemetry", label="Export OpenTelemetry", widget="toggle",
        apply=APPLY_NEXT_START, default=False,
        help="Off by default. On: each turn, model call and tool call is sent as an OpenTelemetry "
             "trace, with token, cost and tool metrics, over OTLP to the endpoint below or to "
             "OTEL_EXPORTER_OTLP_ENDPOINT. The environment variable OPENPROGRAM_ENABLE_TELEMETRY=1 "
             "turns it on as well; OTEL_SDK_DISABLED=true keeps it off. Prompts and tool "
             "content stay out unless the two switches below are on.",
        label_zh="导出 OpenTelemetry",
        help_zh="默认关闭。开启：每个回合、模型调用和工具调用以 OpenTelemetry trace 的形式，连同 token、费用和工具指标，经 OTLP 发送到下面的地址或 OTEL_EXPORTER_OTLP_ENDPOINT。环境变量 OPENPROGRAM_ENABLE_TELEMETRY=1 也会开启；OTEL_SDK_DISABLED=true 使其保持关闭。除非打开下面两个开关，否则不包含提示词和工具内容。",
    ),
    SettingSpec(
        key="telemetry.otel.endpoint", path=("telemetry", "otel", "endpoint"),
        group="Telemetry", label="OTLP endpoint", widget="text",
        apply=APPLY_NEXT_START, default="",
        validate=_validate_otlp_endpoint,
        help="The collector's base address, such as http://localhost:4318 for HTTP or "
             "http://localhost:4317 for gRPC; /v1/traces and /v1/metrics are added for HTTP. "
             "Empty uses OTEL_EXPORTER_OTLP_ENDPOINT, then the OpenTelemetry default on this computer.",
        label_zh="OTLP 地址",
        help_zh="收集器的基础地址，HTTP 如 http://localhost:4318，gRPC 如 http://localhost:4317；HTTP 会自动加上 /v1/traces 和 /v1/metrics。留空使用 OTEL_EXPORTER_OTLP_ENDPOINT，再否则使用本机的 OpenTelemetry 默认地址。",
    ),
    SettingSpec(
        key="telemetry.otel.protocol", path=("telemetry", "otel", "protocol"),
        group="Telemetry", label="OTLP protocol", widget="enum",
        apply=APPLY_NEXT_START, default="auto",
        choices=lambda: ["auto", "http/protobuf", "grpc"],
        help="auto uses OTEL_EXPORTER_OTLP_PROTOCOL, then http/protobuf. gRPC needs the "
             "telemetry-grpc extra, which the App does not include.",
        label_zh="OTLP 协议",
        help_zh="自动：使用 OTEL_EXPORTER_OTLP_PROTOCOL，再否则使用 http/protobuf。gRPC 需要 telemetry-grpc 附加组件，App 不包含它。",
        choice_labels={
            "auto": ("Auto", "自动"),
            "http/protobuf": ("HTTP (protobuf)", "HTTP（protobuf）"),
            "grpc": ("gRPC", "gRPC"),
        },
    ),
    SettingSpec(
        key="telemetry.otel.headers", path=("telemetry", "otel", "headers"),
        group="Telemetry", label="OTLP headers", widget="json",
        apply=APPLY_NEXT_START, default={}, secret=True,
        validate=_validate_otlp_headers,
        help="Headers sent with every export, such as an Authorization header. Empty "
             "uses OTEL_EXPORTER_OTLP_HEADERS. The values go only to the collector.",
        label_zh="OTLP 请求头",
        help_zh="每次导出附带的请求头，例如 Authorization。留空使用 OTEL_EXPORTER_OTLP_HEADERS。这些值只发给收集器。",
    ),
    SettingSpec(
        key="telemetry.otel.log_user_prompts", path=("telemetry", "otel", "log_user_prompts"),
        group="Telemetry", label="Include prompt text", widget="toggle",
        apply=APPLY_NEXT_START, default=False,
        help="Off by default: a turn carries only the prompt's length. On: the prompt text, with "
             "secrets removed, is added to the turn's span.",
        label_zh="包含提示词文字",
        help_zh="默认关闭：回合只带提示词的长度。开启：提示词文字去除密钥后加入该回合的 span。",
    ),
    SettingSpec(
        key="telemetry.otel.log_tool_details", path=("telemetry", "otel", "log_tool_details"),
        group="Telemetry", label="Include tool arguments and results", widget="toggle",
        apply=APPLY_NEXT_START, default=False,
        help="Off by default: a tool call carries its name, outcome, duration and result length. "
             "On: its arguments and result text, with secrets removed, are added to its span.",
        label_zh="包含工具参数和结果",
        help_zh="默认关闭：工具调用只带名称、结果状态、耗时和结果长度。开启：参数和结果文字去除密钥后加入它的 span。",
    ),
    SettingSpec(
        key="editor.vim_mode", path=("editor", "vim_mode"), group="Editor",
        label="Vim keybindings in the prompt input", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="Off by default. On: the message input in the TUI and the Web "
             "composer edits like Vim, starting in INSERT mode; Esc switches "
             "to NORMAL mode and a NORMAL/INSERT label shows on the input. "
             "/vim turns it on or off.",
        label_zh="输入框使用 Vim 按键",
        help_zh="默认关闭。开启：TUI 和网页输入框按 Vim 方式编辑，起始为 INSERT 模式；Esc 切换到 NORMAL 模式，输入框上显示 NORMAL/INSERT。/vim 可开关。",
    ),
    SettingSpec(
        key="interface.language", path=("interface", "language"), group="Interface",
        label="Language of the command line and terminal", widget="enum", apply=APPLY_LIVE,
        default="auto", choices=lambda: ["auto", "en", "zh"],
        choice_labels={"auto": ("Automatic", "自动"), "en": ("English", "English"), "zh": ("中文", "中文")},
        help="Of the command line, the terminal interface, and chat channels where a message does not tell its "
             "language. Automatic follows this computer. The web page and the phone App have their own choice.",
        label_zh="命令行和终端界面的语言",
        help_zh="用于命令行、终端界面，以及无法从消息判断语言的聊天渠道。自动：跟随这台电脑的语言。"
                "网页和手机 App 各有自己的语言选项。",
    ),
    SettingSpec(
        key="interface.view", path=("interface", "view"), group="Interface",
        label="View", widget="enum", apply=APPLY_LIVE,
        default="full", choices=lambda: ["full", "simple"],
        choice_labels={"full": ("Full", "完整"), "simple": ("Simple", "简洁")},
        help="Simple: steps are told in ordinary words, and branches, diffs, tool details, "
             "worktrees, terminals and technical controls are left out. Full: everything is shown. "
             "Holds in the web page, the desktop App, on the phone and in the terminal; the Agent works "
             "the same way in both. /simple-view switches.",
        label_zh="视图",
        help_zh="简洁：用平常的话说明每一步，不显示分支、差异、工具细节、worktree、终端和技术性控件。完整：全部显示。"
                "对网页、桌面 App、手机和终端界面都有效；Agent 的工作方式在两种视图里相同。/simple-view 可以切换。",
    ),
    SettingSpec(
        key="interface.hide_personal", path=("interface", "hide_personal"), group="Interface",
        label="Hide personal information on screen", widget="toggle",
        apply=APPLY_LIVE, default=False,
        help="For sharing your screen: covers your name and picture, e-mail addresses, account "
             "labels and computer names in every open window. Nothing is changed or deleted, and text you copy "
             "stays complete. Web pages in browser tabs and pictures are not covered. /hide-personal switches.",
        label_zh="在屏幕上隐藏个人信息",
        help_zh="用于共享屏幕：在所有打开的窗口里遮住你的姓名和头像、邮箱地址、账号标签和电脑名称。"
                "不会更改或删除任何内容，复制的文字仍然完整。浏览器标签页里的网页和图片不会被遮住。/hide-personal 可以切换。",
    ),
    SettingSpec(
        key="skills.install_scan_policy",
        path=("skills", "install_scan_policy"),
        group="Skills",
        label="Check skills and plugins from others",
        label_zh="检查他人提供的技能和插件",
        widget="enum",
        apply=APPLY_LIVE,
        default="block",
        choices=lambda: ["block", "warn", "off"],
        choice_labels={
            "block": ("Wait for your trust", "等你信任后启用"),
            "warn": ("Log only", "仅记录"),
            "off": ("Off", "关闭"),
        },
        help="When a skill or plugin from the internet or another OpenProgram is installed or updated, its files are checked once for text that sends keys away, runs hidden code, takes administrator rights or tells the model to act without your approval. `block` (default) installs it but keeps it off until you trust it; `warn` only writes a log entry; `off` checks nothing. Your own skills and those in your projects are never checked.",
        help_zh="从网上或另一个 OpenProgram 安装、更新技能或插件时，对其文件检查一次，看是否会发送密钥、运行隐藏的代码、获取管理员权限，或要求模型绕过你的批准。`block`（默认）照常安装，但在你信任之前不启用；`warn` 只写日志；`off` 不检查。你自己的技能和项目里的技能从不检查。",
    ),
    SettingSpec(
        key="update.channel", path=("update", "channel"), group="Updates",
        label="Update channel", widget="enum", apply=APPLY_LIVE,
        default="stable", choices=_update_channels,
        help="Which line of releases `openprogram upgrade` follows. "
             "Managed installs use the latest stable GitHub Release; "
             "source checkouts use origin/main.",
        label_zh="更新通道",
        help_zh="`openprogram upgrade` 跟随哪条发布线。受管理的安装使用最新的 GitHub 稳定版；源码检出使用 origin/main。",
        choice_labels={
            "stable": ("Stable", "稳定版"),
        },
    ),
]

_BY_KEY = {s.key: s for s in SETTINGS}

# The groups in Chinese, those of the dynamic rows of ``get_settings`` too.
GROUPS_ZH = {
    "Execution": "执行",
    "Storage": "存储",
    "Backup": "备份",
    "Ports": "端口与访问",
    "Projects": "项目",
    "Sessions": "对话",
    "MCP server": "MCP 服务器",
    "Security": "安全",
    "Voice": "语音",
    "Computer use": "电脑操作",
    "Search": "搜索",
    "Memory": "记忆",
    "Knowledge": "知识库",
    "Documents": "文档",
    "Research": "深度研究",
    "Recordings": "录制",
    "Models": "模型",
    "Harnesses": "第三方客户端",
    "Harness Models": "第三方客户端的模型",
    "Agent": "Agent",
    "Agent resources": "Agent 资源",
    "Hooks": "钩子",
    "Sandbox": "沙箱",
    "Telemetry": "遥测",
    "Editor": "编辑器",
    "Interface": "界面",
    "Updates": "更新",
    "Skills": "技能",
    "Providers": "模型服务商",
    "Tools": "工具",
}


# dot-path access (openclaw-style, blocklist-guarded)


def _get_at(cfg: dict, path: tuple[str, ...], default: Any) -> Any:
    node: Any = cfg
    for k in path:
        if not isinstance(node, dict) or k not in node:
            return default
        node = node[k]
    return node if node is not None else default


def _set_at(cfg: dict, path: tuple[str, ...], value: Any) -> None:
    # Reject a blocked key ANYWHERE in the path, not only the segment being
    # traversed — a non-terminal __proto__/constructor/prototype must never
    # slip through if path construction is ever relaxed.
    for k in path:
        if k in _BLOCKED_KEYS:
            raise ValueError(f"blocked config key: {k}")
    node = cfg
    for k in path[:-1]:
        nxt = node.get(k)
        if not isinstance(nxt, dict):
            nxt = {}
            node[k] = nxt
        node = nxt
    node[path[-1]] = value


# public API


def get_settings(
    *,
    key_prefix: str | None = None,
    resolved_resources: Any | None = None,
) -> list[dict]:
    """Resolved current settings for every spec, ready to render.

    Reads the config once; each row carries its value, group, label,
    widget, apply mode, resolved choices (for enums), and help. Secret
    values are returned as a bool ``set`` flag, never the value.

    ``resolved_resources`` is one session's resolved resource limits
    (``runtime.jobs.resource_governance.resolve_resource_limits``); when
    given, each "Agent resources" row also carries its ``effective``
    value and ``source``.
    """
    cfg = user_config.read_config()
    rows: list[dict] = []
    for s in SETTINGS:
        if key_prefix is not None and not s.key.startswith(key_prefix):
            continue
        raw = _get_at(cfg, s.path, s.default_from(cfg) if s.default_from else s.default)
        row: dict = {
            "key": s.key,
            "group": s.group,
            "label": s.label,
            "widget": s.widget,
            "apply": s.apply,
            "help": s.help,
            "minimum": s.minimum if s.minimum is not None else (0 if s.widget == "number" else None),
        }
        if s.label_zh:
            row["label_zh"] = s.label_zh
        if s.help_zh:
            row["help_zh"] = s.help_zh
        if s.secret:
            row["set"] = bool(raw)
        elif s.widget == "json":
            # Serialized so the plain-text input renders/edits it as JSON.
            import json
            row["value"] = json.dumps(raw, ensure_ascii=False)
        else:
            row["value"] = raw
        if resolved_resources is not None and s.group == "Agent resources":
            resolved = resolved_resources.fields[s.key.rsplit(".", 1)[-1]]
            row["effective"] = resolved.effective
            row["source"] = resolved.source
        if s.choices is not None:
            try:
                row["choices"] = list(s.choices())
            except Exception:
                row["choices"] = []
        if s.choice_labels:
            row["choice_labels"] = {
                str(k): {"en": en, "zh": zh}
                for k, (en, zh) in s.choice_labels.items()
            }
        rows.append(row)

    for row in rows:
        row["group_zh"] = GROUPS_ZH[row["group"]]

    # Providers are read-only status rows (✓ configured / ✗ not) with an
    # action — selecting one runs ``/login``. The provider status is cheap
    # (~1ms; env + which checks). The web already has a full Providers tab;
    # this is the at-a-glance status for the TUI/CLI.
    if key_prefix is not None:
        return rows
    try:
        for name, st in model_facts.provider_status().items():
            ok = bool(st.get("available"))
            rows.append({
                "key": f"providers.{name}",
                "group": "Providers",
                "group_zh": GROUPS_ZH["Providers"],
                "label": name,
                "widget": "status",
                "apply": APPLY_LIVE,
                "help": f"{st.get('method', '')} · {'configured' if ok else 'not configured'}",
                "help_zh": f"{st.get('method', '')} · {'已配置' if ok else '未配置'}",
                "value": ok,
                "action": "/login",
            })
    except Exception:
        # The settings list still renders without the provider rows.
        _log.debug("provider status rows unavailable", exc_info=True)

    # Tools are dynamic — one live toggle per registered tool, ``on`` when
    # the user hasn't disabled it. Keyed ``tools.disabled.<name>`` so
    # set_setting can flip membership of ``tools.disabled``.
    try:
        from openprogram.state.facts.program import agent_tool_names
        disabled = set((cfg.get("tools", {}) or {}).get("disabled", []) or [])
        for name in sorted(agent_tool_names()):
            rows.append({
                "key": f"tools.disabled.{name}",
                "group": "Tools",
                "group_zh": GROUPS_ZH["Tools"],
                "label": name,
                "widget": "toggle",
                "apply": APPLY_LIVE,
                "help": "",
                "value": name not in disabled,
            })
    except Exception:
        # The settings list still renders without the tool rows.
        _log.debug("tool toggle rows unavailable", exc_info=True)
    return rows


def setting_value(key: str) -> Any:
    """One setting's stored value, or its default when none is stored or
    the stored one is not valid for it (a hand-edited config)."""
    spec = _BY_KEY[key]
    cfg = user_config.read_config()
    default = spec.default_from(cfg) if spec.default_from else spec.default
    raw = _get_at(cfg, spec.path, default)
    try:
        value = spec.coerce(raw) if spec.coerce is not None else _coerce(spec.widget, raw)
    except (TypeError, ValueError):
        return default
    if spec.validate is not None and spec.validate(value):
        return default
    if spec.widget == "enum" and spec.choices is not None and value not in spec.choices():
        return default
    return value


def get_setting(key: str, default: Any = None) -> Any:
    """Return one setting's validated value, or ``default`` when ``key`` is unknown."""
    if key not in _BY_KEY:
        return default
    return setting_value(key)


def setting_default(key: str) -> Any:
    """The setting's value while the user's config holds none."""
    spec = _BY_KEY[key]
    return spec.default_from(user_config.read_config()) if spec.default_from else spec.default


def forget_setting(key: str) -> None:
    """Remove the setting's stored value; its default holds again."""
    path = _BY_KEY[key].path

    def remove(cfg: dict) -> None:
        node: Any = cfg
        for part in path[:-1]:
            node = node.get(part)
            if not isinstance(node, dict):
                return
        node.pop(path[-1], None)

    user_config.update_config(remove)


def setting_is_stored(key: str) -> bool:
    """Whether the user's config holds a value for the setting."""
    return _get_at(user_config.read_config(), _BY_KEY[key].path, None) is not None


def auto_compact_tokens(window: int) -> int:
    """Where automatic compaction runs in a ``window``-token context, the
    reply's reserve counted in: at ``context.auto_compact_percent`` of it, or
    at ``context.auto_compact_token_limit`` where that is less."""
    share = window * int(setting_value("context.auto_compact_percent")) // 100
    limit = int(setting_value("context.auto_compact_token_limit") or 0)
    return min(share, limit) if limit else share


def _clamp_int(value: Any, default: int, lo: int, hi: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(round(float(value))) if isinstance(value, float) else int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, parsed))


def _clamp_ratio(value: Any, default: float, lo: float, hi: float) -> float:
    try:
        parsed = _coerce_ratio(value)
    except (TypeError, ValueError):
        return default
    return round(max(lo, min(hi, parsed)), 4)


def clm_compaction_settings(
    *,
    overrides: Mapping[str, Any] | None = None,
) -> CLMCompactionSettings:
    """Return a validated, safely clamped snapshot of all CLM-Epoch compaction
    settings read live from config, with optional per-call ``overrides``.

    Guarantees:
    - ``compaction_mode`` is in :data:`COMPACTION_MODES` (``hybrid_clm`` aliases
      to ``clm_epoch``);
    - ``clm_soft_warn_ratio`` < ``clm_soft_commit_ratio`` with at least
      :data:`CLM_RATIO_MIN_GAP` separation;
    - ``clm_rollup_batch_size`` <= ``clm_max_index_epochs``;
    - every numeric setting stays inside its safe bounds even if ``config.json``
      was hand-edited.
    """
    ov = overrides or {}

    def _pick(field_name: str, key: str) -> Any:
        if field_name in ov and ov[field_name] is not None:
            return ov[field_name]
        if key in ov and ov[key] is not None:
            return ov[key]
        return setting_value(key)

    raw_mode = _pick("compaction_mode", "context.compaction_mode")
    try:
        mode = _coerce_compaction_mode(raw_mode)
    except (TypeError, ValueError):
        mode = DEFAULT_COMPACTION_MODE
    if mode not in COMPACTION_MODES:
        mode = DEFAULT_COMPACTION_MODE

    warn_ratio = _clamp_ratio(
        _pick("clm_soft_warn_ratio", "context.clm_soft_warn_ratio"),
        CLM_SOFT_WARN_RATIO_DEFAULT,
        CLM_SOFT_WARN_RATIO_MIN,
        CLM_SOFT_WARN_RATIO_MAX,
    )
    commit_ratio = _clamp_ratio(
        _pick("clm_soft_commit_ratio", "context.clm_soft_commit_ratio"),
        CLM_SOFT_COMMIT_RATIO_DEFAULT,
        CLM_SOFT_COMMIT_RATIO_MIN,
        CLM_SOFT_COMMIT_RATIO_MAX,
    )
    if warn_ratio >= commit_ratio:
        # Preserve commit_ratio when possible; otherwise lift commit_ratio cleanly.
        candidate_warn = round(commit_ratio - CLM_RATIO_MIN_GAP, 4)
        if candidate_warn >= CLM_SOFT_WARN_RATIO_MIN:
            warn_ratio = candidate_warn
        else:
            commit_ratio = round(min(CLM_SOFT_COMMIT_RATIO_MAX, warn_ratio + CLM_RATIO_MIN_GAP), 4)

    max_working = _clamp_int(
        _pick("clm_max_working_state_tokens", "context.clm_max_working_state_tokens"),
        CLM_MAX_WORKING_STATE_TOKENS_DEFAULT,
        CLM_MAX_WORKING_STATE_TOKENS_MIN,
        CLM_MAX_WORKING_STATE_TOKENS_MAX,
    )
    max_pinned = _clamp_int(
        _pick("clm_max_pinned_tokens", "context.clm_max_pinned_tokens"),
        CLM_MAX_PINNED_TOKENS_DEFAULT,
        CLM_MAX_PINNED_TOKENS_MIN,
        CLM_MAX_PINNED_TOKENS_MAX,
    )
    min_saved = _clamp_int(
        _pick("clm_min_saved_tokens", "context.clm_min_saved_tokens"),
        CLM_MIN_SAVED_TOKENS_DEFAULT,
        CLM_MIN_SAVED_TOKENS_MIN,
        CLM_MIN_SAVED_TOKENS_MAX,
    )
    max_index_epochs = _clamp_int(
        _pick("clm_max_index_epochs", "context.clm_max_index_epochs"),
        CLM_MAX_INDEX_EPOCHS_DEFAULT,
        CLM_MAX_INDEX_EPOCHS_MIN,
        CLM_MAX_INDEX_EPOCHS_MAX,
    )
    rollup_batch_size = _clamp_int(
        _pick("clm_rollup_batch_size", "context.clm_rollup_batch_size"),
        CLM_ROLLUP_BATCH_SIZE_DEFAULT,
        CLM_ROLLUP_BATCH_SIZE_MIN,
        CLM_ROLLUP_BATCH_SIZE_MAX,
    )
    rollup_batch_size = min(rollup_batch_size, max_index_epochs)

    return CLMCompactionSettings(
        compaction_mode=mode,
        clm_soft_warn_ratio=warn_ratio,
        clm_soft_commit_ratio=commit_ratio,
        clm_max_working_state_tokens=max_working,
        clm_max_pinned_tokens=max_pinned,
        clm_min_saved_tokens=min_saved,
        clm_max_index_epochs=max_index_epochs,
        clm_rollup_batch_size=rollup_batch_size,
    )


def anthropic_context_edits_mode() -> str:
    """Return validated ``context.anthropic_context_edits`` mode (default ``"off"``)."""
    raw = setting_value("context.anthropic_context_edits")
    if isinstance(raw, str):
        norm = raw.strip().lower()
        if norm in ANTHROPIC_CONTEXT_EDITS_MODES:
            return norm
    return DEFAULT_ANTHROPIC_CONTEXT_EDITS_MODE


def openai_responses_compact_mode() -> str:
    """Return validated ``context.openai_responses_compact`` mode (default ``"off"``)."""
    raw = setting_value("context.openai_responses_compact")
    if isinstance(raw, str):
        norm = raw.strip().lower()
        if norm in OPENAI_RESPONSES_COMPACT_MODES:
            return norm
    return DEFAULT_OPENAI_RESPONSES_COMPACT_MODE


def set_setting(key: str, value: Any) -> dict:
    """Validate + persist one setting. Returns ``{applied, value[, note]}``
    (``{applied, set[, note]}`` for a secret, whose value is not sent back) on success or ``{error}`` on failure, in the language of whoever set it. ``applied`` is ``"live"`` or
    ``"next_start"``. Routes through the existing typed writer when one
    exists (``ui.*`` → ``set_ui_ports``), else a guarded dot-path write.
    """
    # Provider status rows are read-only (configure via /login or the web).
    if key.startswith("providers."):
        return {"error": tr("provider status is read-only — use /login or the Providers page",
                            "服务商的状态是只读的；请使用 /login 或“服务商”页面")}

    # Dynamic per-tool toggles: ``on`` = enabled = not in tools.disabled.
    if key.startswith("tools.disabled."):
        name = key[len("tools.disabled."):]
        if not name:
            return {"error": tr("invalid tool key", "工具的键无效")}
        enable = _coerce("toggle", value)

        def _toggle_tool(cfg: dict) -> None:
            tools = cfg.setdefault("tools", {})
            disabled = set(tools.get("disabled", []) or [])
            disabled.discard(name) if enable else disabled.add(name)
            tools["disabled"] = sorted(disabled)

        user_config.update_config(_toggle_tool)
        return {"applied": APPLY_LIVE, "value": enable}

    spec = _BY_KEY.get(key)
    if spec is None:
        return {"error": tr(f"unknown setting: {key}", f"没有设置 {key}")}
    label = tr(spec.label, spec.label_zh or spec.label)

    # Resource limits use an empty value for null/inherit. Cost stays a
    # decimal string at the API boundary; integer limits use normal numbers.
    try:
        if spec.key.startswith("agent.resource_limits.") and (
            value is None or (isinstance(value, str) and not value.strip())
        ):
            coerced = None
        elif spec.key == "agent.resource_limits.max_cost_usd":
            if not isinstance(value, str):
                raise ValueError("cost must be a decimal string")
            coerced = value.strip()
        elif spec.coerce is not None:
            coerced = spec.coerce(value)
        else:
            coerced = _coerce(spec.widget, value)
    except (TypeError, ValueError):
        if spec.key == "security.outbound_url":
            return {"error": tr("Outbound URL security: invalid outbound URL security configuration",
                                "出站 URL 安全：出站 URL 安全配置无效")}
        return {"error": tr(f"invalid value for {spec.label!r}: {value!r}", f"“{label}”的值无效：{value!r}")}

    if spec.validate is not None:
        err = spec.validate(coerced)
        if err:
            return {"error": tr(f"{label}: {err}", f"{label}：{err}")}

    if spec.widget == "enum" and spec.choices is not None:
        opts = list(spec.choices())
        if coerced not in opts:
            return {"error": tr(f"{label}: must be one of {', '.join(opts)}", f"{label}：必须是 {'、'.join(opts)} 之一")}

    if spec.key == "memory.retrieval.method" and coerced in {
        "embedding", "hybrid",
    }:
        from openprogram.state.memory.retrieval.embedding import (
            default_model_is_available,
        )
        if not default_model_is_available():
            return {"error": tr(f"{label}: embedding model is not available locally", f"{label}：本机没有可用的嵌入模型")}

    if spec.key in {"context.clm_soft_warn_ratio", "context.clm_soft_commit_ratio"}:
        warn_val = (
            float(coerced) if spec.key == "context.clm_soft_warn_ratio"
            else float(setting_value("context.clm_soft_warn_ratio"))
        )
        commit_val = (
            float(coerced) if spec.key == "context.clm_soft_commit_ratio"
            else float(setting_value("context.clm_soft_commit_ratio"))
        )
        if warn_val >= commit_val:
            if spec.key == "context.clm_soft_warn_ratio":
                return {"error": tr(
                    f"{label}: must be less than context.clm_soft_commit_ratio ({commit_val:.2f})",
                    f"{label}：必须小于 context.clm_soft_commit_ratio（{commit_val:.2f}）",
                )}
            return {"error": tr(
                f"{label}: must be greater than context.clm_soft_warn_ratio ({warn_val:.2f})",
                f"{label}：必须大于 context.clm_soft_warn_ratio（{warn_val:.2f}）",
            )}

    if spec.key in {"context.clm_rollup_batch_size", "context.clm_max_index_epochs"}:
        batch_val = (
            int(coerced) if spec.key == "context.clm_rollup_batch_size"
            else int(setting_value("context.clm_rollup_batch_size"))
        )
        max_epochs_val = (
            int(coerced) if spec.key == "context.clm_max_index_epochs"
            else int(setting_value("context.clm_max_index_epochs"))
        )
        if batch_val > max_epochs_val:
            if spec.key == "context.clm_rollup_batch_size":
                return {"error": tr(
                    f"{label}: must be at most context.clm_max_index_epochs ({max_epochs_val})",
                    f"{label}：不能大于 context.clm_max_index_epochs（{max_epochs_val}）",
                )}
            return {"error": tr(
                f"{label}: must be at least context.clm_rollup_batch_size ({batch_val})",
                f"{label}：不能小于 context.clm_rollup_batch_size（{batch_val}）",
            )}

    if spec.key in {"record_replay.mode", "record_replay.file"}:
        current = user_config.read_config().get("record_replay", {})
        candidate_mode = coerced if spec.key.endswith(".mode") else current.get("mode", "off")
        candidate_file = coerced if spec.key.endswith(".file") else current.get("file", "")
        if candidate_mode in {"record", "replay"} and not str(candidate_file).strip():
            return {"error": tr("record_replay.file is required when mode is record or replay",
                                "模式为 record 或 replay 时必须设置 record_replay.file")}
        if candidate_mode == "record" and (
            Path(str(candidate_file)).is_absolute()
            or "/" in str(candidate_file)
            or "\\" in str(candidate_file)
        ):
            return {"error": tr("record mode requires a managed recording ID", "record 模式需要受管理的录制 ID")}

    if setting_rules.has(spec.key, "check"):
        candidate = user_config.read_config()
        _set_at(candidate, spec.path, coerced)
        err = setting_rules.check(spec.key, coerced, candidate)
        if err:
            return {"error": err}

    coerced = setting_rules.normalize(spec.key, coerced)

    # route to the typed writer that already owns this key, else dot-path
    if spec.key == "ui.web_port":
        preferences.set_ui_ports(web_port=coerced)
    elif spec.key == "ui.open_browser":
        preferences.set_ui_ports(open_browser=coerced)
    elif spec.key == "search.default_provider":
        preferences.write_search_default_provider(None if coerced == "auto" else coerced)
    else:
        user_config.update_config(lambda cfg: _set_at(cfg, spec.path, coerced))
    setting_rules.after_write(spec.key, coerced)

    if spec.secret:
        return {"applied": spec.apply, "set": bool(coerced)}
    return {"applied": spec.apply, "value": coerced}
