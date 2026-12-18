"""Claude subscription usage from official CLI config directories.

Each account is a directory with Claude Code's native ``.credentials.json``
(``CLAUDE_CONFIG_DIR``).  Usage is read directly from Anthropic's OAuth usage
endpoint with that access token.  No browser cookies, Cloudflare warm-up or
Chrome impersonation are used.  The user's own ``~/.claude`` account is read
only: its credentials are never refreshed or written.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path

from curl_cffi import requests

import claude_accounts
import common
from claude_accounts import (
    ClaudeAccountError,
    ClaudeRefreshDeferred,
    ClaudeRefreshRejected,
    ClaudeRefreshTransient,
    account_titles as claude_account_titles,
    load_saved_accounts,
    workspace_ids as _claude_workspace_ids,
)
from common import (
    finite_float,
    format_eta,
    get_cached_or_fetch,
    parse_window_percent,
)
from providers.metrics import format_plan_value


USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
OAUTH_BETA = "oauth-2025-04-20"
USER_AGENT = "claude-cli/2.1.0 (external, cli)"
REQUIRED_SCOPES = ("user:profile",)
BASE_HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
    "anthropic-beta": OAUTH_BETA,
    "User-Agent": USER_AGENT,
}
OAUTH_TOKEN_URL = os.environ.get(
    "CLAUDE_CODE_OAUTH_TOKEN_URL", "https://platform.claude.com/v1/oauth/token"
)
OAUTH_CLIENT_ID = os.environ.get(
    "CLAUDE_CODE_OAUTH_CLIENT_ID", "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
)
CLAUDE_REFRESH_ATTEMPTS = 3
CLAUDE_REFRESH_GRACE_SECONDS = 2.0

CACHE_TTL = 120
ERROR_TTL = 15
ACCOUNTS_CACHE_NAME = "claude-homes"

# Accounts are fetched independently under one deadline well below
# agent_quota's 30-second provider deadline.
ACCOUNT_FETCH_DEADLINE = 24.0
MAX_CONCURRENT_ACCOUNT_FETCHES = 4

MAX_ERROR_LENGTH = 200
_ACCOUNT_SLOTS = threading.Semaphore(MAX_CONCURRENT_ACCOUNT_FETCHES)
_ACCOUNT_FETCHES: dict[str, "_AccountFetch"] = {}
_ACCOUNT_FETCHES_LOCK = threading.Lock()


class _AccountFetch:
    """One running account fetch, shared by every refresh that wants it."""

    __slots__ = ("done", "outcome", "thread")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.outcome: tuple[str, object] | None = None
        self.thread: threading.Thread | None = None


class _RefreshTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = 0
        self._idle = threading.Event()
        self._idle.set()

    def begin(self) -> None:
        with self._lock:
            self._active += 1
            self._idle.clear()

    def end(self) -> None:
        with self._lock:
            self._active -= 1
            if self._active <= 0:
                self._idle.set()

    def wait(self, timeout: float) -> bool:
        return self._idle.wait(max(0.0, timeout))


_ACTIVE_REFRESHES = _RefreshTracker()


class _SafeError(RuntimeError):
    """A controlled, user-facing error safe to cache and print."""


class _FatalClaudeAuthError(_SafeError):
    """A rejected or expired credential: retrying cannot succeed."""


class _AccountTimeout(_SafeError):
    """The per-account deadline expired; stop before making another request."""


def _account_deadline() -> float:
    deadline = ACCOUNT_FETCH_DEADLINE
    outer = common.ACTIVE_PROVIDER_TIMEOUT
    if isinstance(outer, (int, float)) and not isinstance(outer, bool) and outer > 0:
        # Leave room for the outer provider deadline while staying above the
        # Claude refresh reserve (16 s) during the normal 30 s fetch_all run.
        deadline = min(deadline, float(outer) * 0.85)
    return deadline


def _budget_timeout(deadline_at: float | None, default: float = 10.0) -> float:
    if deadline_at is None:
        return default
    remaining = deadline_at - time.monotonic()
    if remaining < 0.001:
        raise _AccountTimeout("timed out")
    return min(default, remaining)


def _sleep_within_budget(deadline_at: float | None, seconds: float) -> None:
    if deadline_at is not None:
        remaining = deadline_at - time.monotonic()
        if remaining <= 0:
            raise _AccountTimeout("timed out")
        if remaining <= seconds:
            raise _AccountTimeout("timed out before a retry")
    time.sleep(seconds)


def _exchange_refresh_token(
    refresh_token: str, timeout: float = 15
) -> tuple[str, str, float]:
    """Exchange a Claude refresh token using the CLI OAuth endpoint."""
    form = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": OAUTH_CLIENT_ID,
    }
    try:
        try:
            response = requests.post(
                OAUTH_TOKEN_URL,
                data=form,
                timeout=timeout,
            )
        except TypeError:
            # A test double for the transport may only accept JSON data.
            response = requests.post(
                OAUTH_TOKEN_URL,
                json=form,
                timeout=timeout,
            )
    except Exception:
        raise ClaudeRefreshTransient(
            "Could not reach the Claude token refresh endpoint"
        ) from None
    status = getattr(response, "status_code", None)
    if status != 200:
        code = status if isinstance(status, int) else "unknown"
        if status in (400, 401, 403):
            raise ClaudeRefreshRejected(
                f"Claude token refresh failed (HTTP {code}): the refresh token "
                "was rejected. Sign in again with the CLI."
            )
        raise ClaudeRefreshTransient(
            f"Claude token refresh endpoint unavailable (HTTP {code})"
        )
    try:
        payload = response.json()
    except Exception:
        raise ClaudeAccountError(
            "Claude token refresh returned an invalid response"
        ) from None
    if not isinstance(payload, dict):
        raise ClaudeAccountError("Claude token refresh returned an invalid response")
    access = payload.get("access_token")
    if not isinstance(access, str) or not access.strip():
        raise ClaudeAccountError("Claude token refresh returned no access token")
    rotated = payload.get("refresh_token")
    refresh = rotated.strip() if isinstance(rotated, str) and rotated.strip() else ""
    raw_lifetime = payload.get("expires_in", 28800)
    try:
        lifetime = float(raw_lifetime)
        valid_lifetime = (
            not isinstance(raw_lifetime, bool)
            and math.isfinite(lifetime)
            and lifetime > 0
        )
    except (TypeError, ValueError, OverflowError):
        valid_lifetime = False
        lifetime = 0.0
    if not valid_lifetime:
        lifetime = 28800.0
    return access.strip(), refresh, lifetime


def redact_secret(text: object, secret: str = "") -> str:
    """One safe error line: no credential material, no line breaks, bounded."""
    if isinstance(text, _SafeError):
        message = str(text)
        if secret:
            message = message.replace(secret, "***")
        return message[:MAX_ERROR_LENGTH] or "fetch failed"
    message = str(text)
    if secret:
        message = message.replace(secret, "***")
    message = common.redact_secrets(message)
    message = " ".join(message.split())
    return message[:MAX_ERROR_LENGTH] or "fetch failed"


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
    if kind == "weekly_scoped" or group == "weekly":
        return f"{model} 7d" if model else "7d"
    if model and kind == "weekly":
        return f"{model} 7d"
    return fallback.replace("_", " ").title()


_CLAUDE_FLAT_KEYS = {
    "five_hour",
    "seven_day",
    "seven_day_oauth_apps",
    "seven_day_opus",
    "seven_day_sonnet",
    "seven_day_routines",
    "seven_day_claude_routines",
    "seven_day_cowork",
    "seven_day_breakdown",
}


def _window_value(limit: Mapping[str, object]) -> float | None:
    key = "percent" if "percent" in limit else "utilization"
    return finite_float(limit.get(key))


def _window_equivalent(left: Mapping[str, object], right: Mapping[str, object]) -> bool:
    if _window_value(left) != _window_value(right):
        return False
    left_reset = left.get("resets_at")
    right_reset = right.get("resets_at")
    if left_reset and right_reset and str(left_reset) != str(right_reset):
        return False
    return True


def _flat_window_label(key: str) -> str | None:
    if key == "five_hour":
        return "5h"
    if key == "seven_day":
        return "7d"
    if key.startswith("seven_day_"):
        return f"{key.removeprefix('seven_day_').replace('_', ' ').title()} 7d"
    return None


def claude_limit_windows(
    usage: Mapping[str, object],
) -> list[tuple[str, Mapping[str, object]]]:
    """Return every usage bar supplied by Claude, merging flat and scoped sets.

    The OAuth usage response can carry the five-hour and seven-day windows as
    flat objects, as scoped entries in ``limits``, or both.  Both sets are
    decoded independently and equivalent entries are emitted once.  Missing
    credits, extra usage or either window set is tolerated.
    """
    candidates: list[tuple[str, Mapping[str, object]]] = []

    def add_candidate(label: str, limit: Mapping[str, object]) -> None:
        for existing_label, existing in candidates:
            if existing_label == label and _window_equivalent(existing, limit):
                return
        candidates.append((label, limit))

    for key, value in usage.items():
        label = _flat_window_label(key)
        if label is None or not isinstance(value, Mapping):
            continue
        if "utilization" not in value:
            continue
        add_candidate(label, value)
    limits = usage.get("limits")
    if isinstance(limits, list):
        for item in limits:
            if not isinstance(item, Mapping):
                continue
            if "percent" not in item and "utilization" not in item:
                continue
            label = _claude_limit_label(item, str(item.get("kind") or "Limit"))
            add_candidate(label, item)
    labels: dict[str, int] = {}
    windows: list[tuple[str, Mapping[str, object]]] = []
    for label, limit in candidates:
        labels[label] = labels.get(label, 0) + 1
        unique_label = label if labels[label] == 1 else f"{label} {labels[label]}"
        windows.append((unique_label, limit))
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


def _clean_flat_window(value: Mapping[str, object]) -> dict:
    return {
        key: value[key]
        for key in ("utilization", "resets_at")
        if key in value
    }


def _clean_limit_item(item: Mapping[str, object]) -> dict:
    cleaned = {
        key: item[key]
        for key in ("kind", "group", "percent", "utilization", "resets_at", "is_active")
        if key in item
    }
    scope = item.get("scope")
    if isinstance(scope, Mapping):
        model = scope.get("model")
        if isinstance(model, Mapping):
            cleaned["scope"] = {
                "model": {
                    key: model[key]
                    for key in ("id", "display_name")
                    if key in model
                }
            }
    return cleaned


def _clean_claude_payload(payload: Mapping[str, object]) -> dict:
    """Keep only the response fields this provider parses."""
    cleaned: dict[str, object] = {}
    for key, value in payload.items():
        if key in _CLAUDE_FLAT_KEYS and isinstance(value, Mapping):
            cleaned[key] = _clean_flat_window(value)
        elif key == "limits" and isinstance(value, list):
            cleaned["limits"] = [
                _clean_limit_item(item)
                for item in value
                if isinstance(item, Mapping)
            ]
        elif key == "extra_usage" and isinstance(value, Mapping):
            cleaned[key] = {
                field: value[field]
                for field in ("is_enabled", "monthly_limit", "used_credits", "utilization", "currency")
                if field in value
            }
        elif key == "credits" and isinstance(value, Mapping):
            cleaned[key] = {
                field: value[field]
                for field in ("has_credits", "unlimited", "balance")
                if field in value
            }
    return cleaned


def _valid_limit_value(limit: Mapping[str, object]) -> bool:
    key = "percent" if "percent" in limit else "utilization"
    value = limit.get(key)
    if isinstance(value, bool):
        return False
    return finite_float(value) is not None


def _check_usage_payload(usage_data: object) -> dict:
    if not isinstance(usage_data, dict) or not usage_data:
        raise _SafeError("Claude usage returned an invalid response")
    if "error" in usage_data:
        raise _SafeError("Claude usage returned an error response")
    windows = claude_limit_windows(usage_data)
    if not windows:
        raise _SafeError("Claude usage returned an invalid response")
    if all(_valid_limit_value(window) for _label, window in windows):
        return usage_data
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
        raise _SafeError("Claude usage returned an invalid response")
    return sanitized


def _read_profile(home: Path, *, ambient: bool = False) -> dict:
    candidates = []
    if ambient:
        default_home = Path.home() / ".claude"
        try:
            is_default = home.resolve() == default_home.resolve()
        except OSError:
            is_default = str(home) == str(default_home)
        if is_default and not os.environ.get("CLAUDE_CONFIG_DIR", "").strip():
            candidates.append(Path.home() / ".claude.json")
            candidates.append(home / ".claude.json")
        else:
            candidates.append(home / ".claude.json")
            candidates.append(Path.home() / ".claude.json")
    else:
        candidates.append(home / ".claude.json")
    for path in candidates:
        if path.is_symlink():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        account = data.get("oauthAccount") if isinstance(data, dict) else None
        if isinstance(account, dict) and account:
            return account
    return {}


def _extract_claude_identity(raw: dict) -> dict:
    identity = raw.get("identity")
    merged = dict(identity) if isinstance(identity, dict) else {}
    return merged


def _identity(
    account: dict,
    title: str,
    workspace_id: str,
    credential: dict | None,
    *,
    digest: str = "",
) -> dict:
    home = Path(account.get("home") or account.get("path") or "")
    is_ambient = bool(account.get("ambient")) or account.get("source") == "cli" or claude_accounts.is_ambient_home(home)
    profile = _read_profile(home, ambient=is_ambient)
    credential = credential or {}
    secrets = [
        str(credential.get("accessToken") or ""),
        str(credential.get("refreshToken") or ""),
    ]

    def clean(value: object) -> str:
        return common.redact_known_secret(str(value or ""), *secrets).strip()

    configured_title = str(account.get("title") or "").strip()
    subscription = str(credential.get("subscriptionType") or "").strip()
    api_plan = (
        str(profile.get("planDisplayName") or "").strip()
        or subscription
    )
    if configured_title:
        display_plan = configured_title
    elif api_plan:
        display_plan = format_plan_value(api_plan)
    else:
        display_plan = "Claude"
    return {
        "plan": clean(display_plan),
        "account_title": clean(configured_title),
        "team_name": clean(
            profile.get("organizationName")
            or profile.get("organizationRole")
            or ""
        ),
        "user_name": clean(
            profile.get("emailAddress") or profile.get("displayName") or ""
        ),
        "account_name": clean(profile.get("emailAddress") or ""),
        "account_id": clean(profile.get("accountUuid") or ""),
        "workspace_id": workspace_id,
        "credential_digest": digest,
        "key_fingerprint": clean(
            str(account.get("id") or account.get("card_id") or workspace_id or "")
        ),
        "source": "claude-home",
        "account": not account.get("ambient"),
    }


def _account_command(account: dict) -> str:
    home = str(account.get("home") or account.get("path") or "")
    if account.get("ambient"):
        return "claude auth login"
    return f"CLAUDE_CONFIG_DIR={home} claude auth login"


def _refresh_claude_account(
    account: dict, credential: dict, deadline_at: float | None
) -> dict:
    command = _account_command(account)
    home = Path(account.get("home") or account.get("path") or "")
    if (
        account.get("read_only")
        or account.get("ambient")
        or claude_accounts.is_ambient_home(home)
    ):
        raise _FatalClaudeAuthError(
            "Claude sign-in expired; sign in again with the CLI "
            f"({command})"
        )
    if not str(credential.get("refreshToken") or "").strip():
        raise _FatalClaudeAuthError(
            "Claude sign-in expired and has no refresh token; sign in again with "
            f"the CLI ({command})"
        )
    snapshot = {
        **account,
        "access_token": str(credential.get("accessToken") or ""),
        "refresh_token": str(credential.get("refreshToken") or ""),
        "read_only": False,
        "ambient": False,
    }
    attempts = 0
    while True:
        _ACTIVE_REFRESHES.begin()
        try:
            updated = claude_accounts.refresh_saved_account(
                snapshot,
                lambda token: _exchange_refresh_token(
                    token, timeout=_budget_timeout(deadline_at, 15.0)
                ),
                deadline=deadline_at,
            )
        except ClaudeRefreshTransient as error:
            if attempts >= CLAUDE_REFRESH_ATTEMPTS - 1:
                raise _SafeError(str(error)) from None
            attempts += 1
            _sleep_within_budget(deadline_at, attempts)
            continue
        except ClaudeRefreshDeferred as error:
            raise _AccountTimeout(str(error)) from None
        except ClaudeAccountError as error:
            message = str(error)
            if "sign in again" not in message:
                message = f"{message}. Sign in again with the CLI ({command})"
            raise _FatalClaudeAuthError(message) from None
        except Exception:
            raise _FatalClaudeAuthError("Claude token refresh failed") from None
        finally:
            _ACTIVE_REFRESHES.end()
        break
    if updated is None:
        raise _FatalClaudeAuthError(
            "The Claude account changed or was removed while its token was "
            "being refreshed."
        )
    return updated


def _fetch_claude_account_usage(
    account: dict, deadline_at: float | None = None
) -> tuple[dict, dict]:
    """Fetch one Claude directory's usage and return (payload, credential)."""
    home = Path(account.get("home") or account.get("path") or "")
    if not str(home):
        raise _SafeError("Claude account has no config directory")
    try:
        credential = claude_accounts.read_credentials(home)
    except ValueError as error:
        message = str(error)
        if account.get("legacy", {}).get("reauth_required") or account.get("legacy"):
            message = (
                "This account was migrated from claude.conf: re-auth with the CLI "
                f"in this directory; sign in again with the CLI "
                f"({_account_command(account)})."
            )
        else:
            message = f"{message}; sign in again with the CLI ({_account_command(account)})"
        raise _FatalClaudeAuthError(message) from None
    access_token = credential.get("accessToken")
    if not isinstance(access_token, str) or not access_token.strip():
        raise _FatalClaudeAuthError(
            "Claude credential has no access token; sign in again with the CLI "
            f"({_account_command(account)})"
        )
    access_token = access_token.strip()
    refreshed = False
    expires_at = credential.get("expiresAt")
    if isinstance(expires_at, (int, float)) and not isinstance(expires_at, bool):
        if 0 < expires_at <= time.time() * 1000 + 60_000:
            if (
                account.get("read_only")
                or account.get("ambient")
                or claude_accounts.is_ambient_home(home)
            ):
                raise _FatalClaudeAuthError(
                    "Claude sign-in expired; sign in again with the CLI "
                    f"({_account_command(account)})"
                )
            credential = _refresh_claude_account(account, credential, deadline_at)
            refreshed = True
            access_token = str(credential.get("accessToken") or "").strip()
            if not access_token:
                raise _FatalClaudeAuthError(
                    "Claude token refresh returned no usable access token; sign in "
                    f"again with the CLI ({_account_command(account)})"
                )
    scopes = credential.get("scopes")
    if isinstance(scopes, str):
        scopes = scopes.split()
    if isinstance(scopes, list) and scopes and not all(
        scope in scopes for scope in REQUIRED_SCOPES
    ):
        raise _FatalClaudeAuthError(
            "Claude sign-in is missing the user:profile scope; sign in again "
            f"with the CLI ({_account_command(account)})"
        )
    while True:
        digest = str(credential.get("_digest") or "")
        headers = {
            **BASE_HEADERS,
            "Authorization": f"Bearer {access_token}",
        }
        try:
            http = requests.Session()
        except Exception:
            raise _SafeError("Claude usage request failed (network error)") from None
        try:
            response = http.get(
                USAGE_URL,
                headers=headers,
                timeout=_budget_timeout(deadline_at),
            )
        except _AccountTimeout:
            raise
        except Exception as error:
            status = getattr(getattr(error, "response", None), "status_code", None)
            if isinstance(status, int):
                raise _SafeError(f"HTTP {status} from Claude usage endpoint") from None
            name = type(error).__name__.lower()
            if "timeout" in name:
                raise _SafeError("Claude usage request timed out") from None
            raise _SafeError("Claude usage request failed (network error)") from None
        status = getattr(response, "status_code", None)
        if status == 401:
            if (
                account.get("read_only")
                or account.get("ambient")
                or claude_accounts.is_ambient_home(home)
            ):
                raise _FatalClaudeAuthError(
                    "401 Unauthorized from Claude usage endpoint; sign in again with "
                    f"the CLI ({_account_command(account)})"
                )
            if refreshed:
                raise _FatalClaudeAuthError(
                    "401 Unauthorized after a token refresh: the new access token "
                    "was rejected too. Sign in again with the CLI "
                    f"({_account_command(account)})"
                )
            if not str(credential.get("refreshToken") or "").strip():
                raise _FatalClaudeAuthError(
                    "401 Unauthorized from Claude usage endpoint: no refresh token "
                    "is saved. Sign in again with the CLI "
                    f"({_account_command(account)})"
                )
            credential = _refresh_claude_account(account, credential, deadline_at)
            refreshed = True
            access_token = str(credential.get("accessToken") or "").strip()
            if not access_token:
                raise _FatalClaudeAuthError(
                    "Claude token refresh returned no usable access token; sign in "
                    f"again with the CLI ({_account_command(account)})"
                )
            continue
        if status == 403:
            raise _FatalClaudeAuthError(
                "403 Forbidden from Claude usage endpoint; the sign-in may lack "
                "the user:profile scope or is not allowed; sign in again with the "
                f"CLI ({_account_command(account)})"
            )
        if status == 429:
            raise _SafeError("429 Rate limited by Claude usage endpoint")
        if status != 200:
            code = status if isinstance(status, int) else "unknown"
            raise _SafeError(f"HTTP {code} from Claude usage endpoint")
        try:
            payload = response.json()
        except Exception:
            raise _SafeError("Claude usage returned an invalid response") from None
        payload = _check_usage_payload(payload)
        payload = _clean_claude_payload(payload)
        secrets = [
            access_token,
            str(credential.get("refreshToken") or ""),
        ]
        payload = common.redact_known_secret_json(payload, *secrets)
        return payload, credential


def _fetch_session_account_usage(
    account: dict, deadline_at: float | None = None
) -> tuple[dict, dict]:
    """Compatibility wrapper around the single-directory fetch."""
    return _fetch_claude_account_usage(account, deadline_at)


def _usage_item(
    payload: dict,
    account: dict,
    title: str,
    workspace_id: str,
    credential: dict,
) -> dict:
    digest = str(credential.get("_digest") or "")
    return {
        **payload,
        "identity": _identity(
            account, title, workspace_id, credential, digest=digest
        ),
        "source": "claude-home",
    }


def _error_item(
    message: object,
    account: dict,
    title: str,
    workspace_id: str,
    credential: dict | None = None,
) -> dict:
    digest = str((credential or {}).get("_digest") or "") or _account_digest_hint(
        account, credential
    )
    secret = ""
    if credential:
        secret = str(credential.get("accessToken") or "")
    if not secret:
        try:
            loaded = claude_accounts.read_credentials(Path(account.get("home") or ""))
            secret = str(loaded.get("accessToken") or "")
        except ValueError:
            secret = ""
    return {
        "identity": _identity(
            account, title, workspace_id, credential, digest=digest
        ),
        "source": "claude-home",
        "_error": {"message": redact_secret(message, secret)},
    }


def _account_digest_hint(account: dict, credential: dict | None = None) -> str:
    if credential and credential.get("_digest"):
        return str(credential["_digest"])
    home = Path(account.get("home") or account.get("path") or "")
    if not str(home):
        return ""
    try:
        loaded = claude_accounts.read_credentials(home)
    except ValueError:
        return ""
    return str(loaded.get("_digest") or "")


def _cache_identity(account: dict, title: str, workspace_id: str) -> dict[str, str]:
    credential = None
    try:
        credential = claude_accounts.read_credentials(Path(account.get("home") or ""))
    except ValueError:
        credential = None
    return {
        "workspaceId": workspace_id,
        "title": str(account.get("title") or "").strip(),
        "digest": str((credential or {}).get("_digest") or ""),
    }


def _cache_matches(data: object, expected: list[tuple[str, str, str]]) -> bool:
    """Whether cached account entries match titles, immutable ids and digests."""
    if not isinstance(data, list) or len(data) != len(expected):
        return False
    for item, (title, workspace_id, digest) in zip(data, expected):
        identity = item.get("identity") if isinstance(item, dict) else None
        if not isinstance(identity, dict):
            return False
        item_title = (
            identity.get("account_title")
            if "account_title" in identity
            else identity.get("plan")
        )
        if str(item_title or "") != str(title or ""):
            return False
        if str(identity.get("workspace_id") or "") != workspace_id:
            return False
        item_digest = str(identity.get("credential_digest") or "")
        if item_digest != digest:
            return False
    return True


def _has_error(data: object) -> bool:
    return isinstance(data, list) and any(
        isinstance(item, dict) and "_error" in item for item in data
    )


def _ttl_for(data: list[dict]) -> int:
    return ERROR_TTL if _has_error(data) else CACHE_TTL


def _fetch_key(account: dict, title: str, workspace_id: str) -> str:
    material = json.dumps(
        [
            workspace_id,
            account.get("home") or account.get("path") or "",
            account.get("id") or "",
            account.get("key") or "",
            account.get("index"),
            title,
        ],
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(material).hexdigest()[:24]


def _run_account_fetch(
    account: dict, deadline_at: float
) -> tuple[str, object]:
    if time.monotonic() >= deadline_at:
        return ("timeout", None)
    if not _ACCOUNT_SLOTS.acquire(timeout=max(0.0, deadline_at - time.monotonic())):
        return ("timeout", None)
    try:
        if time.monotonic() >= deadline_at:
            return ("timeout", None)
        result = _fetch_session_account_usage(account, deadline_at)
        if isinstance(result, tuple) and len(result) == 2:
            return ("ok", result)
        if isinstance(result, dict):
            if isinstance(result.get("usage"), dict):
                return ("ok", (result["usage"], {}))
            return ("ok", (result, {}))
        return ("ok", result)
    except _AccountTimeout:
        return ("timeout", None)
    except Exception as error:
        return ("error", error)
    finally:
        _ACCOUNT_SLOTS.release()


def _run_fetch_thread(
    key: str, account: dict, deadline_at: float, fetch: _AccountFetch
) -> None:
    try:
        outcome = _run_account_fetch(account, deadline_at)
    except BaseException as error:  # never leave a waiter without an outcome
        outcome = ("error", error)
    with _ACCOUNT_FETCHES_LOCK:
        fetch.outcome = outcome
        if _ACCOUNT_FETCHES.get(key) is fetch:
            del _ACCOUNT_FETCHES[key]
    fetch.done.set()


def _start_account_fetch_locked(
    key: str, account: dict, deadline_at: float
) -> _AccountFetch:
    fetch = _AccountFetch()
    _ACCOUNT_FETCHES[key] = fetch
    fetch.thread = threading.Thread(
        target=_run_fetch_thread,
        args=(key, account, deadline_at, fetch),
        daemon=True,
    )
    try:
        fetch.thread.start()
    except BaseException:
        if _ACCOUNT_FETCHES.get(key) is fetch:
            del _ACCOUNT_FETCHES[key]
        raise
    return fetch


def _fetch_session_usages_uncached(
    accounts: list[dict] | None = None,
    deadline_at: float | None = None,
    deadline_seconds: float | None = None,
) -> list[dict]:
    """Fetch every account concurrently under one internal deadline.

    One failing or slow account never hides healthy accounts: it becomes an
    error card carrying the same immutable workspace id and credential digest.
    Outstanding fetches are shared across refreshes under the module slot
    limit, so repeated refreshes cannot accumulate blocked requests.
    """
    accounts = accounts if accounts is not None else load_claude_accounts()
    titles = claude_account_titles(accounts)
    workspace_ids = _claude_workspace_ids(accounts)
    entries = list(zip(accounts, titles, workspace_ids))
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
        for index, (account, title, workspace_id) in enumerate(entries):
            key = _fetch_key(account, title, workspace_id)
            fetch = _ACCOUNT_FETCHES.get(key)
            if fetch is None:
                fetch = _start_account_fetch_locked(key, account, deadline_at)
            pending[index] = fetch

    outcomes: dict[int, tuple[str, object]] = {}
    for index, fetch in pending.items():
        remaining = max(0.0, deadline_at - time.monotonic())
        if fetch.done.wait(remaining) and fetch.outcome is not None:
            outcomes[index] = fetch.outcome
    usages: list[dict] = []
    for index, (account, title, workspace_id) in enumerate(entries):
        outcome = outcomes.get(index)
        if outcome is None or outcome[0] == "timeout":
            usages.append(
                _error_item(
                    timeout_label, account, title, workspace_id
                )
            )
        elif outcome[0] == "ok":
            payload, credential = outcome[1]
            usages.append(
                _usage_item(payload, account, title, workspace_id, credential)
            )
        else:
            usages.append(
                _error_item(outcome[1], account, title, workspace_id)
            )
    return usages


def _account_cache_name(account: dict, title: str, workspace_id: str) -> str:
    return claude_accounts.account_cache_name(account, title, workspace_id)


def _clean_account_caches(accounts: list[dict], titles: list[str], workspace_ids: list[str]) -> None:
    keep = {
        _account_cache_name(account, title, workspace_id)
        for account, title, workspace_id in zip(accounts, titles, workspace_ids)
    }
    keep.add(claude_accounts.ambient_cache_name())
    try:
        for pattern in ("claude-home-*.json", "claude-home-*.updating"):
            for path in common.CACHE_DIR.glob(pattern):
                name = path.name
                stem = name[: -len(".updating")] if name.endswith(".updating") else path.stem
                if stem not in keep:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
    except OSError:
        pass


def _get_session_usages(accounts: list[dict]) -> list[dict]:
    """Fetch all accounts, caching each directory under a stable name.

    The cache name is built from the workspace id, display title and config
    directory path, not the credential.  A cached item is accepted only when
    its identity matches the configured title, immutable workspace id and the
    exact digest of the current credential file.  A mismatch, including a
    credential replaced while a request is in flight, forces a ``ttl=0``
    refetch and the stale generation is never served.
    """
    deadline_seconds = _account_deadline()
    deadline_at = time.monotonic() + deadline_seconds
    wait_until = time.monotonic() + deadline_seconds / 2
    titles = claude_account_titles(accounts)
    workspace_ids = _claude_workspace_ids(accounts)
    _clean_account_caches(accounts, titles, workspace_ids)
    entries = list(zip(accounts, titles, workspace_ids))
    results: list[object] = [None] * len(entries)

    def fetch_one(index: int) -> None:
        account, title, workspace_id = entries[index]
        cache_name = _account_cache_name(account, title, workspace_id)

        def fetch() -> list[dict]:
            return _fetch_session_usages_uncached(
                [account],
                deadline_at=deadline_at,
                deadline_seconds=deadline_seconds,
            )

        def matches_current(data: object) -> bool:
            current = _cache_identity(account, title, workspace_id)
            return _cache_matches(
                [data[0]] if isinstance(data, list) and data else [],
                [(current["title"], current["workspaceId"], current["digest"])],
            )

        try:
            data = get_cached_or_fetch(
                cache_name,
                fetch,
                ttl=CACHE_TTL,
                ttl_for=_ttl_for,
                wait_timeout=max(0.0, wait_until - time.monotonic()),
            )
            if not matches_current(data):
                data = get_cached_or_fetch(
                    cache_name,
                    fetch,
                    ttl=0,
                    ttl_for=_ttl_for,
                    policy_ttl=CACHE_TTL,
                    wait_timeout=max(0.0, wait_until - time.monotonic()),
                )
                if not matches_current(data):
                    data = []
            if isinstance(data, list) and data:
                item = data[0]
                events = common.take_cache_events()
                if isinstance(item, dict) and events:
                    item = {**item, "_cache_event": events[-1]}
                results[index] = item
            else:
                results[index] = _error_item(
                    "Claude usage returned an invalid response",
                    account,
                    title,
                    workspace_id,
                )
        except Exception as error:
            results[index] = _error_item(error, account, title, workspace_id)

    threads = [
        threading.Thread(target=fetch_one, args=(index,), daemon=True)
        for index in range(len(entries))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=max(0.0, deadline_at - time.monotonic()))
    # Let a refresh that started before its reserve finish persisting its
    # single-use token rotation before a one-shot caller exits.
    _ACTIVE_REFRESHES.wait(CLAUDE_REFRESH_GRACE_SECONDS)
    usages: list[dict] = []
    for index, (account, title, workspace_id) in enumerate(entries):
        result = results[index]
        if result is None:
            result = _error_item(
                f"timed out after {deadline_seconds:g}s",
                account,
                title,
                workspace_id,
            )
        if not isinstance(result, dict):
            result = _error_item(result, account, title, workspace_id)
        usages.append(result)
    return usages


def load_claude_accounts(
    config_path=None, *, fallback_to_browser: bool = True, homes_dir: Path | None = None
) -> list[dict]:
    """Claude accounts from claude-homes, or the user's own ``~/.claude`` fallback.

    Saved directories replace the ambient fallback whenever any exist.  The
    ambient fallback is read-only and never refreshed or written.
    """
    if config_path is not None and homes_dir is None:
        if str(config_path).endswith(".conf"):
            legacy = Path(config_path)
            homes_dir = legacy.parent / "claude-homes"
        else:
            homes_dir = Path(config_path)
    if homes_dir is not None:
        accounts = load_saved_accounts(homes_dir)
    else:
        accounts = load_saved_accounts()
    if not fallback_to_browser or accounts:
        return accounts
    ambient_dir = claude_accounts.ambient_dir_default()
    ambient = {
        "id": "cli",
        "card_id": "cli",
        "title": "",
        "index": 1,
        "home": str(ambient_dir),
        "path": str(ambient_dir),
        "source": "cli",
        "ambient": True,
        "read_only": True,
        "legacy": {},
    }
    return [*accounts, ambient]


def get_claude_usage(browsers: list[str] | None = None) -> dict | list[dict]:
    """Fetch Claude usage for every managed directory, or the ambient account."""
    del browsers  # browser cookies were removed; argument kept for call-site compatibility
    accounts = load_claude_accounts()
    return _get_session_usages(accounts)


def _print_one(usage: dict) -> bool:
    identity = _extract_claude_identity(usage)
    print(f"Plan              : {identity.get('plan') or 'Unknown'}")
    if identity.get("team_name"):
        print(f"Team              : {identity['team_name']}")
    print(
        f"User              : "
        f"{identity.get('user_name') or identity.get('account_name') or 'Unknown'}"
    )
    error = usage.get("_error") if isinstance(usage, dict) else None
    if isinstance(error, dict):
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


def main() -> None:
    parser = argparse.ArgumentParser(description="Print Claude subscription usage to terminal.")
    parser.parse_args()
    try:
        usage = get_claude_usage()
    except Exception as e:
        print(f"[!] {redact_secret(e)}", file=sys.stderr)
        sys.exit(1)
    if not print_cli(usage):
        sys.exit(1)


if __name__ == "__main__":
    main()
