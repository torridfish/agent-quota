"""agent-quota: show subscription, rate-limit, and quota status in terminal tables."""

from __future__ import annotations

import argparse
import json
import math
import os
import signal
import sys
import tempfile
import threading
import time
import tomllib
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import Future, as_completed
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from rich.console import Console, ConsoleOptions, Group, RenderResult
from rich.live import Live
from rich.measure import Measurement
from rich.prompt import Confirm, Prompt
from rich.table import Table
from rich.text import Text

import common
import toml_edit
from common import format_eta, parse_window_direct, parse_window_percent, redact_secrets
from providers.metrics import (
    TOKEN_LIMIT_TYPES,
    Metric,
    format_plan_value as _format_plan_value,
    pad_reset as _pad_reset,
    window_reset as _window_reset,
)

CONFIG_PATH = Path("~/.config/agent-quota/config.toml").expanduser()

# Display severity thresholds. They live in their own [display] table so each
# writer owns exactly one table: the settings mirror owns [gnome], the shared
# thresholds own [display]. Both the CLI and the popup read them here, so the
# terminal tables, the gauges, and the top-bar icon use one set of numbers.
DISPLAY_KEYS = {
    "warning_threshold": "warning-threshold",
    "critical_threshold": "critical-threshold",
}
DISPLAY_DEFAULTS = {"warning_threshold": 30, "critical_threshold": 10}
DISPLAY_RANGES = {"warning_threshold": (1, 99), "critical_threshold": (0, 98)}
_STATE_COLOR = {"ok": "green", "warning": "yellow", "critical": "red"}
# Thresholds resolved once per run (and once per --watch frame); None means
# "not loaded yet".
_THRESHOLDS: tuple[int, int] | None = None


@dataclass(frozen=True)
class ProviderMeta:
    name: str
    desc: str
    mode: str  # usage | payg
    secret_key: str | None = None
    secret_path: Path | None = None
    secret_label: str | None = None


# Static metadata used by setup/picker. Keep ordered — setup walks this dict
# in registration order, which is also the table row order within each section.
PROVIDER_META: dict[str, ProviderMeta] = {
    "claude": ProviderMeta(
        "Claude",
        "Claude.ai 5h / 7d subscription windows (browser cookies, or multiple "
        "session keys in claude.conf)",
        "usage",
    ),
    "codex": ProviderMeta(
        "Codex",
        "ChatGPT Codex included usage limits (browser cookies, or multiple "
        "accounts in codex.conf)",
        "usage",
    ),
    "copilot": ProviderMeta(
        "Copilot",
        "GitHub Copilot monthly included premium requests (PAT or browser cookies)",
        "usage",
        "GITHUB_TOKEN",
        Path("~/.config/agent-quota/copilot.conf").expanduser(),
        "GitHub PAT",
    ),
    "zai": ProviderMeta(
        "Z.ai",
        "Z.ai 5h token window / monthly tool quota (API token)",
        "usage",
        "ZAI_TOKEN",
        Path("~/.config/agent-quota/zai.conf").expanduser(),
        "Z.ai API token",
    ),
    "gemini": ProviderMeta(
        "Gemini",
        "Gemini (Antigravity) 5h / 7d quota pools (agy CLI, plan and user in gemini.conf)",
        "usage",
    ),
    "go": ProviderMeta(
        "OpenCode",
        "OpenCode Go 5h / 7d / monthly subscription usage "
        "(auth.json, or multiple keys in go.conf)",
        "usage",
    ),
    "zen": ProviderMeta(
        "OpenCode Zen",
        "OpenCode Zen prepaid balance (browser cookies, workspaces in zen.conf)",
        "payg",
    ),
    "openrouter": ProviderMeta(
        "OpenRouter",
        "OpenRouter prepaid credits and balance (management key)",
        "payg",
        "OPENROUTER_API_KEY",
        Path("~/.config/agent-quota/openrouter.conf").expanduser(),
        "OpenRouter management key",
    ),
    "deepseek": ProviderMeta(
        "DeepSeek",
        "DeepSeek API balance (API key)",
        "payg",
        "DEEPSEEK_API_KEY",
        Path("~/.config/agent-quota/deepseek.conf").expanduser(),
        "DeepSeek API key",
    ),
    "moonshot": ProviderMeta(
        "Kimi",
        "Kimi / Moonshot AI prepaid balance (API key)",
        "payg",
        "MOONSHOT_API_KEY",
        Path("~/.config/agent-quota/moonshot.conf").expanduser(),
        "Moonshot API key",
    ),
}


# ===== Display severity (one source for the CLI, the JSON payload, and the popup) =====


def _clamp_int(raw: object, key: str) -> int | None:
    """`raw` clamped into the key's range, or None unless it is a TOML integer.

    Only a real int is accepted: a float (25.9), inf or NaN, a bool, a string
    or a list must not be read two ways by the two surfaces, and math on a
    non-finite float would otherwise raise.
    """
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    lower, upper = DISPLAY_RANGES[key]
    return max(lower, min(upper, raw))


def _normalize_threshold_pair(warning: int, critical: int) -> tuple[int, int]:
    """Return (warning, critical) with critical strictly below warning.

    A hand-edited inverted pair is swapped; an equal pair keeps the warning
    value and lowers critical by one, so red can never swallow every amber
    value. This is the same rule the GNOME helpers apply (normalizeThresholds
    in gnome-shell-extension/meter-layout.js); keep the two in sync.
    """
    if critical > warning:
        warning, critical = critical, warning
    elif critical == warning:
        critical = warning - 1
    return max(1, min(99, warning)), max(0, min(98, critical))


def load_display_thresholds(config: dict | None = None) -> tuple[int, int]:
    """Return (warning, critical) remaining-percent thresholds from [display].

    The settings page writes dashed keys (warning-threshold); accept the
    underscore spelling too, since that is what hand edits tend to use. The
    dashed key wins when both are present. The pair comes back normalized
    (critical strictly below warning), so every consumer compares against the
    same sane pair no matter what the file said.
    """
    table = (config or {}).get("display")
    table = table if isinstance(table, dict) else {}
    resolved: dict[str, int] = {}
    for key, default in DISPLAY_DEFAULTS.items():
        raw = table.get(DISPLAY_KEYS[key], table.get(key))
        value = _clamp_int(raw, key)
        resolved[key] = default if value is None else value
    return _normalize_threshold_pair(
        resolved["warning_threshold"], resolved["critical_threshold"]
    )


def display_thresholds() -> tuple[int, int]:
    """Thresholds for this process, resolved from the run's config snapshot.

    Loaded on first use inside the run's scope (see _config_scope), so a run
    never mixes provider selection from one read with thresholds from another;
    the values are cached until :func:`reset_display_thresholds` drops them.
    ``--watch`` calls that between frames so retuned thresholds are followed.
    """
    global _THRESHOLDS
    if _THRESHOLDS is None:
        _THRESHOLDS = load_display_thresholds(load_config_raw())
    return _THRESHOLDS


def reset_display_thresholds() -> None:
    """Drop the cached thresholds; tests and long-lived callers need this."""
    global _THRESHOLDS
    _THRESHOLDS = None


def remaining_percent(pct: float | None, is_remaining: bool) -> float | None:
    """Normalize a metric to "percent of quota still available"."""
    if pct is None:
        return None
    value = float(pct) if is_remaining else 100.0 - float(pct)
    return max(0.0, min(100.0, value))


def metric_state(
    pct: float | None,
    is_remaining: bool,
    thresholds: tuple[int, int] | None = None,
) -> str:
    """Severity of a single gauge: ok, warning, or critical.

    `is_remaining=False` metrics (pay-as-you-go spend) are inverted first, so a
    nearly-spent balance is critical instead of looking comfortably full.
    """
    remaining = remaining_percent(pct, is_remaining)
    if remaining is None:
        return "ok"
    warning, critical = thresholds or display_thresholds()
    # Normalize here too: callers may hand an explicit pair (tests, older
    # integrations), and an inverted pair must never let red swallow amber.
    warning, critical = _normalize_threshold_pair(warning, critical)
    if remaining <= critical:
        return "critical"
    if remaining <= warning:
        return "warning"
    return "ok"


# ===== Normalized data model =====


@dataclass
class ProviderStatus:
    key: str
    name: str
    mode: str
    plan: str = ""
    user: str = ""
    source: str = ""
    state: str = "ok"  # ok | auth_err | net_err
    metrics: list[Metric] = field(default_factory=list)
    error: str = ""
    workspace_id: str = ""
    # The provider's normalized identity block (plan, user, workspace_id,
    # key_fingerprint, ...), kept verbatim so external panels can match cards
    # by the same ids the GNOME popup uses. Empty when the provider reports
    # no identity, including a fetch that failed outright. Only whitelisted
    # fields are exported (see _exported_identity).
    identity: dict = field(default_factory=dict)
    # The cache file this card's data came from, with its real TTL, recorded
    # by common.get_cached_or_fetch on the fetch thread. None when the fetch
    # failed before reading or writing any cache.
    cache: common.CacheEvent | None = None
    # True for one card of a saved multi-account provider (Codex accounts in
    # codex.conf, OpenCode Go keys in go.conf); a workspace card of the
    # browser sign-in has workspace_id set but account False.
    account: bool = False


# ===== Adapters: provider raw dict -> Metric list =====


def _adapt_claude(raw: dict) -> list[Metric]:
    from providers.claude import claude_limit_windows

    metrics = []
    for label, raw_limit in claude_limit_windows(raw):
        key = "percent" if "percent" in raw_limit else "utilization"
        win = parse_window_percent(raw_limit, key=key)
        pct = max(0.0, min(100.0, 100.0 - win.utilization))
        metrics.append(
            Metric(
                label,
                f"{pct:.0f}%",
                pct,
                _window_reset(win),
                is_remaining=True,
                is_blocking_period=label == "7d",
            )
        )
    return metrics


def _copilot_reset() -> str:
    # Premium quota refills at the start of each calendar month (UTC).
    now = datetime.now(timezone.utc)
    year, month = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
    return _pad_reset(
        format_eta(datetime(year, month, 1, tzinfo=timezone.utc).isoformat())
    )


def _adapt_copilot_factory(quota: int):
    def adapt(raw: dict) -> list[Metric]:
        reset = _copilot_reset()
        if "pct" in raw:
            used_pct = float(raw["pct"])
            pct = max(0.0, min(100.0, 100.0 - used_pct))
            used = raw.get("used")
            total = raw.get("total")
            if used is not None and total is not None:
                remaining = max(0.0, float(total) - float(used))
                value = f"{remaining:g} / {float(total):g}"
            else:
                value = f"{pct:.0f}%"
            return [Metric("Premium", value, pct, reset, is_remaining=True)]
        used = float(raw.get("used", 0.0))
        pct = (max(0.0, quota - used) / quota * 100) if quota > 0 else None
        value = f"{max(0.0, quota - used):g} / {quota}" if quota > 0 else f"{used:g}"
        return [Metric("Premium", value, pct, reset, is_remaining=quota > 0)]

    return adapt


def _adapt_copilot(raw: dict) -> list[Metric]:
    # Copilot's quota lives in its own config file. Read lazily, per use, so
    # building the provider table never imports providers.copilot (and with it
    # curl_cffi) for runs that do not fetch Copilot.
    from providers.copilot import load_copilot_config

    quota = load_copilot_config().get("COPILOT_QUOTA") or 300
    return _adapt_copilot_factory(quota)(raw)


def _fmt_tokens(v: float | int) -> str:
    v = int(v)
    if v >= 1_000_000:
        return f"{v / 1_000_000:.1f}M"
    if v >= 1_000:
        return f"{v / 1_000:.1f}K"
    return str(v)


def _ms_reset(ms: int | None) -> str:
    if not ms:
        return "—"
    return _pad_reset(format_eta(ms // 1000))


def _dedupe_label(labels_seen: dict[str, int], label: str) -> str:
    seen = labels_seen.get(label, 0) + 1
    labels_seen[label] = seen
    return label if seen == 1 else f"{label} {seen}"


def _remaining_value(limit: dict, pct: float) -> str:
    """Render remaining quota from whatever numeric fields a window has."""
    current = limit.get("currentValue")
    total = limit.get("usage")
    remaining = limit.get("remaining")
    if remaining is None and current is not None and total is not None:
        remaining = max(
            0.0,
            common.finite_number(total, "usage")
            - common.finite_number(current, "currentValue"),
        )
    if remaining is not None and total is not None:
        return (
            f"{common.finite_number(remaining, 'remaining'):g} / "
            f"{common.finite_number(total, 'usage'):g}"
        )
    if remaining is not None:
        return f"{common.finite_number(remaining, 'remaining'):g} left"
    return f"{pct:.0f}%"


def _adapt_zai(raw: dict) -> list[Metric]:
    metrics: list[Metric] = []
    limits = raw.get("limits")
    if not isinstance(limits, list):
        # Compatibility with cached/provider payloads from before all token
        # windows were preserved.
        limits = [
            item
            for item in (
                raw.get("token_limit"),
                raw.get("weekly_limit"),
                raw.get("time_limit"),
            )
            if isinstance(item, dict)
        ]

    def order(item: dict) -> int:
        if item.get("type") in TOKEN_LIMIT_TYPES and item.get("unit") == 3:
            return 0
        if item.get("type") in TOKEN_LIMIT_TYPES and item.get("unit") == 6:
            return 1
        if item.get("type") == "TIME_LIMIT":
            return 2
        return 3

    # Z.ai's payload expresses window types only as type/unit codes, so the
    # label mapping below is inherently static (unlike the Claude and Codex
    # adapters, whose payloads carry any new window).  Dedupe repeated
    # labels so dynamic windows still surface correctly, and render unknown
    # types through the generic fallthrough rather than dropping the row:
    # a payload rename (TOKENS_LIMIT -> CREDIT_LIMIT already happened once)
    # must not blank the provider.
    labels_seen: dict[str, int] = {}
    for limit in sorted((item for item in limits if isinstance(item, dict)), key=order):
        used_pct = common.finite_number(
            limit.get("percentage", 0), "percentage"
        )
        pct = max(0.0, min(100.0, 100.0 - used_pct))
        limit_type = limit.get("type")
        unit = limit.get("unit")

        if limit_type in TOKEN_LIMIT_TYPES:
            label = "5h" if unit == 3 else "7d" if unit == 6 else "Tokens"
            value = f"{pct:.0f}%"
        elif limit_type == "TIME_LIMIT":
            label = "MCP"
            value = _remaining_value(limit, pct)
        else:
            # Unknown/bonus type: label from the same unit codes the known
            # types use (unit 3 -> 5h, unit 6 -> 7d), falling back to
            # the type name itself; the value renders generically.
            label = (
                "5h" if unit == 3
                else "7d" if unit == 6
                else str(limit_type or "Window").replace("_", " ").title()
            )
            value = f"{pct:.0f}%" if unit in (3, 6) else _remaining_value(limit, pct)

        metrics.append(
            Metric(
                _dedupe_label(labels_seen, label),
                value,
                pct,
                _ms_reset(limit.get("nextResetTime")),
                is_remaining=True,
                is_blocking_period=unit == 6,
            )
        )

    return metrics


def _adapt_zen(raw: dict) -> list[Metric]:
    bal = float(raw.get("balance", 0.0))
    return [Metric("Balance", f"${bal:.2f}", None, "—")]


def _adapt_gemini(raw: dict) -> list[Metric]:
    from providers.antigravity import gemini_usage_windows

    metrics: list[Metric] = []
    for label, window in gemini_usage_windows(raw):
        used_pct = float(window["usage_percent"])
        pct = max(0.0, min(100.0, 100.0 - used_pct))
        reset_at = window.get("reset_at")
        metrics.append(
            Metric(
                label,
                f"{pct:.0f}%",
                pct,
                _pad_reset(format_eta(reset_at)) if reset_at else "—",
                is_remaining=True,
                is_blocking_period=window["is_blocking_period"],
                constraint_group=window["constraint_group"],
                pool=window.get("pool", ""),
            )
        )
    return metrics


def _plan_gemini(raw: dict) -> str:
    # The agy CLI does not report the plan. The user writes it as
    # GEMINI_PLAN in gemini.conf; it is shown as written, or not at all.
    identity = raw.get("identity") or {}
    return str(identity.get("plan") or "")


def _user_gemini(raw: dict) -> str:
    # GEMINI_USER in gemini.conf, for the same reason as the plan.
    identity = raw.get("identity") or {}
    return str(identity.get("email") or "")


def _adapt_go(raw: dict) -> list[Metric]:
    from providers.go import go_usage_windows

    metrics: list[Metric] = []
    for label, w in go_usage_windows(raw):
        # providers/go.py (_go_window_label) owns the canonical mapping, but
        # only for the lowercase keys the API sends ("weekly", "monthlyUsage",
        # ...).  A differently-cased key falls through to a title-cased label
        # ("Weekly", "Monthly"); display and constraint logic key off the
        # 7d/30d windows, so normalize those here.  The GNOME extension's
        # LEGACY_LABEL_ALIASES (meter-layout.js) migrates the same old labels
        # in saved layouts.
        if label == "Weekly":
            label = "7d"
        elif label == "Monthly":
            label = "30d"
        used_pct = float(w["usage_percent"])
        pct = max(0.0, min(100.0, 100.0 - used_pct))
        reset_at = w.get("reset_at")
        reset_in_sec = w.get("reset_in_sec")
        if reset_at:
            reset = _pad_reset(format_eta(reset_at))
        elif not reset_in_sec:
            reset = "—"
        else:
            reset = _pad_reset(format_eta(time.time() + reset_in_sec))
        metrics.append(
            Metric(
                label,
                f"{pct:.0f}%",
                pct,
                reset,
                is_remaining=True,
                is_blocking_period=label == "7d",
            )
        )
    return metrics


def _apply_provider_constraints(metrics: list[Metric]) -> list[Metric]:
    """Mute metrics in pools with an exhausted blocking window."""
    exhausted_groups = {
        metric.constraint_group
        for metric in metrics
        if metric.is_blocking_period and metric.pct is not None and metric.pct <= 0.0
    }
    for metric in metrics:
        metric.muted = (
            metric.constraint_group in exhausted_groups
            and metric.pct is not None
            and not metric.is_blocking_period
            and not metric.is_credit
        )
    return metrics


def _find_nested_value(raw, keys: set[str]):
    if isinstance(raw, dict):
        for key, value in raw.items():
            if str(key).lower() in keys and value not in (None, ""):
                return value
        for value in raw.values():
            found = _find_nested_value(value, keys)
            if found not in (None, ""):
                return found
    elif isinstance(raw, list):
        for item in raw:
            found = _find_nested_value(item, keys)
            if found not in (None, ""):
                return found
    return None


def _plan_claude(raw: dict) -> str:
    identity = raw.get("identity") or {}
    value = identity.get("plan")
    if value not in (None, ""):
        # A user-chosen account title (a saved session-key account) is shown
        # verbatim; only the plan label from the API goes through plan-name
        # formatting.
        if identity.get("workspace_id"):
            return str(value)
    plan = _format_plan_value(value)
    team_name = identity.get("team_name")
    if plan == "Team" and team_name:
        return f"Team ({team_name})"
    value = _find_nested_value(
        raw,
        {"plan", "plan_type", "subscription_plan", "subscription_tier", "tier"},
    )
    if value not in (None, ""):
        return _format_plan_value(value)
    return plan


def _user_claude(raw: dict) -> str:
    identity = raw.get("identity") or {}
    return identity.get("user_name") or identity.get("account_name") or "Unknown"


def _user_codex(raw: dict) -> str:
    identity = raw.get("identity") or {}
    session = raw.get("_session") or {}
    user = session.get("user") or {}
    return (
        identity.get("user_name")
        or user.get("name")
        or identity.get("account_name")
        or user.get("email")
        or "Unknown"
    )


def _plan_copilot(raw: dict) -> str:
    identity = raw.get("identity") or {}
    value = identity.get("plan")
    plan = _format_plan_value(value)
    team_name = identity.get("team_name")
    if plan == "Team" and team_name:
        return f"Team ({team_name})"
    if plan != "Unknown":
        return plan
    value = _find_nested_value(raw, {"plan", "plan_type", "subscription", "tier"})
    if value not in (None, ""):
        return _format_plan_value(value)
    managed_by = (raw.get("raw") or {}).get("managed_by_name")
    if managed_by:
        return "Team"
    return "Unknown"


def _user_copilot(raw: dict) -> str:
    identity = raw.get("identity") or {}
    return identity.get("user_name") or "Unknown"


def _plan_zai(raw: dict) -> str:
    return _format_plan_value(raw.get("level"))


def _plan_zen(raw: dict) -> str:
    return (raw.get("identity") or {}).get("account_title", "")


def _plan_go(raw: dict) -> str:
    identity = raw.get("identity") or {}
    value = identity.get("plan")
    if value not in (None, ""):
        # A user-chosen account title is shown verbatim; only the plan label
        # from auth.json goes through the plan-name formatting.
        if identity.get("workspace_id"):
            return str(value)
        return _format_plan_value(value)
    # OpenCode "Go" is the plan label for this provider.
    return "Go"


def _user_go(raw: dict) -> str:
    identity = raw.get("identity") or {}
    user = identity.get("user_name") or identity.get("account_name") or "Unknown"
    # Keep the complete identity in the normalized payload.  Narrow clients
    # (such as desktop integrations consuming the JSON) can choose to
    # abbreviate it themselves.
    return str(user)


def _adapt_openrouter(raw: dict) -> list[Metric]:
    remaining = float(raw.get("remaining_credits", 0.0))
    # total = float(raw.get("total_credits", 0.0))
    # used = float(raw.get("total_usage", 0.0))
    return [
        Metric(
            "Credits",
            f"${remaining:.2f}",
            None,
            "—",
        )
    ]


def _adapt_deepseek(raw: dict) -> list[Metric]:
    balances = raw.get("balances") or []
    metrics: list[Metric] = []
    for item in balances:
        currency = _currency_text(item.get("currency"))
        # Balances are decimals. Anything else (a malformed response, or a
        # credential echoed into the field) renders as 0, so it never reaches
        # the table or the state file.
        total = _balance_text(item.get("total_balance"))
        granted = _balance_text(item.get("granted_balance"))
        topped_up = _balance_text(item.get("topped_up_balance"))
        metrics.append(
            Metric(
                currency,
                f"{total} total ({granted} granted, {topped_up} topped up)",
                None,
                "—",
            )
        )
    return metrics


def _currency_text(value: object) -> str:
    """A currency code, or "?" for anything that is not a short code."""
    text = value.strip() if isinstance(value, str) else ""
    if text.isalpha() and text.isupper() and 2 <= len(text) <= 5:
        return text
    return "?"


def _balance_text(value: object) -> str:
    """A balance field as a decimal string, or "0" when it is not finite."""
    text = common.decimal_text(value)
    return "0" if text is None else text


# ===== Fetchers (lazy import so a missing optional dep doesn't kill the whole tool) =====


def _fetch_claude(browsers):
    from providers.claude import get_claude_usage

    return get_claude_usage(browsers)


def _adapt_codex(raw: dict) -> list[Metric]:
    from providers.codex import adapt_codex

    return adapt_codex(raw)


def _plan_codex(raw: dict) -> str:
    from providers.codex import plan_codex

    return plan_codex(raw)


def _fetch_codex(browsers):
    from providers.codex import get_codex_usages

    return get_codex_usages(browsers)


def _fetch_copilot(browsers):
    from providers.copilot import get_copilot_usage, load_copilot_config

    cfg = load_copilot_config()
    return get_copilot_usage(cfg.get("GITHUB_TOKEN"), browsers)


def _fetch_zai(browsers):
    from providers.zai import get_zai_quota, load_zai_config

    cfg = load_zai_config()
    token = cfg.get("ZAI_TOKEN")
    if not token:
        raise RuntimeError("ZAI_TOKEN not set in ~/.config/agent-quota/zai.conf")
    return get_zai_quota(token)


def _fetch_zen(browsers):
    from providers.zen import get_zen_balance

    return get_zen_balance(browsers)


def _fetch_gemini(browsers):
    from providers.antigravity import get_gemini_usage

    return get_gemini_usage(browsers)


def _fetch_go(browsers):
    from providers.go import get_go_usage

    return get_go_usage(browsers)


def _adapt_moonshot(raw: dict) -> list[Metric]:
    def amount(field: str) -> float:
        # Deliberately strict rather than `raw.get(field) or 0.0`: the cache is
        # JSON on disk, and a null there would otherwise render as a confident
        # "0.00 available — exhausted". fetch_one catches this and shows an
        # error row, which is the honest outcome.
        value = raw.get(field)
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise RuntimeError(f"non-numeric {field} ({value!r})")
        return float(value)

    currency = str(raw.get("currency") or "?")
    available = amount("available_balance")
    cash = amount("cash_balance")
    voucher = amount("voucher_balance")
    value = f"{available:.2f} available ({cash:.2f} cash, {voucher:.2f} voucher)"
    if available <= 0:
        # Documented behaviour: at or below zero the API rejects calls outright,
        # which is the one thing worth surfacing in a one-line balance row.
        value += " — exhausted"
    return [Metric(currency, value, None, "—")]


def _fetch_openrouter(browsers):
    from providers.openrouter import get_openrouter_balance, load_openrouter_config

    cfg = load_openrouter_config()
    token = cfg.get("OPENROUTER_API_KEY")
    if not token:
        raise RuntimeError(
            "OPENROUTER_API_KEY not set in ~/.config/agent-quota/openrouter.conf"
        )
    return get_openrouter_balance(token)


def _fetch_deepseek(browsers):
    from providers.deepseek import get_deepseek_balance, load_deepseek_config

    cfg = load_deepseek_config()
    token = cfg.get("DEEPSEEK_API_KEY")
    if not token:
        raise RuntimeError(
            "DEEPSEEK_API_KEY not set in ~/.config/agent-quota/deepseek.conf"
        )
    return get_deepseek_balance(token)


def _fetch_moonshot(browsers):
    from providers.moonshot import get_moonshot_balance, load_moonshot_config

    cfg = load_moonshot_config()
    token = cfg.get("MOONSHOT_API_KEY")
    if not token:
        raise RuntimeError(
            "MOONSHOT_API_KEY not set in ~/.config/agent-quota/moonshot.conf"
        )
    return get_moonshot_balance(token, cfg.get("MOONSHOT_BASE_URL"))


@dataclass
class _Provider:
    name: str
    mode: str
    fetch: Callable[[list[str] | None], dict | list[dict]]
    adapt: Callable[[dict], list[Metric]]
    plan: Callable[[dict], str] | None = None
    user: Callable[[dict], str] | None = None


def _build_providers() -> dict[str, _Provider]:
    adapters = {
        "claude": _adapt_claude,
        "codex": _adapt_codex,
        "copilot": _adapt_copilot,
        "zai": _adapt_zai,
        "gemini": _adapt_gemini,
        "zen": _adapt_zen,
        "go": _adapt_go,
        "openrouter": _adapt_openrouter,
        "deepseek": _adapt_deepseek,
        "moonshot": _adapt_moonshot,
    }
    plans = {
        "claude": _plan_claude,
        "codex": _plan_codex,
        "copilot": _plan_copilot,
        "zai": _plan_zai,
        "gemini": _plan_gemini,
        "zen": _plan_zen,
        "go": _plan_go,
        "openrouter": None,
        "deepseek": None,
        "moonshot": None,
    }
    users = {
        "claude": _user_claude,
        "codex": _user_codex,
        "copilot": _user_copilot,
        "zai": None,
        "gemini": _user_gemini,
        "zen": None,
        "go": _user_go,
        "openrouter": None,
        "deepseek": None,
        "moonshot": None,
    }
    fetchers = {
        "claude": _fetch_claude,
        "codex": _fetch_codex,
        "copilot": _fetch_copilot,
        "zai": _fetch_zai,
        "gemini": _fetch_gemini,
        "zen": _fetch_zen,
        "go": _fetch_go,
        "openrouter": _fetch_openrouter,
        "deepseek": _fetch_deepseek,
        "moonshot": _fetch_moonshot,
    }
    return {
        key: _Provider(
            name=meta.name,
            mode=meta.mode,
            fetch=fetchers[key],
            adapt=adapters[key],
            plan=plans[key],
            user=users[key],
        )
        for key, meta in PROVIDER_META.items()
    }


# ===== agent-quota config (which providers are enabled) =====


class ConfigError(Exception):
    """config.toml exists but cannot be safely read or rewritten."""


@dataclass
class _ConfigSnapshot:
    """One read of config.toml: its parsed data or the problem that prevented it.

    `data` is None when the file is missing or unreadable; `problem` is set
    only in the latter case and names the file and the error.
    """

    path: Path
    data: dict | None
    problem: str | None
    _show_user_warned: bool = False

    def show_user(self) -> bool:
        """The `show_user` setting; only a real TOML boolean is accepted.

        Anything else (e.g. the string "false", which bool() would turn into
        True) draws one stderr warning per snapshot and falls back to True.
        """
        value = (self.data or {}).get("show_user", True)
        if isinstance(value, bool):
            return value
        if not self._show_user_warned:
            self._show_user_warned = True
            sys.stderr.write(
                f"agent-quota: {self.path}: show_user must be true or false, "
                f"got {json.dumps(value, default=str)}; using true.\n"
            )
        return True


def _read_config_snapshot() -> _ConfigSnapshot:
    """Read and parse config.toml once."""
    path = CONFIG_PATH
    if not path.exists():
        return _ConfigSnapshot(path, None, None)
    try:
        with open(path, "rb") as f:
            return _ConfigSnapshot(path, tomllib.load(f), None)
    except tomllib.TOMLDecodeError as exc:
        return _ConfigSnapshot(path, None, f"{path} is not valid TOML ({exc})")
    except Exception as exc:  # unreadable for any other reason; never fatal here
        return _ConfigSnapshot(path, None, f"{path} could not be read ({exc})")


# The snapshot shared by everything one run does (see _config_scope); None
# outside a run, when each lookup reads the file afresh.
_ACTIVE_CONFIG: _ConfigSnapshot | None = None


def _current_config() -> _ConfigSnapshot:
    return _ACTIVE_CONFIG if _ACTIVE_CONFIG is not None else _read_config_snapshot()


@contextmanager
def _config_scope(snapshot: _ConfigSnapshot | None = None) -> Iterator[_ConfigSnapshot]:
    """Make one snapshot of config.toml the source for this run's lookups.

    Reuses an enclosing scope's snapshot, so a run parses the file once and
    provider selection and show_user cannot come from different reads.
    """
    global _ACTIVE_CONFIG
    previous = _ACTIVE_CONFIG
    installed = _ACTIVE_CONFIG = snapshot or previous or _read_config_snapshot()
    try:
        yield installed
    finally:
        # Only the outermost scope clears the state. A nested scope restores
        # `previous` just when nothing refreshed the snapshot meanwhile;
        # otherwise (save_config rewrote the file) the fresher one stays, so
        # an inner scope never reinstates a snapshot older than the active one.
        if previous is None or _ACTIVE_CONFIG is installed:
            _ACTIVE_CONFIG = previous


def _refresh_active_config() -> None:
    """Re-read config.toml into the active scope (after this process rewrote it)."""
    global _ACTIVE_CONFIG
    if _ACTIVE_CONFIG is not None:
        _ACTIVE_CONFIG = _read_config_snapshot()


def load_config_raw() -> dict | None:
    """Parse config.toml as-is. Returns None if missing or unreadable.

    Silent by design; `_resolve_keys` reports an unreadable file. Inside a run
    it returns the run's snapshot instead of re-parsing. The file is shared with
    the GNOME settings server, so it may contain only a [gnome] table; use
    `load_config` when the provider selection matters.
    """
    return _current_config().data


def load_config() -> dict | None:
    """Load config.toml if it selects providers, else None ("not configured").

    A file without a list-valued `enabled` key (for example one the GNOME
    settings server created with only a [gnome] table) is not a CLI setup.
    """
    cfg = load_config_raw()
    if cfg is None or not isinstance(cfg.get("enabled"), list):
        return None
    return cfg


_MANAGED_KEYS = {"enabled", "show_user"}
_HEADER_COMMENTS = (
    "# agent-quota configuration",
    "# Edit this file or run `agent-quota setup` to change.",
)


def _split_managed_zone(lines: list[str]) -> tuple[list[tuple[str | None, list[str]]], list[str]]:
    """Split config lines into top-level entries and the table section.

    Entries are (key, lines): key is None for comments and blank lines. A
    multi-line value (array or string) is a single entry. Everything from the
    first table header on is returned verbatim as the second element.
    """
    entries: list[tuple[str | None, list[str]]] = []
    for start, end in toml_edit.logical_entries(lines):
        first = lines[start].strip()
        if first.startswith("["):
            return entries, lines[start:]
        if not first or first.startswith("#"):
            entries.append((None, [lines[start]]))
            continue
        chunk = lines[start:end]
        entries.append((chunk[0].split("=", 1)[0].strip().strip("\"'"), chunk))
    return entries, []


def _enabled_entries(
    chunk: list[str], enabled: list[str], enabled_line: str
) -> list[tuple[str | None, list[str]]]:
    """Entries that replace the existing `enabled` statement `chunk`.

    A statement without comments is replaced by the one-line `enabled_line`.
    One that carries comments (full-line ones inside a multi-line array, or a
    trailing one) follows this rule: if the set of values is unchanged the
    statement is kept exactly as written; otherwise it is rewritten as
    `enabled_line` and its comments move, in order, to a block directly above
    it, so no comment is lost.
    """
    comments = [c for c in map(toml_edit.line_comment, chunk) if c]
    if not comments:
        return [("enabled", [enabled_line])]
    try:
        old = tomllib.loads("\n".join(chunk)).get("enabled")
    except tomllib.TOMLDecodeError:
        old = None
    if isinstance(old, list) and old == enabled:
        return [("enabled", chunk)]
    return [(None, [c]) for c in comments] + [("enabled", [enabled_line])]


def _show_user_entry(chunk: list[str], show_user_line: str, show_user: bool) -> list[str]:
    """Lines that replace the existing `show_user` statement `chunk`.

    A statement already holding `show_user` is kept exactly as written (a
    trailing comment, spacing and quoting survive).  A changed value is
    rewritten as `show_user_line`, keeping a trailing comment.
    """
    try:
        old = tomllib.loads("\n".join(chunk)).get("show_user")
    except tomllib.TOMLDecodeError:
        old = None
    if old is show_user:
        return chunk
    comment = toml_edit.line_comment(chunk[0]) if len(chunk) == 1 else None
    return [f"{show_user_line}  {comment}" if comment else show_user_line]


def _check_config_writable() -> str:
    """Return the current config text ("" if absent).

    Raises ConfigError, wording each cause separately: a file that cannot be
    read (permissions, I/O) is not claimed to be invalid, while invalid UTF-8
    or TOML is.  Either way nothing is written.
    """
    if not CONFIG_PATH.exists():
        return ""
    try:
        # newline="": keep CRLF line endings visible so a rewrite can preserve them.
        with open(CONFIG_PATH, encoding="utf-8", newline="") as handle:
            text = handle.read()
    except OSError as exc:
        reason = exc.strerror or str(exc)
        raise ConfigError(
            f"{CONFIG_PATH} could not be read ({reason}); check its permissions, "
            "then retry. Nothing was written."
        ) from exc
    except UnicodeDecodeError as exc:
        raise ConfigError(
            f"{CONFIG_PATH} is not valid UTF-8 ({exc}); fix or remove it, "
            "then retry. Nothing was written."
        ) from exc
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(
            f"{CONFIG_PATH} is not valid TOML ({exc}); fix or remove it, "
            "then retry. Nothing was written."
        ) from exc
    return text


def save_config(enabled: list[str], *, show_user: bool | None = None) -> None:
    """Persist the enabled-provider list as TOML.

    The read-modify-write runs under an advisory lock shared with the GNOME
    settings server and the file is replaced atomically, so a concurrent
    settings save is not lost and a crash cannot leave a truncated file.

    Hand-written rather than using a TOML writer dep — the schema is minimal.
    Only `enabled` and `show_user` are managed: they are replaced in place
    (including multi-line arrays), and every other top-level key, comment and
    table (e.g. the [gnome] table written by the GNOME extension's settings
    server) is preserved verbatim. Raises ConfigError, without writing, if the
    existing file is not valid TOML or the rewrite would not round-trip.

    `show_user=None` (the default) keeps whatever the file says: an existing
    `show_user` line is left untouched and none is added.  Pass a bool to set it.
    """
    # The lock no longer creates the config directory (it lives in the cache).
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with toml_edit.file_lock(CONFIG_PATH):
        _save_config_locked(enabled, show_user)
    # Never leave a run holding a snapshot of the file from before this write.
    _refresh_active_config()


def _save_config_locked(enabled: list[str], show_user: bool | None) -> None:
    existing = _check_config_writable()

    enabled_line = f"enabled = [{', '.join(json.dumps(k) for k in enabled)}]"
    show_user_line = f"show_user = {'true' if show_user else 'false'}"
    # None keeps the file's own show_user: its line stays as written and is not
    # created.  Otherwise it is created only when it differs from the default.
    write_show_user = show_user is not None
    create_show_user = show_user is False

    # Split on "\n" only: str.splitlines also breaks on U+0085/U+2028/U+2029,
    # which TOML allows inside comments and strings.
    existing_lines, newline = toml_edit.split_lines(existing)
    entries, tables = _split_managed_zone(existing_lines)
    has_show_user = any(key == "show_user" for key, _ in entries)
    # Managed keys are rewritten where they stand, so the comments above them
    # stay attached.
    kept: list[tuple[str | None, list[str]]] = []
    placed = False
    for key, chunk in entries:
        if key == "enabled" and not placed:
            kept.extend(_enabled_entries(chunk, enabled, enabled_line))
            placed = True
            if not has_show_user and create_show_user:
                kept.append(("show_user", [show_user_line]))
        elif key == "show_user" and write_show_user:
            kept.append(("show_user", _show_user_entry(chunk, show_user_line, bool(show_user))))
        elif key != "enabled":
            kept.append((key, chunk))
    if not placed:
        new_entries = [("enabled", [enabled_line])]
        if not has_show_user and create_show_user:
            new_entries.append(("show_user", [show_user_line]))
        top = 0
        while top < len(kept) and kept[top][0] is None and kept[top][1][0].strip().startswith("#"):
            top += 1
        leading = {c[1][0].strip() for c in kept[:top]}
        if all(h in leading for h in _HEADER_COMMENTS):
            kept[top:top] = new_entries
        else:
            kept[0:0] = [(None, [h]) for h in _HEADER_COMMENTS] + new_entries

    # A comment block directly above the first table belongs to that table: keep
    # it attached (no blank line between) even when root keys are inserted.
    if tables:
        cut = len(kept)
        while cut > 0 and kept[cut - 1][0] is None and kept[cut - 1][1][0].strip().startswith("#"):
            cut -= 1
        tables = [line for _, chunk in kept[cut:] for line in chunk] + tables
        del kept[cut:]

    out = [line for _, chunk in kept for line in chunk]
    if tables and out and out[-1].strip():
        out.append("")
    text = toml_edit.join_lines(out + tables, newline)

    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"refusing to write invalid TOML to {CONFIG_PATH}: {exc}") from exc
    expected_show_user = show_user if show_user is not None else tomllib.loads(existing).get("show_user", True)
    if parsed.get("enabled") != enabled or parsed.get("show_user", True) != expected_show_user:
        raise ConfigError(f"refusing to write {CONFIG_PATH}: managed keys did not round-trip")

    toml_edit.atomic_write_text(CONFIG_PATH, text, 0o644, preserve_mode=True)


def _load_secret_value(path: Path, key: str) -> str | None:
    return toml_edit.load_secret_value(path, key)


def _save_secret_value(path: Path, key: str, value: str) -> None:
    """Set one `KEY=value` in a provider credential file, keeping the rest.

    Delegates to toml_edit.save_secret_value, the writer the GNOME settings
    server shares: locked, CRLF-preserving, atomic, mode 0600.  Only a missing
    file starts from the header; any other read failure raises ConfigError and
    leaves the file untouched.
    """
    try:
        toml_edit.save_secret_value(path, key, value)
    except (toml_edit.SecretFileUnreadable, ValueError) as exc:
        raise ConfigError(str(exc)) from exc


def _maybe_prompt_for_provider_secret(console: Console, meta: ProviderMeta) -> None:
    if not meta.secret_key or not meta.secret_path or not meta.secret_label:
        return

    existing = _load_secret_value(meta.secret_path, meta.secret_key)
    if existing:
        if not Confirm.ask(
            f"  Update saved {meta.secret_label}?",
            default=False,
        ):
            return
    else:
        if not Confirm.ask(
            f"  Enter {meta.secret_label} now?",
            default=True,
        ):
            return

    value = Prompt.ask(
        f"  {meta.secret_key}",
        password=True,
    ).strip()
    if not value:
        console.print("  [yellow]Skipped empty secret.[/]")
        return

    try:
        _save_secret_value(meta.secret_path, meta.secret_key, value)
    except (ConfigError, OSError) as exc:
        console.print(f"  [red]✗[/] {exc}")
        return
    console.print(f"  [green]✓ saved[/] [dim]{meta.secret_path}[/]")


def _maybe_prompt_for_go_accounts(console: Console) -> None:
    """Prompt for one or more OpenCode Go keys, each with a card title."""
    from go_accounts import (
        GO_CONFIG_PATH,
        MAX_ACCOUNTS,
        account_titles,
        check_title,
        load_saved_accounts,
        save_go_accounts,
    )

    try:
        saved = load_saved_accounts()
    except (OSError, UnicodeDecodeError) as exc:
        console.print(f"  [red]✗[/] could not read go.conf: {exc}")
        return
    if saved:
        console.print(
            f"  [dim]Saved OpenCode Go accounts: {', '.join(account_titles(saved))}[/]"
        )

    if not Confirm.ask(
        "  Replace all saved OpenCode Go API keys? "
        "(opencode auth.json is used when none are saved)",
        default=False,
    ):
        return

    accounts: list[dict] = []
    console.print(
        "  [dim]Enter each API key and a title. Leave the key blank to finish.[/]"
    )
    while len(accounts) < MAX_ACCOUNTS:
        number = len(accounts) + 1
        used_keys = {account["key"] for account in accounts}
        while True:
            key = Prompt.ask(
                f"  API key {number}", password=True, default="", show_default=False
            ).strip()
            if not key:
                break
            if key in used_keys:
                console.print("  [red]✗[/] this API key is already entered")
                continue
            try:
                toml_edit.check_secret_value(key)
            except ValueError as exc:
                console.print(f"  [red]✗[/] {exc}")
                continue
            break
        if not key:
            break
        # Same first-free default as the display layer, so leaving it blank
        # never creates a duplicate title.
        default_title = account_titles(
            [*accounts, {"title": "", "index": number}]
        )[-1]
        used = {account["title"] for account in accounts}
        while True:
            try:
                title = check_title(
                    Prompt.ask(f"  Title {number}", default=default_title)
                ) or default_title
                if title in used:
                    raise ValueError(f"title already used: {title}")
                break
            except ValueError as exc:
                console.print(f"  [red]✗[/] {exc}")
        accounts.append({"key": key, "title": title})

    if not accounts and not saved:
        console.print("  [yellow]No change.[/]")
        return
    if not accounts and not Confirm.ask(
        "  Remove all saved OpenCode Go accounts?", default=False
    ):
        console.print("  [yellow]No change.[/]")
        return

    try:
        save_go_accounts(accounts)
    except (ConfigError, OSError, ValueError) as exc:
        console.print(f"  [red]✗[/] {exc}")
        return
    console.print(f"  [green]✓ saved[/] [dim]{GO_CONFIG_PATH}[/]")


def _maybe_prompt_for_codex_accounts(console: Console) -> None:
    """Prompt for one or more Codex access tokens, each with a card title."""
    from codex_accounts import (
        CODEX_CONFIG_PATH,
        MAX_ACCOUNTS,
        account_titles,
        check_title,
        credential_snapshot,
        load_saved_accounts,
        public_accounts,
        save_codex_accounts,
    )

    try:
        saved = load_saved_accounts()
    except (OSError, UnicodeDecodeError) as exc:
        console.print(f"  [red]✗[/] could not read codex.conf: {exc}")
        return
    if saved:
        console.print(
            f"  [dim]Saved Codex accounts: {', '.join(account_titles(saved))}[/]"
        )
    # The page-style stale guard: a save is refused when the list the user saw
    # is no longer the list on disk.  The credential snapshot is checked again
    # INSIDE the save's file lock, because a rotation keeps the public list
    # unchanged and can land while this prompt is open.
    expected = public_accounts(saved)
    expected_credentials = credential_snapshot(saved)

    if not Confirm.ask(
        "  Replace all saved Codex access tokens? "
        "(the browser sign-in is used when none are saved)",
        default=False,
    ):
        return

    accounts: list[dict] = []
    console.print(
        "  [dim]Enter each access token and a title. Leave the access token "
        "blank to finish.[/]"
    )
    console.print(
        "  [dim]The access token is tokens.access_token from ~/.codex/auth.json "
        "or a ChatGPT session; the refresh token is optional but renews the "
        "access token when it expires.[/]"
    )
    while len(accounts) < MAX_ACCOUNTS:
        number = len(accounts) + 1
        used_tokens = {account["key"] for account in accounts}
        while True:
            token = Prompt.ask(
                f"  Access token {number}", password=True, default="", show_default=False
            ).strip()
            if not token:
                break
            if token in used_tokens:
                console.print("  [red]✗[/] this access token is already entered")
                continue
            try:
                toml_edit.check_secret_value(token)
            except ValueError as exc:
                console.print(f"  [red]✗[/] {exc}")
                continue
            break
        if not token:
            break
        while True:
            refresh = Prompt.ask(
                f"  Refresh token {number} (optional)",
                password=True,
                default="",
                show_default=False,
            ).strip()
            if not refresh:
                break
            try:
                toml_edit.check_secret_value(refresh)
            except ValueError as exc:
                console.print(f"  [red]✗[/] {exc}")
                continue
            break
        # Same first-free default as the display layer, so leaving it blank
        # never creates a duplicate title.
        default_title = account_titles([
            *accounts, {"title": "", "index": number}
        ])[-1]
        used = {account["title"] for account in accounts}
        while True:
            try:
                title = check_title(
                    Prompt.ask(f"  Title {number}", default=default_title)
                ) or default_title
                if title in used:
                    raise ValueError(f"title already used: {title}")
                break
            except ValueError as exc:
                console.print(f"  [red]✗[/] {exc}")
        accounts.append({"key": token, "refresh_token": refresh, "title": title})

    if not accounts and not saved:
        console.print("  [yellow]No change.[/]")
        return
    if not accounts and not Confirm.ask(
        "  Remove all saved Codex accounts?", default=False
    ):
        console.print("  [yellow]No change.[/]")
        return

    # The prompt can stay open for minutes.  A background refresh may have
    # rotated tokens in the meantime; overwriting it with the values read
    # before the prompt would consume the single-use refresh token for
    # nothing.  Refuse to save in that case (the expected list below also
    # covers title/index changes).
    try:
        current = load_saved_accounts()
    except (OSError, UnicodeDecodeError) as exc:
        console.print(f"  [red]✗[/] could not re-read codex.conf: {exc}")
        return
    if credential_snapshot(current) != expected_credentials:
        console.print(
            "  [red]✗[/] codex.conf changed while you were entering accounts; "
            "re-run setup."
        )
        return

    # Re-entering an unchanged account keeps its immutable card id and its
    # ChatGPT account id, and a blank refresh field does not clear a saved
    # refresh token for the same access token.  The two credentials are
    # matched separately: one account's access token combined with another
    # account's refresh token belongs to neither and is refused instead of
    # being silently merged into one of them.
    def carry_saved(entry: dict, position: int) -> dict:
        refresh = str(entry.get("refresh_token") or "")
        by_access = next(
            (item for item in saved if item.get("key") == entry.get("key")), None
        )
        by_refresh = next(
            (item for item in saved if refresh and item.get("refresh_token") == refresh),
            None,
        )
        if (
            by_access is not None
            and by_refresh is not None
            and by_access is not by_refresh
        ):
            raise ValueError(
                f"account {position}: this access token and refresh token "
                "belong to different saved accounts; fix or clear one of them"
            )
        match = by_access if by_access is not None else by_refresh
        if match is None:
            return entry
        merged = dict(entry)
        if not merged.get("id"):
            merged["id"] = match.get("id", "")
        if not merged.get("account_id"):
            merged["account_id"] = match.get("account_id", "")
        if not merged.get("refresh_token") and match.get("refresh_token"):
            merged["refresh_token"] = match["refresh_token"]
        return merged

    try:
        prepared = [
            carry_saved(entry, number)
            for number, entry in enumerate(accounts, 1)
        ]
    except ValueError as exc:
        console.print(f"  [red]✗[/] {exc}")
        return

    try:
        save_codex_accounts(
            prepared,
            expected=expected,
            expected_credentials=expected_credentials,
        )
    except (ConfigError, OSError, ValueError) as exc:
        console.print(f"  [red]✗[/] {exc}")
        return
    console.print(f"  [green]✓ saved[/] [dim]{CODEX_CONFIG_PATH}[/]")


def _maybe_prompt_for_claude_accounts(console: Console) -> None:
    """Prompt for one or more Claude session keys, each with a card title."""
    from rich.markup import escape

    from claude_accounts import (
        CLAUDE_CONFIG_PATH,
        MAX_ACCOUNTS,
        account_titles,
        check_title,
        layout_accounts,
        load_saved_accounts,
        save_claude_accounts,
    )

    try:
        saved = load_saved_accounts()
    except (OSError, UnicodeDecodeError) as exc:
        console.print(f"  [red]✗[/] could not read claude.conf: {exc}")
        return
    # The snapshot this prompt displayed.  Saving with it refuses the write if
    # another session replaced the credential while the user was answering.
    expected = layout_accounts(saved)
    if saved:
        titles = ", ".join(escape(title) for title in account_titles(saved))
        console.print(f"  [dim]Saved Claude accounts: {titles}[/]")

    if not Confirm.ask(
        "  Replace all saved Claude session keys? "
        "(the signed-in browser account is used when none are saved)",
        default=False,
    ):
        return

    accounts: list[dict] = []
    console.print(
        "  [dim]Enter each session key and a title. Leave the key blank to finish.[/]"
    )
    while len(accounts) < MAX_ACCOUNTS:
        number = len(accounts) + 1
        used_keys = {account["key"] for account in accounts}
        while True:
            key = Prompt.ask(
                f"  Session key {number}",
                password=True,
                default="",
                show_default=False,
            ).strip()
            if not key:
                break
            if key in used_keys:
                console.print("  [red]✗[/] this session key is already entered")
                continue
            try:
                toml_edit.check_secret_value(key)
            except ValueError as exc:
                console.print(f"  [red]✗[/] {exc}")
                continue
            break
        if not key:
            break
        # Same first-free default as the display layer, so leaving it blank
        # never creates a duplicate title.
        default_title = account_titles(
            [*accounts, {"title": "", "index": number}]
        )[-1]
        used = {account["title"] for account in accounts}
        while True:
            try:
                title = check_title(
                    Prompt.ask(f"  Title {number}", default=default_title)
                ) or default_title
                if title in used:
                    raise ValueError(f"title already used: {escape(title)}")
                break
            except ValueError as exc:
                console.print(f"  [red]✗[/] {exc}")
        accounts.append({"key": key, "title": title})

    if not accounts and not saved:
        console.print("  [yellow]No change.[/]")
        return
    if not accounts and not Confirm.ask(
        "  Remove all saved Claude accounts?", default=False
    ):
        console.print("  [yellow]No change.[/]")
        return

    try:
        save_claude_accounts(accounts, expected=expected)
    except (ConfigError, OSError, ValueError) as exc:
        console.print(f"  [red]✗[/] {exc}")
        return
    console.print(f"  [green]✓ saved[/] [dim]{CLAUDE_CONFIG_PATH}[/]")


def _maybe_prompt_for_gemini_labels(console: Console) -> None:
    """Prompt for the optional Gemini plan and user labels in gemini.conf."""
    from rich.markup import escape

    from providers.antigravity import CONFIG_PATH, load_gemini_config

    saved = load_gemini_config()
    plan = saved.get("GEMINI_PLAN") or ""
    user = saved.get("GEMINI_USER") or ""
    if plan or user:
        console.print(
            f"  [dim]Saved Gemini labels: plan {escape(plan) or '—'}, user {escape(user) or '—'}[/]"
        )
    if not Confirm.ask(
        "  Set the Gemini plan and user labels? (agy does not report them)",
        default=False,
    ):
        return

    console.print("  [dim]Press Enter to keep the saved value, or type - to remove it.[/]")
    values: dict[str, str] = {}
    for key, label, current in (
        ("GEMINI_PLAN", "Plan (e.g. Pro)", plan),
        ("GEMINI_USER", "User (e.g. your email)", user),
    ):
        # No Rich default: Rich returns the default for an empty answer, so
        # the saved value is shown in the question and kept here instead.
        question = f"  {label}" + (f" [dim]\\[saved: {escape(current)}][/]" if current else "")
        while True:
            value = Prompt.ask(
                question, default="", show_default=False, console=console
            ).strip()
            if value == "-":
                value = ""
            elif not value:
                value = current
            try:
                # The settings page uses the same rules.
                toml_edit.check_label_value(value)
            except ValueError as exc:
                console.print(f"  [red]✗[/] {escape(str(exc))}")
                continue
            break
        values[key] = value

    if values == {"GEMINI_PLAN": plan, "GEMINI_USER": user}:
        console.print("  [yellow]No change.[/]")
        return
    try:
        toml_edit.save_secret_values(CONFIG_PATH, values)
    except (toml_edit.SecretFileUnreadable, ValueError, OSError) as exc:
        console.print(f"  [red]✗[/] {exc}")
        return
    console.print(f"  [green]✓ saved[/] [dim]{CONFIG_PATH}[/]")


def run_setup() -> int:
    """Interactive picker for enabled providers. Writes config.toml and returns 0."""
    console = Console()
    console.print()
    console.rule("[bold]agent-quota setup[/]")
    console.print(
        "Pick which providers to monitor. Subscription and rate-limit providers are listed first. Re-run "
        "[cyan]agent-quota setup[/] later to change.\n"
    )

    try:
        _check_config_writable()
    except ConfigError as exc:
        console.print(f"[red]✗[/] {exc}")
        return 1

    # Fresh read, not the run's snapshot: this is the file about to be modified.
    snapshot = _read_config_snapshot()
    existing_cfg = snapshot.data or {}
    # Same rule as load_config: only a list counts as a provider selection (a
    # string would turn the `key in existing` defaults into substring tests).
    configured = existing_cfg.get("enabled")
    existing = (
        [item for item in configured if isinstance(item, str)]
        if isinstance(configured, list) and configured
        else list(PROVIDER_META)
    )
    existing_show_user = snapshot.show_user()
    enabled: list[str] = []
    for key, meta in PROVIDER_META.items():
        name = meta.name
        desc = meta.desc
        console.print(f"  [bold]{name:<8}[/]  [dim]{desc}[/]")
        if Confirm.ask(f"  Enable {name}?", default=key in existing):
            enabled.append(key)
            if key == "go":
                _maybe_prompt_for_go_accounts(console)
            elif key == "codex":
                _maybe_prompt_for_codex_accounts(console)
            elif key == "claude":
                _maybe_prompt_for_claude_accounts(console)
            elif key == "gemini":
                _maybe_prompt_for_gemini_labels(console)
            else:
                _maybe_prompt_for_provider_secret(console, meta)
        console.print()

    if not enabled:
        console.print("[yellow]No providers selected — config not saved.[/]")
        return 1

    show_user = Confirm.ask(
        "  Show user column in terminal table?",
        default=existing_show_user,
    )
    try:
        save_config(enabled, show_user=show_user)
    except ConfigError as exc:
        console.print(f"[red]✗[/] {exc}")
        return 1
    except OSError as exc:  # unwritable directory, read-only mount, full disk
        console.print(f"[red]✗[/] {CONFIG_PATH} could not be written ({exc.strerror or exc}). Nothing was saved.")
        return 1
    console.print(f"[green]✓ saved[/] [dim]{CONFIG_PATH}[/]")
    return 0


def _resolve_keys(
    args, all_providers: dict[str, _Provider], snapshot: _ConfigSnapshot | None = None
) -> list[str] | None:
    """Decide which provider keys to run for this invocation.

    Precedence: --only > config.toml > interactive setup prompt > all providers.
    Returns None if user input is invalid (caller exits 2).  config.toml is
    read once (or taken from `snapshot` / the enclosing run's scope).
    """
    with _config_scope(snapshot):
        return _resolve_keys_in_scope(args, all_providers)


def _resolve_keys_in_scope(args, all_providers: dict[str, _Provider]) -> list[str] | None:
    # An unreadable config.toml must never silently fall back to defaults, so
    # say why on stderr (also with --only, which still reads show_user from it).
    problem = _current_config().problem
    if problem:
        sys.stderr.write(f"agent-quota: {problem}; ignoring it.\n")

    if args.only:
        keys = [k.strip().lower() for k in args.only.split(",") if k.strip()]
        unknown = [k for k in keys if k not in all_providers]
        if unknown:
            sys.stderr.write(f"Unknown provider(s): {', '.join(unknown)}\n")
            sys.stderr.write(f"Known: {', '.join(all_providers)}\n")
            return None
        return keys

    cfg = load_config()
    if cfg is not None:
        keys = [k for k in cfg["enabled"] if k in all_providers]
        if keys:
            return keys

    # No --only and no usable config. Offer to set up if interactive; otherwise
    # fall back to running everything so cron/pipe usage still works.
    if sys.stdin.isatty() and sys.stdout.isatty():
        if cfg is not None:
            notice = "No usable providers in config"
        elif CONFIG_PATH.exists() and load_config_raw() is None:
            notice = "Could not read config"
        elif CONFIG_PATH.exists():
            notice = "No providers enabled in config"
        else:
            notice = "No agent-quota config at"
        Console().print(f"[yellow]{notice}[/] [dim]{CONFIG_PATH}[/]")
        if Confirm.ask("Run setup now?", default=True):
            run_setup()  # save_config refreshes the scope's snapshot if it wrote
            cfg = load_config()
            if cfg and cfg.get("enabled"):
                return [k for k in cfg["enabled"] if k in all_providers]

    return list(all_providers)


# ===== Error classification =====

_AUTH_HINTS = (
    "403",
    "401",
    "404",
    "unauthorized",
    "forbidden",
    "cookie",
    "token",
    "lastactiveorg",
    "api key",
    "chatgpt accounts",
    "not signed in",
)

# Markers that pin a message to net_err even when it also contains an auth
# hint above (e.g. a "404" caused by an API shape change, not credentials).
_NET_HINTS = (
    "endpoint unavailable",
    # Gemini: a CLI safety check, not a credential problem ("token" above).
    "reported token use",
)


def _classify(exc: Exception) -> str:
    msg = str(exc).lower()
    if any(h in msg for h in _NET_HINTS):
        return "net_err"
    return "auth_err" if any(h in msg for h in _AUTH_HINTS) else "net_err"


# ===== Fetch orchestration =====


def _select_cache_event(
    key: str, events: list[common.CacheEvent]
) -> common.CacheEvent | None:
    """Pick the cache file that fed this provider card.

    A provider fetch can touch several caches: Copilot reads `copilot_user`
    (username metadata, one-hour lifetime) before its usage cache. Events from
    the same provider are filtered by name; the last one is the data the card
    renders. Auxiliary `*_user` caches are excluded.
    """
    candidates = [
        event
        for event in events
        if not event.name.endswith("_user")
        and (
            event.name == key
            or event.name.startswith(key + ":")
            or event.name.startswith(key + "_")
            or event.name.startswith(key + "-")
        )
    ]
    return candidates[-1] if candidates else None


def fetch_one(
    key: str, prov: _Provider, browsers: list[str] | None
) -> list[ProviderStatus]:
    # Drop events from any earlier synchronous fetch on this thread, so this
    # card can only report a cache its own fetch touched.
    common.take_cache_events()
    status = ProviderStatus(key=key, name=prov.name, mode=prov.mode)
    try:
        raw = prov.fetch(browsers)
    except Exception as exc:
        # Nothing usable came back, so any cache event from this thread is not
        # the card's data source.
        common.take_cache_events()
        status.state = _classify(exc)
        status.error = redact_secrets(str(exc).splitlines()[0])[:120]
        return [status]

    cache_event = _select_cache_event(key, common.take_cache_events())
    raw_items = raw if isinstance(raw, list) else [raw]
    statuses: list[ProviderStatus] = []
    for raw_item in raw_items:
        item_status = ProviderStatus(key=key, name=prov.name, mode=prov.mode)
        # Zen workspace workers return the cache event of their own thread.
        event = raw_item.get("_cache_event") if isinstance(raw_item, dict) else None
        item_status.cache = event if isinstance(event, common.CacheEvent) else cache_event
        identity = raw_item.get("identity") if isinstance(raw_item, dict) else None
        if isinstance(identity, dict):
            item_status.workspace_id = str(identity.get("workspace_id") or "")
            item_status.identity = dict(identity)
            item_status.account = bool(identity.get("account"))
        raw_error = raw_item.get("_error") if isinstance(raw_item, dict) else None
        if isinstance(raw_error, dict):
            # One account failed while the others answered: keep its card and
            # show the reason instead of dropping it from the list.
            message = str(raw_error.get("message") or "fetch failed")
            hint = raw_error.get("state")
            item_status.state = (
                hint if hint in ("auth_err", "net_err") else _classify(RuntimeError(message))
            )
            item_status.error = redact_secrets(message.splitlines()[0])[:120]
            identity = item_status.identity or {}
            item_status.source = str(
                raw_item.get("source") or identity.get("source") or ""
            )
            if prov.plan:
                item_status.plan = prov.plan(raw_item)
            if prov.user:
                item_status.user = prov.user(raw_item)
            statuses.append(item_status)
            continue
        try:
            item_status.metrics = _apply_provider_constraints(prov.adapt(raw_item))
            if isinstance(raw_item, dict):
                identity = raw_item.get("identity") or {}
                item_status.workspace_id = str(identity.get("workspace_id") or "")
                if isinstance(identity, dict):
                    item_status.identity = dict(identity)
                    item_status.account = bool(identity.get("account"))
                item_status.source = str(
                    raw_item.get("source")
                    or identity.get("source")
                    or {
                        "zai": "api",
                        "gemini": "agy cli",
                        "go": "official api",
                        "zen": "browser",
                        "openrouter": "api",
                        "deepseek": "api",
                    }.get(key, "")
                )
            if prov.plan:
                item_status.plan = prov.plan(raw_item)
            if prov.user:
                item_status.user = prov.user(raw_item)
        except Exception as exc:
            item_status.state = "net_err"
            item_status.error = redact_secrets(f"adapter: {exc}")[:120]
            # Keep the title and user label when the metric parser fails.
            try:
                if prov.plan:
                    item_status.plan = prov.plan(raw_item)
                if prov.user:
                    item_status.user = prov.user(raw_item)
            except Exception:
                pass
        statuses.append(item_status)

    return statuses


PROVIDER_FETCH_TIMEOUT = 30.0
_UPDATING_STALE_SECONDS = 5.0
_IN_FLIGHT_FUTURES: dict[tuple[str, object], Future[list[ProviderStatus]]] = {}
_IN_FLIGHT_LOCK = threading.Lock()


def _submit_provider(
    fn: Callable[..., list[ProviderStatus]], *args: object
) -> Future[list[ProviderStatus]]:
    """Run a provider fetch on a daemon thread so a hung call cannot block exit."""
    fut: Future[list[ProviderStatus]] = Future()

    def _run() -> None:
        if not fut.set_running_or_notify_cancel():
            return
        try:
            fut.set_result(fn(*args))
        except BaseException as exc:
            fut.set_exception(exc)

    threading.Thread(target=_run, daemon=True).start()
    return fut


def _iter_updating_markers(key: str) -> list[Path]:
    markers: list[Path] = []
    try:
        for pattern in (f"{key}.updating", f"{key}[-:_]*.updating"):
            markers.extend(common.CACHE_DIR.glob(pattern))
    except OSError:
        pass
    return markers


def _snapshot_updating_markers(providers: dict[str, _Provider]) -> dict[Path, int]:
    """Record existing .updating markers and their mtime_ns before a fetch round."""
    snapshot: dict[Path, int] = {}
    for key in providers:
        for marker in _iter_updating_markers(key):
            try:
                snapshot[marker] = marker.stat().st_mtime_ns
            except OSError:
                pass
    return snapshot


def _clear_updating_markers(
    key: str,
    *,
    started_at: float | None = None,
    pre_existing: Mapping[Path, int] | None = None,
    now: float | None = None,
) -> None:
    """Remove cache .updating markers owned by a timed-out provider fetch.

    Preserves markers that belong to another active process:
    - a fresh marker (< _UPDATING_STALE_SECONDS old) that already existed before
      this fetch round started and was never modified by this round, or
    - a marker refreshed within the last _UPDATING_STALE_SECONDS by another
      process after this round ran past the stale threshold.
    """
    current_time = time.time() if now is None else now
    try:
        for marker in _iter_updating_markers(key):
            try:
                stat = marker.stat()
            except OSError:
                continue
            age = current_time - stat.st_mtime
            if (
                pre_existing is not None
                and pre_existing.get(marker) == stat.st_mtime_ns
                and age < _UPDATING_STALE_SECONDS
            ):
                continue
            if (
                started_at is not None
                and (current_time - started_at) >= _UPDATING_STALE_SECONDS
                and age < _UPDATING_STALE_SECONDS
            ):
                continue
            marker.unlink(missing_ok=True)
    except OSError:
        pass


def fetch_all(
    providers: dict[str, _Provider],
    browsers: list[str] | None,
    provider_browsers: dict[str, list[str]] | None = None,
    timeout: float | None = PROVIDER_FETCH_TIMEOUT,
) -> list[ProviderStatus]:
    """Fetch every provider; ``provider_browsers`` overrides ``browsers`` per key.

    Note: Python threads cannot be forcibly terminated from user space.  In
    long-running ``--watch`` mode, ``_IN_FLIGHT_FUTURES`` reuses an existing
    in-flight daemon thread per hung provider so repeated timeouts never
    accumulate extra threads.
    """
    provider_browsers = provider_browsers or {}
    # Publish the deadline for providers that fan out internally (see
    # common.ACTIVE_PROVIDER_TIMEOUT).
    common.ACTIVE_PROVIDER_TIMEOUT = timeout
    started_at = time.time()
    pre_existing = _snapshot_updating_markers(providers)
    results: dict[str, list[ProviderStatus]] = {}
    futs: dict[Future[list[ProviderStatus]], str] = {}
    for k, p in providers.items():
        flight_key = (k, p.fetch)
        with _IN_FLIGHT_LOCK:
            existing = _IN_FLIGHT_FUTURES.get(flight_key)
            if existing is not None and existing.done():
                _IN_FLIGHT_FUTURES.pop(flight_key, None)
                existing = None
        if existing is not None:
            fut = existing
        else:
            fut = _submit_provider(
                fetch_one, k, p, provider_browsers.get(k, browsers)
            )
        futs[fut] = k

    try:
        for fut in as_completed(futs, timeout=timeout):
            k = futs[fut]
            results[k] = fut.result()
            with _IN_FLIGHT_LOCK:
                flight_key = (k, providers[k].fetch)
                if _IN_FLIGHT_FUTURES.get(flight_key) is fut:
                    _IN_FLIGHT_FUTURES.pop(flight_key, None)
    except TimeoutError:
        pass

    for fut, k in futs.items():
        if k in results:
            continue
        prov = providers[k]
        flight_key = (k, prov.fetch)
        if fut.done():
            with _IN_FLIGHT_LOCK:
                if _IN_FLIGHT_FUTURES.get(flight_key) is fut:
                    _IN_FLIGHT_FUTURES.pop(flight_key, None)
            try:
                results[k] = fut.result()
                continue
            except Exception as exc:
                results[k] = [
                    ProviderStatus(
                        key=k,
                        name=prov.name,
                        mode=prov.mode,
                        state=_classify(exc),
                        error=str(exc).splitlines()[0][:120],
                    )
                ]
                continue
        with _IN_FLIGHT_LOCK:
            _IN_FLIGHT_FUTURES[flight_key] = fut
        _clear_updating_markers(
            k, started_at=started_at, pre_existing=pre_existing
        )
        results[k] = [
            ProviderStatus(
                key=k,
                name=prov.name,
                mode=prov.mode,
                state="net_err",
                error=f"Timed out after {timeout:g}s",
            )
        ]

    common.ACTIVE_PROVIDER_TIMEOUT = None
    return [status for key in providers for status in results[key]]


def _parse_provider_browsers(
    values: list[str] | None, all_providers: dict[str, _Provider]
) -> dict[str, list[str]] | None:
    """Parse repeated ``KEY=NAME`` values; ``None`` means a malformed entry."""
    result: dict[str, list[str]] = {}
    for value in values or []:
        key, sep, browser = value.partition("=")
        key, browser = key.strip(), browser.strip()
        if not sep or not browser or key not in all_providers:
            return None
        result.setdefault(key, []).append(browser)
    return result


# ===== Rendering =====

_STATE_STYLE = {"ok": "green", "auth_err": "red", "net_err": "yellow"}
_STATE_LABEL = {"ok": "OK", "auth_err": "Auth Err", "net_err": "Net Err"}


class _UsageBar:
    """Full-width progress bar with the metric value overlaid in the centre."""

    def __init__(
        self,
        pct: float,
        value: str,
        is_remaining: bool = False,
        muted: bool = False,
        insufficient: bool = False,
    ) -> None:
        self.pct = max(0.0, min(100.0, pct))
        self.value = value
        self.is_remaining = is_remaining
        self.muted = muted
        self.insufficient = insufficient

    def _color(self, is_remaining: bool = False) -> str:
        if self.insufficient:
            return "grey35"
        if self.muted:
            return "#6f8f78"
        # The same rule the popup gauges and the top-bar icon follow: a
        # spend-based bar is inverted first, so a nearly spent balance reads
        # red instead of comfortably green.
        return _STATE_COLOR[metric_state(self.pct, is_remaining)]

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> RenderResult:
        width = options.max_width
        if width <= 0:
            yield Text("")
            return
        filled = int(self.pct / 100 * width + 0.5)
        text = self.value[:width]
        text_start = (width - len(text)) // 2
        text_end = text_start + len(text)
        color = self._color(self.is_remaining)

        text_color_on_filled = "black" if color == "yellow" else "white"
        if self.insufficient:
            text_color_on_filled = "grey70"
        result = Text()
        for i in range(width):
            char = text[i - text_start] if text_start <= i < text_end else " "
            if i < filled:
                result.append(char, style=f"bold {text_color_on_filled} on {color}")
            else:
                result.append(char, style=f"bold {color} on grey23")
        yield result

    def __rich_measure__(
        self, console: Console, options: ConsoleOptions
    ) -> Measurement:
        # Floor needs to be high enough that the bar still reads as a bar even
        # when options.max_width is small or 0 (which happens during the first
        # measure pass in Live mode). Returning Measurement(0, 0) here would
        # collapse the column and make the bar disappear.
        minimum = max(len(self.value) + 4, 12)
        maximum = max(minimum, options.max_width)
        return Measurement(minimum, maximum)


def _usage_cell(metric: Metric):
    if metric.pct is None:
        return Text(metric.value, style="grey35" if metric.insufficient else "")
    return _UsageBar(
        metric.pct,
        metric.value,
        metric.is_remaining,
        metric.muted,
        metric.insufficient,
    )


class _WindowUsageLine:
    """Single-line usage bar/value with window label on the left."""

    def __init__(self, metric: Metric, label_width: int) -> None:
        self.metric = metric
        self.label_width = max(0, label_width)

    def __rich_console__(
        self, console: Console, options: ConsoleOptions
    ) -> RenderResult:
        width = options.max_width
        if width <= 0:
            yield Text("")
            return

        label_width = min(self.label_width, max(0, width - 1))
        bar_width = max(0, width - label_width - 1)

        # Left side: label (right-justified within its width)
        label = self.metric.label
        if label_width > 0 and len(label) > label_width:
            label = label[: max(1, label_width - 1)] + "…"
        label = label.rjust(label_width)
        left = Text(label, style="dim")

        # Right side: bar/value into the allocated bar width
        if bar_width <= 0:
            right = Text("")
        elif self.metric.pct is None:
            value = self.metric.value
            if len(value) > bar_width:
                value = value[: max(0, bar_width - 1)] + "…" if bar_width >= 2 else "…"
            right = Text(value, style="grey35" if self.metric.insufficient else "")
            if len(right.plain) < bar_width:
                right.append(" " * (bar_width - len(right.plain)))
        else:
            bar = _UsageBar(
                self.metric.pct,
                self.metric.value,
                self.metric.is_remaining,
                self.metric.muted,
                self.metric.insufficient,
            )
            bar_iter = bar.__rich_console__(
                console, options.update(max_width=bar_width)
            )
            bar_text = next(iter(bar_iter), Text(""))
            # _UsageBar always yields a single Text.
            right = bar_text if isinstance(bar_text, Text) else Text(str(bar_text))
            if len(right.plain) < bar_width:
                right.append(" " * (bar_width - len(right.plain)))

        result = Text()
        if label_width > 0:
            result.append_text(left)
            result.append(" ")
        result.append_text(right)
        yield result

    def __rich_measure__(
        self, console: Console, options: ConsoleOptions
    ) -> Measurement:
        bar_min = (
            max(len(self.metric.value) + 4, 12)
            if self.metric.pct is not None
            else min(max(len(self.metric.value), 4), 12)
        )
        minimum = bar_min + (1 + self.label_width if self.label_width else 0)
        maximum = max(minimum, options.max_width)
        return Measurement(minimum, maximum)


def _render_table(
    statuses: list[ProviderStatus],
    *,
    title: str,
    label_header: str,
    value_header: str,
    show_user: bool = True,
) -> Table:
    label_width = min(
        12, max((len(m.label) for s in statuses for m in s.metrics), default=0)
    )
    table = Table(
        title=title,
        title_style="bold",
        show_header=True,
        header_style="bold cyan",
        expand=True,
    )
    # vertical="middle" lets the single-line Provider/Plan/User/Reset cells sit
    # centered next to multi-line Usage cells when a provider has
    # multiple metrics (e.g. Claude's 5h + 7d).
    table.add_column(
        Text("Provider", justify="center"), no_wrap=True, vertical="middle"
    )
    table.add_column(Text("Plan", justify="center"), no_wrap=True, vertical="middle")
    if show_user:
        table.add_column(Text("User", justify="center"), no_wrap=True, vertical="middle")
    # Custom Text header so we can center "Usage" without setting
    # justify="center" on the column itself — that would shrink the _UsageBar
    # to its measured minimum and pad around it instead of filling the column.
    table.add_column(
        Text(value_header, justify="center"),
        no_wrap=True,
        ratio=1,
        min_width=14,
        overflow="ellipsis",
        vertical="middle",
    )
    table.add_column(Text("Reset", justify="right"), no_wrap=True, vertical="middle")

    last_idx = len(statuses) - 1

    for s_idx, s in enumerate(statuses):
        end_section = s_idx != last_idx
        state = Text(_STATE_LABEL[s.state], style=_STATE_STYLE[s.state])

        if s.state != "ok":
            # Keep the provider name and add the saved account title, so two
            # failed "Work" cards from different providers stay distinguishable.
            # Text prevents bracket text in a user title from becoming markup.
            provider_label = Text(s.name)
            if s.account and s.plan:
                provider_label = Text(
                    f"{s.name} {s.plan}", style="dim", overflow="ellipsis"
                )
            row = [provider_label, state]
            if show_user:
                row.append("—")
            row.extend([Text(s.error or "(no detail)", style="dim"), "—"])
            table.add_row(*row, end_section=end_section)
            continue
        if not s.metrics:
            row = [s.name, s.plan or "Unknown"]
            if show_user:
                row.append(s.user or "—")
            row.extend([Text("no data", style="dim"), "—"])
            table.add_row(*row, end_section=end_section)
            continue

        # Pad name/status with leading blank lines so they land on the visual
        # middle row. For odd n this is the exact center; for even n it sits on
        # the lower of the two middle rows (Rich's vertical="middle" rounds
        # down on its own, which leaves the name stuck at the top).
        n = len(s.metrics)
        pad = "\n" * (n // 2)
        resets = Text("\n".join(m.reset for m in s.metrics))
        usage = Group(*(_WindowUsageLine(m, label_width) for m in s.metrics))
        name_cell = Text(pad + s.name)
        plan_cell = Text(pad + (s.plan or "Unknown"))
        row = [name_cell, plan_cell]
        if show_user:
            row.append(Text(pad + (s.user or "—")))
        row.extend([usage, resets])
        table.add_row(*row, end_section=end_section)
    return table


def _render_payg_table(statuses: list[ProviderStatus]) -> Table:
    table = Table(
        title="Pay-As-You-Go Quota",
        title_style="bold",
        show_header=True,
        header_style="bold cyan",
        expand=True,
    )
    table.add_column(
        Text("Provider", justify="center"), no_wrap=True, vertical="middle"
    )
    table.add_column(
        Text("Quota", justify="center"),
        ratio=1,
        min_width=14,
        overflow="ellipsis",
        vertical="middle",
    )

    last_idx = len(statuses) - 1
    for s_idx, s in enumerate(statuses):
        end_section = s_idx != last_idx
        provider = Text(s.name)
        if s.workspace_id and s.plan:
            provider.append(f"\n{s.plan}")
        if s.state != "ok":
            err_style = _STATE_STYLE[s.state]
            label = _STATE_LABEL[s.state]
            detail = s.error or "(no detail)"
            table.add_row(
                provider,
                Text(f"{label} — {detail}", style=err_style),
                end_section=end_section,
            )
            continue
        if not s.metrics:
            table.add_row(provider, Text("no data", style="dim"), end_section=end_section)
            continue
        # Single-metric providers (Zen today) just show the value; multi-metric
        # providers stack "<label>  <value>" lines so the label still
        # disambiguates rows.
        if len(s.metrics) == 1:
            quota_cell = Text(s.metrics[0].value)
        else:
            quota_cell = Text("\n".join(f"{m.label}  {m.value}" for m in s.metrics))
        table.add_row(provider, quota_cell, end_section=end_section)
    return table


def render_tables(statuses: list[ProviderStatus], *, show_user: bool = True):
    usage_statuses = [s for s in statuses if s.mode == "usage"]
    payg_statuses = [s for s in statuses if s.mode == "payg"]
    tables = []
    if usage_statuses:
        tables.append(
            _render_table(
                usage_statuses,
                title="Usage-Based Limits",
                label_header="Window",
                value_header="Usage / Remaining",
                show_user=show_user,
            )
        )
    if payg_statuses:
        tables.append(_render_payg_table(payg_statuses))
    if not tables:
        return _render_table(
            [],
            title="agent-quota",
            label_header="Window",
            value_header="Usage / Remaining",
            show_user=show_user,
        )
    if len(tables) == 1:
        return tables[0]
    return Group(*tables)


# Version of the machine-readable payload contract (see docs/state-file.md).
# Bump when a field changes meaning so external panels can detect the break.
STATE_SCHEMA_VERSION = 1


# Fields an identity block may export. Provider identity dicts are built by
# each adapter; copying them wholesale would make the payload's safety depend
# on every provider never adding a secret, so the contract names its fields.
_EXPORTED_IDENTITY_FIELDS = (
    "plan",
    "team_name",
    "organization_id",
    "organization_billing_type",
    "organization_rate_tier",
    "user_name",
    "account_name",
    "account_id",
    "source",
    "workspace_id",
    "key_fingerprint",
    "account_title",
    "account",
)


def _exported_identity(identity: Mapping[str, object]) -> dict[str, object]:
    """Whitelisted, redacted identity fields safe for the state file.

    `account` is a boolean flag (a saved multi-account card) and is kept as a
    boolean; every other exported field is a redacted string.
    """
    exported: dict[str, object] = {}
    for field in _EXPORTED_IDENTITY_FIELDS:
        value = identity.get(field)
        if field == "account":
            if isinstance(value, bool):
                exported[field] = value
        elif isinstance(value, str):
            exported[field] = redact_secrets(value)
    return exported


def _freshness_json(
    event: common.CacheEvent | None, now: float | None = None
) -> dict | None:
    """Freshness of the cache file that fed a card, as a JSON-safe record.

    `ttl_seconds` is the TTL the fetch actually applied (Gemini, OpenCode Go,
    OpenCode Zen: 120; a Go entry with errors: 15), so a panel never marks
    valid data stale. `None` means the fetch used no cache file at all.
    """
    if event is None:
        return None
    current = time.time() if now is None else now
    age = max(0.0, current - event.mtime)
    return {
        "file": event.path.name,
        "updated_at": datetime.fromtimestamp(event.mtime, timezone.utc).isoformat(),
        "age_seconds": round(age, 3),
        "ttl_seconds": event.ttl,
        "stale": age >= event.ttl,
    }


def _status_json(statuses: list[ProviderStatus]) -> dict:
    """Return a stable, dependency-free representation for desktop clients.

    Every metric carries its severity (`state`) and its normalized remaining
    percent, and the payload repeats the resolved thresholds in `display`, so
    a client never has to re-derive the polarity or the rules.

    `generated_at` (and its historical alias `updated_at`) is when this payload
    was built, not when the data was fetched; per-card `freshness` carries the
    underlying cache timestamps.
    """
    warning, critical = display_thresholds()
    thresholds = (warning, critical)
    generated_at = datetime.now(timezone.utc).isoformat()
    payload = {
        "schema_version": STATE_SCHEMA_VERSION,
        "generated_at": generated_at,
        "updated_at": generated_at,  # historical alias for generated_at
        "display": {
            "warning_threshold": warning,
            "critical_threshold": critical,
        },
        "statuses": [
            _status_card(status, thresholds) for status in statuses
        ],
    }
    # Final pass over every string in the payload, including metric text a
    # provider formatted from response data. Card fields are redacted above as
    # well; this makes the guarantee independent of future field additions.
    return _redact_json(payload)  # type: ignore[return-value]


def _text(value: object) -> str:
    """A provider-supplied text field coerced to str, then redacted."""
    return redact_secrets(value if isinstance(value, str) else str(value))


def _metric_pct(value: object) -> float | None:
    """A provider-supplied percentage as a finite float, or None."""
    if value is None:
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    # float() accepts "NaN", "Infinity" and "1e999"; none is a JSON number.
    return number if math.isfinite(number) else None


def _redact_json(value: object) -> object:
    """Redact every string in a JSON-shaped value, recursively."""
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, list):
        return [_redact_json(item) for item in value]
    if isinstance(value, dict):
        return {_text(key): _redact_json(item) for key, item in value.items()}
    return value


def _status_card(status: ProviderStatus, thresholds: tuple[int, int]) -> dict:
    """One provider card. Every text field passes through redact_secrets."""
    identity = _exported_identity(getattr(status, "identity", None) or {})
    metrics = []
    for metric in status.metrics:
        # A malformed (or hostile) percentage is treated as "no percentage"
        # instead of letting float() raise or escape into the payload.
        pct = _metric_pct(metric.pct)
        metrics.append(
            {
                "label": _text(metric.label),
                "value": _text(metric.value),
                "pct": pct,
                "state": metric_state(pct, metric.is_remaining, thresholds),
                "remaining": remaining_percent(pct, metric.is_remaining),
                "reset": _text(metric.reset),
                "is_remaining": metric.is_remaining,
                "muted": metric.muted,
                "insufficient": metric.insufficient,
                "pool": _text(metric.pool),
            }
        )
    return {
        "key": _text(status.key),
        "name": _text(status.name),
        "mode": _text(status.mode),
        "plan": _text(status.plan),
        "user": _text(status.user),
        "source": _text(status.source),
        "workspace_id": _text(status.workspace_id),
        "identity": identity,
        "account_id": identity.get("account_id", ""),
        "key_fingerprint": identity.get("key_fingerprint", ""),
        "account": bool(getattr(status, "account", False)),
        "state": _text(status.state),
        "error": _text(status.error),
        "freshness": _freshness_json(getattr(status, "cache", None)),
        "metrics": metrics,
    }


# ===== State file (DE-neutral panel integration) =====


class StateWriteError(Exception):
    """The state file could not be written; `str` names the path and the reason."""


def _state_target(path: str | os.PathLike) -> Path:
    """The state path as a writable file target, or a controlled error.

    `.` and `/` have an empty name and would otherwise raise a bare ValueError
    from `Path.with_name` before the CLI's error handling runs.
    """
    target = Path(path).expanduser()
    if not target.name:
        raise StateWriteError(
            f"{target}: not a state file path (is it a directory?)"
        )
    return target


def write_state_file(path: str | os.PathLike, payload: dict) -> None:
    """Atomically write `payload` as JSON to `path`.

    The payload is written to a temp file in the target directory and renamed
    over the target. A reader therefore always sees either the previous file or
    the new one in full, never a partial write, even while `--interval` mode
    rewrites the file every few seconds. The file is created with 0600 because
    the payload carries account identities (plan, user email, fingerprints).
    Raises StateWriteError when the target is unwritable; the temp file is
    removed and the previous file, if any, stays intact.
    """
    target = _state_target(path)
    directory = target.parent if str(target.parent) else Path(".")
    temp_name: str | None = None
    try:
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass  # mkstemp below re-raises a clearer error for the same problem
        fd, temp_name = tempfile.mkstemp(
            dir=directory, prefix=f".{target.name}.", suffix=".tmp"
        )
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, target)
        temp_name = None
        # Persist the rename itself, so a crash right after a write cannot
        # resurrect the previous file on reboot. Best effort: some filesystems
        # refuse to fsync a directory fd.
        try:
            dir_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except OSError as exc:
        raise StateWriteError(f"{target}: {exc.strerror or exc}") from exc
    finally:
        if temp_name is not None:
            try:
                os.unlink(temp_name)
            except OSError:
                pass


@contextmanager
def state_writer_lock(path: str | os.PathLike) -> Iterator[None]:
    """Hold an exclusive advisory lock next to the state file.

    Two writers would otherwise race and an older snapshot could replace a
    newer one. The lock file (`<state>.lock`) stays on disk after release:
    unlinking it would let a third process lock a new inode while another
    still holds the old one. Refuses immediately with StateWriteError when
    another writer holds the lock.
    """
    target = _state_target(path)
    lock_path = target.with_name(target.name + ".lock")
    directory = target.parent if str(target.parent) else Path(".")
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass  # os.open below reports the same problem with the lock path
    try:
        # POSIX-only module: import it where the lock is used, so CLI commands
        # that never write a state file keep working on non-POSIX platforms.
        import fcntl
    except ImportError as exc:
        raise StateWriteError(
            "state file locking is not supported on this platform"
        ) from exc
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as exc:
        raise StateWriteError(f"{lock_path}: {exc.strerror or exc}") from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise StateWriteError(
                f"{target}: another agent-quota writer holds {lock_path}"
            ) from exc
        yield
    finally:
        os.close(fd)  # releases the flock


def run_state_loop(
    path: str | os.PathLike,
    providers: dict[str, _Provider],
    browsers: list[str] | None,
    provider_browsers: dict[str, list[str]] | None,
    interval: int,
    stop: Callable[[], bool] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleeper: Callable[[float], None] = time.sleep,
) -> int:
    """Fetch and rewrite the state file on a fixed cadence until stopped.

    Rounds are scheduled against a monotonic deadline, so a slow fetch does not
    push every later round back (`interval` is the start-to-start spacing, not
    a sleep after work). A round that overruns one or more deadlines skips the
    missed slots instead of bursting to catch up. `stop`, `clock` and `sleeper`
    are injection points for tests; without them the loop runs until SIGINT or
    SIGTERM (Ctrl+C, `systemctl stop`, ...) and sleeps with `time.sleep`.

    A single writer holds `state_writer_lock` for the whole loop; a second
    instance raises StateWriteError before touching the file. A failed write is
    reported once on stderr and retried on the next round, so a full disk or a
    moved mount does not end the daemon.
    """
    try:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    except ValueError:  # not the main thread (tests); the caller owns signals
        pass
    interval = max(1, interval)
    with state_writer_lock(path):
        warned = False
        next_at = clock()
        try:
            while stop is None or not stop():
                # The settings page can retune the shared [display] thresholds
                # between rounds; re-read them so a long loop follows.
                reset_display_thresholds()
                statuses = fetch_all(providers, browsers, provider_browsers)
                try:
                    write_state_file(path, _status_json(statuses))
                    warned = False
                except StateWriteError as exc:
                    if not warned:
                        sys.stderr.write(
                            f"agent-quota: cannot write state file: {exc}\n"
                        )
                        warned = True
                next_at += interval
                now = clock()
                if next_at < now:
                    missed = int((now - next_at) // interval) + 1
                    next_at += missed * interval
                if stop is not None and stop():
                    break
                sleeper(max(0.0, next_at - clock()))
        except KeyboardInterrupt:
            pass
    return 0


# ===== Main =====


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="agent-quota",
        description="Show subscription and rate-limit usage for AI products in terminal tables.",
    )
    parser.add_argument(
        "--only",
        metavar="LIST",
        help=f"Comma-separated providers (overrides config). Known: {','.join(PROVIDER_META)}",
    )
    parser.add_argument(
        "--view",
        choices=("usage", "payg", "both"),
        default="both",
        help="Which table(s) to render: 'usage' (usage-based limits), 'payg' (pay-as-you-go quota), or 'both' (default).",
    )
    parser.add_argument(
        "--watch",
        type=int,
        nargs="?",
        const=15,
        metavar="SECS",
        help="Refresh every SECS seconds (default 15 if SECS omitted). Ctrl+C to exit.",
    )
    parser.add_argument(
        "--browser",
        action="append",
        metavar="NAME",
        help="Browser preference for cookie-auth providers; repeatable.",
    )
    parser.add_argument(
        "--provider-browser",
        action="append",
        metavar="KEY=NAME",
        help="Browser preference for one provider (e.g. claude=firefox); repeatable, "
        "overrides --browser for that provider.",
    )
    parser.add_argument(
        "--user",
        dest="show_user",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Show or hide the User column in terminal tables (overrides show_user in config.toml).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of terminal tables (for desktop integrations).",
    )
    parser.add_argument(
        "--write-state",
        metavar="PATH",
        help="Write the same JSON payload to PATH (atomically) instead of terminal tables. "
        "Combine with --interval to keep rewriting it for panel widgets.",
    )
    parser.add_argument(
        "--interval",
        type=int,
        metavar="SECS",
        help="With --write-state: refetch and rewrite the file every SECS seconds "
        "(minimum 1) until interrupted.",
    )
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("setup", help="Pick which providers to enable (writes config.toml).")

    args = parser.parse_args()

    if args.json and args.watch is not None:
        parser.error("--json cannot be combined with --watch")
    if args.write_state is not None and args.json:
        parser.error("--write-state cannot be combined with --json")
    if args.write_state is not None and args.watch is not None:
        parser.error("--write-state cannot be combined with --watch")
    if args.write_state is not None and args.command:
        parser.error("--write-state cannot be combined with a subcommand")
    if args.interval is not None and args.write_state is None:
        parser.error("--interval requires --write-state")
    if args.interval is not None and args.interval < 1:
        parser.error("--interval must be at least 1 second")

    if args.command == "setup":
        return run_setup()

    all_providers = _build_providers()
    provider_browsers = _parse_provider_browsers(args.provider_browser, all_providers)
    if provider_browsers is None:
        parser.error("--provider-browser expects KEY=NAME with a known provider key")
    with _config_scope():  # one parse of config.toml for selection and show_user
        # Resolve the shared thresholds from the same snapshot, so tables and
        # JSON never render against a different read than provider selection.
        display_thresholds()
        keys = _resolve_keys(args, all_providers)
        if keys is None:
            return 2
        # Looked up after _resolve_keys: its setup prompt may have rewritten the file.
        show_user = args.show_user if args.show_user is not None else _current_config().show_user()
    providers = {k: all_providers[k] for k in keys}
    if args.view != "both":
        providers = {k: p for k, p in providers.items() if p.mode == args.view}
        if not providers:
            sys.stderr.write(
                f"No enabled providers match --view {args.view}. "
                "Enable a matching provider with `agent-quota setup` or use --only.\n"
            )
            return 2

    console = Console()
    browsers = args.browser

    if args.watch is None and args.write_state is None:
        statuses = fetch_all(providers, browsers, provider_browsers)
        if args.json:
            print(
                json.dumps(
                    _status_json(statuses), ensure_ascii=False, allow_nan=False
                )
            )
            return 0 if all(s.state == "ok" for s in statuses) else 1
        console.print(render_tables(statuses, show_user=show_user))
        return 0 if all(s.state == "ok" for s in statuses) else 1

    if args.write_state is not None:
        # Provider problems stay inside the payload (state/error fields); the
        # exit code only answers whether the state file itself was written, so
        # a panel treats "auth expired" as data, not as a dead daemon.
        if args.interval is None:
            try:
                # Lock before fetching, so two one-shot runs do not both spend
                # a fetch round and then race on the rename.
                with state_writer_lock(args.write_state):
                    statuses = fetch_all(providers, browsers, provider_browsers)
                    write_state_file(args.write_state, _status_json(statuses))
            except StateWriteError as exc:
                sys.stderr.write(f"agent-quota: cannot write state file: {exc}\n")
                return 2
            return 0
        # The loop holds the lock and reports/retries failed writes on its own;
        # only SIGINT and SIGTERM end it, and both exit 0. A competing writer
        # refuses to start with exit 2.
        try:
            return run_state_loop(
                args.write_state, providers, browsers, provider_browsers, args.interval
            )
        except StateWriteError as exc:
            sys.stderr.write(f"agent-quota: cannot write state file: {exc}\n")
            return 2

    interval = max(1, args.watch)
    try:
        with Live(console=console, refresh_per_second=4, screen=True) as live:
            while True:
                # The settings page can retune the shared [display] thresholds
                # between frames; re-read them so a long --watch follows.
                reset_display_thresholds()
                statuses = fetch_all(providers, browsers, provider_browsers)
                live.update(render_tables(statuses, show_user=show_user))
                time.sleep(interval)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
