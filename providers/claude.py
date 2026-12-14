from __future__ import annotations

import argparse
import re
import sys
import threading
import time
from collections.abc import Mapping

from curl_cffi import requests

import common
from claude_accounts import (
    account_titles as claude_account_titles,
    key_fingerprint,
    load_saved_accounts,
    workspace_ids as _claude_workspace_ids,
)
from common import (
    finite_float,
    format_eta,
    get_cached_or_fetch,
    load_cookie_candidates,
    parse_window_percent,
)


# ==================== Configuration ====================

CLAUDE_DOMAIN = "claude.ai"
ORGANIZATIONS_URL = f"https://{CLAUDE_DOMAIN}/api/organizations"
ACCOUNT_URL = f"https://{CLAUDE_DOMAIN}/api/account"

BASE_HEADERS = {
    "Referer": "https://claude.ai/chats",
    "Origin": "https://claude.ai",
    "Accept": "application/json, text/plain, */*",
}
CLAUDE_IMPERSONATIONS = ("chrome124", "edge", "safari")

CACHE_TTL = 120
# A result with a failed account is retried much sooner than a good one, so a
# transient error does not sit on the card for the full TTL.
ERROR_TTL = 15

# Multi-account credentials live in claude_accounts.py, shared with the GNOME
# settings server (which cannot import this module: it pulls in curl_cffi).
# The saved-account list is cached under its own name so a legacy single-account
# entry written by an older release stays valid until it expires.
ACCOUNTS_CACHE_NAME = "claude-accounts"

# Saved accounts are fetched concurrently, under one deadline well below
# agent_quota's 30-second provider deadline (PROVIDER_FETCH_TIMEOUT).  A slow
# account then reports its own timeout card instead of replacing every Claude
# card with the orchestrator's generic timeout status.
ACCOUNT_FETCH_DEADLINE = 20.0
MAX_CONCURRENT_ACCOUNT_FETCHES = 4

# Error text is cached and copied into statuses, JSON output and the CLI, so
# keep it short and free of credentials.
MAX_ERROR_LENGTH = 200
_SESSION_KEY_PATTERN = re.compile(r"sk-ant-[A-Za-z0-9_-]+")

# Total simultaneous account requests across refreshes.  Module level so a
# --watch refresh cannot exceed the bound while an earlier refresh's workers
# are still winding down.  Recreate it if MAX_CONCURRENT_ACCOUNT_FETCHES
# changes at runtime.
_ACCOUNT_SLOTS = threading.Semaphore(MAX_CONCURRENT_ACCOUNT_FETCHES)
# Outstanding account fetches by session-key fingerprint.  A refresh reuses one
# instead of starting a duplicate request for the same credential; a worker
# removes itself when it finishes.
_ACCOUNT_FETCHES: dict[str, "_AccountFetch"] = {}
_ACCOUNT_FETCHES_LOCK = threading.Lock()


class _AccountFetch:
    """One running account fetch, shared by every refresh that wants it."""

    __slots__ = ("done", "outcome", "thread")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.outcome: tuple[str, object] | None = None
        self.thread: threading.Thread | None = None


class _FatalClaudeAuthError(RuntimeError):
    """A rejected session key: retrying the same key cannot succeed."""


class _AccountTimeout(RuntimeError):
    """The per-account deadline expired; stop before making another request."""


def _account_deadline() -> float:
    """The effective per-account deadline for this provider fetch.

    The fixed default leaves room before agent_quota's 30-second provider
    deadline.  When the orchestrator's deadline is shorter (a caller's
    ``fetch_all(timeout=...)``), use half of it so the finished accounts and
    their fingerprint-keyed error cards are returned before the generic
    provider timeout replaces them.  The result is strictly below every
    positive outer deadline, including sub-100 ms test budgets.
    """
    deadline = ACCOUNT_FETCH_DEADLINE
    outer = common.ACTIVE_PROVIDER_TIMEOUT
    if isinstance(outer, (int, float)) and not isinstance(outer, bool) and outer > 0:
        deadline = min(deadline, float(outer) * 0.5)
    return deadline


def _budget_timeout(deadline_at: float | None, default: float = 10.0) -> float:
    """A request timeout that cannot outlive the account's deadline.

    Raises ``_AccountTimeout`` once the budget is spent, so no request starts
    after the deadline.  A live request is bounded by what is left of it.

    A remaining budget below one millisecond counts as spent: curl_cffi sends
    the timeout to libcurl as integer milliseconds, so 0.5 ms becomes 0, and
    libcurl treats zero as "no total transfer timeout".  Such a request would
    run unbounded and keep its concurrency slot.
    """
    if deadline_at is None:
        return default
    remaining = deadline_at - time.monotonic()
    if remaining < 0.001:
        raise _AccountTimeout("timed out")
    return min(default, remaining)


def redact_secret(text: object, secret: str = "") -> str:
    """One safe error line: no session key, no line breaks, bounded length.

    ``secret`` is the account's key; it is removed verbatim.  Anything shaped
    like a Claude session key is removed too, so a transcript carrying another
    account's key cannot leak either.
    """
    message = str(text)
    if secret:
        message = message.replace(secret, "***")
    message = _SESSION_KEY_PATTERN.sub("sk-ant-***", message)
    message = " ".join(message.split())
    return message[:MAX_ERROR_LENGTH] or "fetch failed"


# ==================== Core Logic: Get Usage ====================


def _claude_limit_label(limit: Mapping[str, object], fallback: str) -> str:
    """Create a stable, readable label from Claude's limit metadata."""
    kind = str(limit.get("kind") or "")
    labels = {
        "session": "5h",
        "weekly_all": "7d",
    }
    if kind in labels:
        return labels[kind]

    group = str(limit.get("group") or "")
    scope = limit.get("scope")
    model = ""
    if isinstance(scope, Mapping):
        model_info = scope.get("model")
        if isinstance(model_info, Mapping):
            model = str(model_info.get("display_name") or model_info.get("id") or "")
    if group == "weekly" and model:
        return f"{model} 7d"
    if group == "weekly":
        return "7d"
    return fallback.replace("_", " ").title()


def claude_limit_windows(
    usage: Mapping[str, object],
) -> list[tuple[str, Mapping[str, object]]]:
    """Return every usage bar supplied by Claude, including future limit types."""
    limits = usage.get("limits")
    candidates: list[tuple[str, Mapping[str, object]]] = []
    if isinstance(limits, list):
        for item in limits:
            if not isinstance(item, Mapping):
                continue
            if "percent" not in item and "utilization" not in item:
                continue
            candidates.append((_claude_limit_label(item, str(item.get("kind") or "Limit")), item))

    # Old API/cache entries did not include ``limits``. Keep them usable while
    # only emitting windows that really exist in the payload.
    if not candidates:
        legacy_labels = {"five_hour": "5h", "seven_day": "7d"}
        for key, value in usage.items():
            if not isinstance(value, Mapping) or "utilization" not in value:
                continue
            if key in legacy_labels:
                label = legacy_labels[key]
            elif key.startswith("seven_day_"):
                label = f"{key.removeprefix('seven_day_').replace('_', ' ').title()} 7d"
            else:
                continue
            candidates.append((label, value))

    labels: dict[str, int] = {}
    windows: list[tuple[str, Mapping[str, object]]] = []
    for label, limit in candidates:
        labels[label] = labels.get(label, 0) + 1
        unique_label = label if labels[label] == 1 else f"{label} {labels[label]}"
        windows.append((unique_label, limit))

    # Model-specific weekly windows (e.g. 7d Fable) may omit resets_at; the
    # shared seven-day window owns the reset time that applies to them, so
    # inherit it instead of rendering "Not started".
    shared_reset: object = ""
    for label, limit in windows:
        if label == "7d" and limit.get("resets_at"):
            shared_reset = limit["resets_at"]
            break
    if shared_reset:
        windows = [
            (
                label,
                {**limit, "resets_at": shared_reset}
                if label != "7d" and not limit.get("resets_at")
                else limit,
            )
            for label, limit in windows
        ]
    return windows


def _select_claude_org(
    organizations_data: object, org_id: str | None, account_data: dict | None = None
) -> dict:
    organizations = organizations_data if isinstance(organizations_data, list) else []
    if org_id:
        for org in organizations:
            if isinstance(org, dict) and str(org.get("uuid") or "") == org_id:
                return org

    memberships = (account_data or {}).get("memberships") or []
    for membership in memberships:
        if not isinstance(membership, dict):
            continue
        org = membership.get("organization")
        if isinstance(org, dict):
            return org

    for org in organizations:
        if isinstance(org, dict):
            return org
    return {}


def _extract_claude_identity(
    organizations_data: object,
    account_data: dict,
    org_id: str | None,
) -> dict:
    org = _select_claude_org(organizations_data, org_id, account_data)
    return {
        "plan": (
            org.get("raven_type")
            or org.get("plan")
            or org.get("subscription_plan")
            or org.get("billing_type")
        )
        or "",
        "team_name": org.get("name") or "",
        "organization_id": org.get("uuid") or org.get("id") or org_id or "",
        "organization_billing_type": org.get("billing_type") or "",
        "organization_rate_tier": org.get("rate_limit_tier") or "",
        "user_name": account_data.get("full_name") or account_data.get("display_name") or "",
        "account_name": account_data.get("email_address") or "",
        "account_id": account_data.get("uuid") or account_data.get("tagged_id") or "",
    }


def extract_claude_identity(raw: dict) -> dict:
    identity = raw.get("identity")
    merged = dict(identity) if isinstance(identity, dict) else {}
    fresh = _extract_claude_identity(
        raw.get("_organizations") or [],
        raw.get("_account") or {},
        raw.get("_organization_id"),
    )
    for key, value in fresh.items():
        if value not in (None, ""):
            merged[key] = value
    return merged


def _fetch_org_usage(
    http: "requests.Session",
    org_id: str,
    impersonate: str,
    *,
    fatal_unauthorized: bool = False,
    deadline_at: float | None = None,
) -> tuple[dict, dict]:
    """Account and usage payloads for an authenticated session's organization."""
    account_resp = http.get(
        ACCOUNT_URL,
        headers=BASE_HEADERS,
        timeout=_budget_timeout(deadline_at),
    )
    if fatal_unauthorized and account_resp.status_code == 401:
        raise _FatalClaudeAuthError(
            f"401 Unauthorized from Claude account ({impersonate})"
        )
    if account_resp.status_code == 403:
        raise RuntimeError(f"403 Forbidden from Claude account ({impersonate})")
    account_resp.raise_for_status()
    account_data = account_resp.json()

    resp = http.get(
        f"https://{CLAUDE_DOMAIN}/api/organizations/{org_id}/usage",
        headers=BASE_HEADERS,
        timeout=_budget_timeout(deadline_at),
    )
    if fatal_unauthorized and resp.status_code == 401:
        raise _FatalClaudeAuthError(
            f"401 Unauthorized from Claude usage ({impersonate})"
        )
    if resp.status_code == 403:
        raise RuntimeError(f"403 Forbidden from Claude usage ({impersonate})")
    resp.raise_for_status()
    return account_data, resp.json()


def _fetch_claude_usage_uncached(browsers: list[str] | None = None) -> dict:
    """Internal function to fetch Claude usage data without caching"""
    try:
        cookie_candidates = load_cookie_candidates(CLAUDE_DOMAIN, browsers)
    except Exception as e:
        raise RuntimeError(f"Failed to read cookies: {e}")

    errors: list[str] = []
    for cookies, browser_name in cookie_candidates:
        last_error = None
        for _attempt in range(2):
            for impersonate in CLAUDE_IMPERSONATIONS:
                try:
                    # Keep the same session for warm-up and API calls. This is
                    # important for Claude's Cloudflare challenge cookie.
                    http = requests.Session(impersonate=impersonate)
                    http.cookies.update(cookies)
                    http.get(
                        f"https://{CLAUDE_DOMAIN}/",
                        headers=BASE_HEADERS,
                        timeout=10,
                    )

                    orgs_resp = http.get(
                        ORGANIZATIONS_URL,
                        headers=BASE_HEADERS,
                        timeout=10,
                    )
                    if orgs_resp.status_code == 403:
                        raise RuntimeError(
                            f"403 Forbidden from Claude organizations ({impersonate})"
                        )
                    orgs_resp.raise_for_status()
                    organizations_data = orgs_resp.json()

                    # Prefer the cookie, but recover when Claude renamed or
                    # omitted lastActiveOrg from the browser cookie jar.
                    org_id = cookies.get("lastActiveOrg")
                    if not org_id:
                        selected = _select_claude_org(organizations_data, None)
                        org_id = selected.get("uuid") or selected.get("id")
                    if not org_id:
                        raise RuntimeError("Claude returned no organizations")

                    account_data, usage_data = _fetch_org_usage(
                        http, org_id, impersonate
                    )
                    if isinstance(usage_data, dict):
                        usage_data["_organization_id"] = org_id
                        usage_data["_organizations"] = organizations_data
                        usage_data["_account"] = account_data
                        usage_data["source"] = browser_name
                        usage_data["identity"] = _extract_claude_identity(
                            organizations_data, account_data, org_id
                        )
                    return usage_data
                except Exception as exc:
                    last_error = exc
        # The browser path holds the same session-key cookie; scrub anything
        # key-shaped from a transport error before it reaches the cache.
        errors.append(f"{browser_name}: {redact_secret(last_error)}")

    raise RuntimeError("Claude authentication failed; " + "; ".join(errors))


def _fetch_session_account_usage(
    session_key: str, deadline_at: float | None = None
) -> dict:
    """Fetch the usage of one saved session-key account.

    The session key is the value of the browser's ``sessionKey`` cookie, so it
    authenticates the same API the browser cookies do.  A fresh session is
    warmed up first for Claude's Cloudflare challenge cookie, exactly as the
    browser-cookie path does.  Every request is bounded by ``deadline_at`` and
    no attempt starts after it.
    """
    last_error: Exception | None = None
    for _attempt in range(2):
        for impersonate in CLAUDE_IMPERSONATIONS:
            try:
                http = requests.Session(impersonate=impersonate)
                http.cookies.update({"sessionKey": session_key})
                http.get(
                    f"https://{CLAUDE_DOMAIN}/",
                    headers=BASE_HEADERS,
                    timeout=_budget_timeout(deadline_at),
                )

                orgs_resp = http.get(
                    ORGANIZATIONS_URL,
                    headers=BASE_HEADERS,
                    timeout=_budget_timeout(deadline_at),
                )
                if orgs_resp.status_code == 401:
                    # Retrying the same key cannot help; one impersonation is
                    # enough to establish that it was rejected.
                    raise _FatalClaudeAuthError(
                        f"401 Unauthorized from Claude organizations ({impersonate})"
                    )
                if orgs_resp.status_code == 403:
                    raise RuntimeError(
                        f"403 Forbidden from Claude organizations ({impersonate})"
                    )
                orgs_resp.raise_for_status()
                organizations_data = orgs_resp.json()

                # A session key has no lastActiveOrg cookie; the same fallback
                # as the browser path picks the first organization.
                selected = _select_claude_org(organizations_data, None)
                org_id = selected.get("uuid") or selected.get("id")
                if not org_id:
                    raise RuntimeError("Claude returned no organizations")

                account_data, usage_data = _fetch_org_usage(
                    http,
                    org_id,
                    impersonate,
                    fatal_unauthorized=True,
                    deadline_at=deadline_at,
                )
                # HTTP 200 does not make the body usable.  Reject null, empty,
                # explicit-error and structurally invalid payloads; the browser
                # path keeps its historical leniency.
                usage_data = _check_usage_payload(usage_data)
                account_data = _check_account_payload(account_data)
                return {
                    "organizations": organizations_data
                    if isinstance(organizations_data, list)
                    else [],
                    "account": account_data,
                    "organization_id": org_id,
                    "usage": usage_data,
                }
            except (_FatalClaudeAuthError, _AccountTimeout):
                raise
            except Exception as exc:
                last_error = exc
    raise RuntimeError(f"session key: {redact_secret(last_error, session_key)}")


# Account fields the API uses for the card header and account name.  A body
# with none of them is not a real account response.
_ACCOUNT_IDENTITY_FIELDS = (
    "full_name",
    "display_name",
    "email_address",
    "uuid",
    "tagged_id",
)


def _valid_limit_value(limit: Mapping[str, object]) -> bool:
    """Whether a limit's percentage is a real, finite number.

    ``parse_window_percent`` turns anything unparsable into 0.0 utilization,
    which renders as 100% remaining, so a malformed value must never reach the
    renderer.  A boolean is not a number here even though ``float(True)``
    works, while a genuine zero utilization stays valid.
    """
    key = "percent" if "percent" in limit else "utilization"
    value = limit.get(key)
    if isinstance(value, bool):
        return False
    return finite_float(value) is not None


def _check_usage_payload(usage_data: object) -> dict:
    """A structurally usable usage body, or a controlled error.

    Non-empty is not enough: an explicit error object or a body with no limit
    window would otherwise look like success, print a plan with no windows and
    exit 0.  Malformed window values are excluded before the payload is cached
    or rendered, and the body is rejected when nothing usable remains.  The raw
    payload is never echoed into the error text.
    """
    if not isinstance(usage_data, dict) or not usage_data:
        raise RuntimeError("Claude usage returned an invalid response")
    if "error" in usage_data:
        raise RuntimeError("Claude usage returned an error response")
    windows = claude_limit_windows(usage_data)
    if not windows:
        raise RuntimeError("Claude usage returned an invalid response")
    if all(_valid_limit_value(window) for _label, window in windows):
        return usage_data

    # Drop malformed windows so a bad value cannot render as 100% remaining.
    sanitized = dict(usage_data)
    limits = usage_data.get("limits")
    if isinstance(limits, list):
        sanitized["limits"] = [
            limit
            for limit in limits
            if isinstance(limit, Mapping)
            and ("percent" in limit or "utilization" in limit)
            and _valid_limit_value(limit)
        ]
    for key, value in usage_data.items():
        if (
            isinstance(value, Mapping)
            and "utilization" in value
            and (key in {"five_hour", "seven_day"} or key.startswith("seven_day_"))
            and not _valid_limit_value(value)
        ):
            del sanitized[key]
    if not claude_limit_windows(sanitized):
        raise RuntimeError("Claude usage returned an invalid response")
    return sanitized


def _check_account_payload(account_data: object) -> dict:
    """A structurally usable account body, or a controlled error."""
    if not isinstance(account_data, dict) or not account_data:
        raise RuntimeError("Claude account returned an invalid response")
    if "error" in account_data:
        raise RuntimeError("Claude account returned an error response")
    if not any(account_data.get(field) for field in _ACCOUNT_IDENTITY_FIELDS):
        raise RuntimeError("Claude account returned an invalid response")
    return account_data


def _session_identity(
    organizations_data: list,
    account_data: dict,
    org_id: str,
    title: str,
    workspace_id: str,
    fingerprint: str,
) -> dict:
    identity = _extract_claude_identity(organizations_data, account_data, org_id)
    # The saved account title is the display name; _plan_claude shows it
    # verbatim because workspace_id is set.  The workspace id is the session
    # key's fingerprint, so layout and hidden-card ids survive a title change.
    # The fingerprint also lets the cache notice a replaced key without
    # storing the key itself.
    identity["plan"] = title
    identity["workspace_id"] = workspace_id
    identity["key_fingerprint"] = fingerprint
    identity["source"] = "session key"
    return identity


def load_claude_accounts(
    config_path=None, *, fallback_to_browser: bool = True
) -> list[dict]:
    """Claude accounts, from claude.conf first and the browser as the fallback.

    Each item is ``{"key", "title", "index"}``; an empty title means "use the
    default" (Claude, or `Claude <n>` for later accounts).  With no saved keys
    the single signed-in browser session is used, keeping the old behaviour.
    The fallback item carries no key: providers/claude.py loads its cookies.
    """
    accounts = load_saved_accounts(config_path)
    if accounts or not fallback_to_browser:
        return accounts
    return [{"key": "", "title": "", "index": 1, "source": "browser"}]


def _usage_item(
    fetched: dict,
    title: str,
    workspace_id: str,
    fingerprint: str,
) -> dict:
    return {
        # The organization and account payloads are folded into the identity
        # here and not cached as ``_organizations`` / ``_account``:
        # extract_claude_identity re-derives the plan from them, which would
        # replace the saved account title.
        **fetched["usage"],
        "identity": _session_identity(
            fetched["organizations"],
            fetched["account"],
            fetched["organization_id"],
            title,
            workspace_id,
            fingerprint,
        ),
        "source": "session key",
    }


def _error_item(
    message: object,
    secret: str,
    title: str,
    workspace_id: str,
    fingerprint: str,
) -> dict:
    # One account's failure keeps its card and fingerprint, and the message is
    # cached, so sanitize it here, before it can reach any output.
    return {
        "identity": _session_identity([], {}, "", title, workspace_id, fingerprint),
        "source": "session key",
        "_error": {"message": redact_secret(message, secret)},
    }


def _run_account_fetch(session_key: str, deadline_at: float) -> tuple[str, object]:
    """One account's fetch inside a slot, never starting work after deadline."""
    remaining = deadline_at - time.monotonic()
    if remaining <= 0:
        return ("timeout", None)
    # Waiting for a slot past the deadline is a timeout, not a request that
    # starts after the refresh already reported this account as failed.
    if not _ACCOUNT_SLOTS.acquire(timeout=remaining):
        return ("timeout", None)
    try:
        if time.monotonic() >= deadline_at:
            return ("timeout", None)
        return ("ok", _fetch_session_account_usage(session_key, deadline_at))
    except _AccountTimeout:
        return ("timeout", None)
    except Exception as exc:
        return ("error", exc)
    finally:
        _ACCOUNT_SLOTS.release()


def _run_fetch_thread(
    session_key: str, deadline_at: float, fetch: _AccountFetch
) -> None:
    try:
        outcome = _run_account_fetch(session_key, deadline_at)
    except BaseException as exc:  # never leave a waiter without an outcome
        outcome = ("error", exc)
    with _ACCOUNT_FETCHES_LOCK:
        fetch.outcome = outcome
        fingerprint = key_fingerprint(session_key)
        if _ACCOUNT_FETCHES.get(fingerprint) is fetch:
            del _ACCOUNT_FETCHES[fingerprint]
    fetch.done.set()


def _start_account_fetch_locked(
    session_key: str, deadline_at: float
) -> _AccountFetch:
    """Start one account fetch; the caller holds _ACCOUNT_FETCHES_LOCK."""
    fingerprint = key_fingerprint(session_key)
    fetch = _AccountFetch()
    _ACCOUNT_FETCHES[fingerprint] = fetch
    fetch.thread = threading.Thread(
        target=_run_fetch_thread,
        args=(session_key, deadline_at, fetch),
        daemon=True,
    )
    try:
        fetch.thread.start()
    except BaseException:
        # A failed start would otherwise leave a permanently unfinished entry
        # that every later refresh reuses.
        if _ACCOUNT_FETCHES.get(fingerprint) is fetch:
            del _ACCOUNT_FETCHES[fingerprint]
        raise
    return fetch


def _fetch_session_usages_uncached(
    accounts: list[dict] | None = None,
    deadline_at: float | None = None,
    deadline_seconds: float | None = None,
) -> list[dict]:
    """Fetch every saved account concurrently, under one internal deadline.

    Accounts run in parallel, so one slow key cannot delay the others past the
    deadline.  An account that has not finished when the deadline expires keeps
    its card as a timeout error with its fingerprint, so the popup never loses
    the fingerprint-keyed cards to the orchestrator's generic timeout status.

    Concurrency is shared across refreshes: an outstanding fetch of the same
    credential is reused, and every worker stops at its deadline before making
    another request, so a later refresh cannot accumulate blocked requests.
    """
    accounts = accounts if accounts is not None else load_claude_accounts()
    titles = claude_account_titles(accounts)
    workspace_ids = _claude_workspace_ids(accounts)
    fingerprints = [key_fingerprint(str(account["key"])) for account in accounts]
    entries = list(zip(accounts, titles, workspace_ids, fingerprints))

    if deadline_seconds is None:
        deadline_seconds = (
            _account_deadline()
            if deadline_at is None
            else max(0.0, deadline_at - time.monotonic())
        )
    if deadline_at is None:
        deadline_at = time.monotonic() + deadline_seconds
    timeout_label = f"timed out after {deadline_seconds:g}s"

    pending: dict[int, _AccountFetch] = {}
    with _ACCOUNT_FETCHES_LOCK:
        for index, (account, _title, _workspace_id, fingerprint) in enumerate(entries):
            fetch = _ACCOUNT_FETCHES.get(fingerprint)
            if fetch is None:
                fetch = _start_account_fetch_locked(
                    str(account["key"]), deadline_at
                )
            pending[index] = fetch

    outcomes: dict[int, tuple[str, object]] = {}
    for index, fetch in pending.items():
        remaining = max(0.0, deadline_at - time.monotonic())
        if fetch.done.wait(remaining) and fetch.outcome is not None:
            outcomes[index] = fetch.outcome

    usages: list[dict] = []
    for index, (account, title, workspace_id, fingerprint) in enumerate(entries):
        outcome = outcomes.get(index)
        if outcome is None or outcome[0] == "timeout":
            item = _error_item(
                timeout_label,
                str(account["key"]),
                title,
                workspace_id,
                fingerprint,
            )
        elif outcome[0] == "ok":
            item = _usage_item(outcome[1], title, workspace_id, fingerprint)
        else:
            item = _error_item(
                outcome[1],
                str(account["key"]),
                title,
                workspace_id,
                fingerprint,
            )
        usages.append(item)
    return usages


def _cache_matches(data: object, expected: list[tuple[str, str, str]]) -> bool:
    if not isinstance(data, list) or len(data) != len(expected):
        return False
    for item, (title, workspace_id, fingerprint) in zip(data, expected):
        identity = item.get("identity") if isinstance(item, dict) else None
        if not isinstance(identity, dict):
            return False
        if identity.get("plan") != title:
            return False
        if str(identity.get("workspace_id") or "") != workspace_id:
            return False
        if str(identity.get("key_fingerprint") or "") != fingerprint:
            return False
    return True


def _has_error(data: object) -> bool:
    return isinstance(data, list) and any(
        isinstance(item, dict) and "_error" in item for item in data
    )


def _ttl_for(data: list[dict]) -> int:
    return ERROR_TTL if _has_error(data) else CACHE_TTL


def _get_session_usages(accounts: list[dict]) -> list[dict]:
    titles = claude_account_titles(accounts)
    expected = [
        (title, workspace_id, key_fingerprint(str(account["key"])))
        for account, title, workspace_id in zip(
            accounts, titles, _claude_workspace_ids(accounts)
        )
    ]

    # The budget starts before the cache wait: a held .updating marker must
    # not consume the whole deadline and leave the orchestrator with only its
    # generic timeout card.  The marker wait gets at most half the budget, so
    # a healthy account still has time to answer.
    deadline_seconds = _account_deadline()
    deadline_at = time.monotonic() + deadline_seconds
    # One absolute cap for every marker wait in this refresh.  A second cache
    # read (identity mismatch -> forced refresh) must not get a fresh half
    # budget, or the two waits together consume the whole deadline.
    wait_until = time.monotonic() + deadline_seconds / 2

    def wait_budget() -> float:
        return max(0.0, wait_until - time.monotonic())

    def fetch():
        return _fetch_session_usages_uncached(
            accounts, deadline_at=deadline_at, deadline_seconds=deadline_seconds
        )

    data = get_cached_or_fetch(
        ACCOUNTS_CACHE_NAME,
        fetch,
        ttl=CACHE_TTL,
        ttl_for=_ttl_for,
        wait_timeout=wait_budget(),
    )
    if not _cache_matches(data, expected):
        # Accounts, titles or keys changed since the cache was written.
        data = get_cached_or_fetch(
            ACCOUNTS_CACHE_NAME,
            fetch,
            ttl=0,
            ttl_for=_ttl_for,
            policy_ttl=CACHE_TTL,
            wait_timeout=wait_budget(),
        )
    return data


def get_claude_usage(browsers: list[str] | None = None) -> dict | list[dict]:
    """
    Fetch Claude usage data using curl_cffi to impersonate Chrome.

    With saved session keys in claude.conf this returns one usage dict per
    account.  Without them it fetches the single signed-in browser session and
    returns one dict, exactly as before multi-account support.

    Uses file-based caching to prevent multiple Waybar instances (one per monitor)
    from making concurrent API requests that might be rate-limited.
    """
    accounts = load_claude_accounts()
    if accounts and accounts[0].get("source") != "browser":
        # Saved session keys replace the browser account; the browsers
        # preference only concerns cookie loading and does not apply here.
        return _get_session_usages(accounts)

    # Scope the cache by browser preference: different browsers can hold
    # different accounts, so switching --browser must not reuse another one.
    cache_name = "claude:" + ",".join(browsers) if browsers else "claude"
    data = get_cached_or_fetch(cache_name, lambda: _fetch_claude_usage_uncached(browsers))
    if isinstance(data, dict) and (not data.get("identity") or not data.get("source")):
        # Refresh immediately when a pre-identity cache entry is still fresh.
        data = get_cached_or_fetch(
            cache_name,
            lambda: _fetch_claude_usage_uncached(browsers),
            ttl=0,
            policy_ttl=CACHE_TTL,
        )
    return data


# ==================== Output: CLI ====================

def _print_one(usage: dict) -> bool:
    """Print one account; False when it carries a fetch error."""
    identity = extract_claude_identity(usage)

    print(f"Plan              : {identity.get('plan') or 'Unknown'}")
    if identity.get("team_name"):
        print(f"Team              : {identity['team_name']}")
    print(
        f"User              : "
        f"{identity.get('user_name') or identity.get('account_name') or 'Unknown'}"
    )
    error = usage.get("_error") if isinstance(usage, dict) else None
    if isinstance(error, dict):
        # Sanitize again: an older cache entry may predate redaction at write
        # time.
        print(f"Error             : {redact_secret(error.get('message') or 'fetch failed')}")
        return False
    for label, raw_limit in claude_limit_windows(usage):
        window = parse_window_percent(raw_limit, key="percent")
        if "percent" not in raw_limit:
            window = parse_window_percent(raw_limit)
        reset = format_eta(window.resets_at) if window.resets_at else "Not started"
        print(f"{label:<18}: {100 - window.utilization:>5.1f}% remaining  (Reset in {reset})")
    return True


def print_cli(usage: dict | list[dict]) -> bool:
    """Print every account; False when every account failed to fetch."""
    items = usage if isinstance(usage, list) else [usage]
    succeeded = False
    for position, item in enumerate(items):
        if len(items) > 1:
            identity = item.get("identity") if isinstance(item, dict) else None
            title = (identity or {}).get("plan") or f"Account {position + 1}"
            if position:
                print()
            print(f"== {title} ==")
        if _print_one(item):
            succeeded = True
    return succeeded


# ==================== CLI Entry Point ====================

def main() -> None:
    parser = argparse.ArgumentParser(description="Print Claude.ai usage to terminal.")
    parser.add_argument(
        "--browser",
        action="append",
        help="Browser cookie source to try (repeatable). Example: --browser chromium. "
        "Ignored for accounts saved in claude.conf.",
    )
    args = parser.parse_args()

    try:
        usage = get_claude_usage(args.browser)
    except Exception as e:
        print(f"[!] {redact_secret(e)}", file=sys.stderr)
        sys.exit(1)

    if not print_cli(usage):
        # Every saved account failed.  The per-account errors are printed
        # above, so a script can still tell this run apart from a good one.
        sys.exit(1)


if __name__ == "__main__":
    main()
