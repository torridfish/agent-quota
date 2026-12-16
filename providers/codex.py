"""ChatGPT Codex usage from official CLI config directories.

Each account is a directory with the Codex CLI's native ``auth.json``
(``CODEX_HOME``).  Its OAuth access token is sent to
``chatgpt.com/backend-api/wham/usage`` with the ``ChatGPT-Account-Id`` header.
No browser cookies, Cloudflare warm-up or Chrome impersonation are used.

Owned directories may have an expired OAuth token refreshed under the
credential-file lock with compare-and-swap persistence.  The user's own
``~/.codex`` account is read-only: it is never refreshed or written, and an
expired or rejected token tells the user to sign in again with the CLI.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from queue import Empty, Queue

from curl_cffi import requests

import codex_accounts
import common
from codex_accounts import (
    CodexAccountError,
    CodexRefreshDeferred,
    CodexRefreshRejected,
    CodexRefreshTransient,
    account_ids,
    account_titles,
    load_saved_accounts,
)
from common import (
    CACHE_TTL,
    finite_float,
    format_eta,
    get_cached_or_fetch,
    parse_window_direct,
)
from providers.metrics import (
    Metric,
    format_plan_value,
    is_weekly_window,
    pad_reset,
    window_reset,
)


USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
BASE_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "agent-quota/codex",
}
OAUTH_TOKEN_URL = codex_accounts.OAUTH_TOKEN_URL
OAUTH_CLIENT_ID = codex_accounts.OAUTH_CLIENT_ID

ACCOUNTS_CACHE_NAME = "codex-homes"
ACCOUNTS_CACHE_TTL = 120
ACCOUNTS_ERROR_TTL = 15
ACCOUNTS_REQUEST_ATTEMPTS = 3
ACCOUNTS_FETCH_WORKERS = 4
ACCOUNTS_DEADLINE_SECONDS = 24.0
ACCOUNTS_POLL_SECONDS = 0.05
ACCOUNTS_REFRESH_GRACE_SECONDS = 2.0

_ACCOUNT_SLOTS = threading.Semaphore(ACCOUNTS_FETCH_WORKERS)
_ACCOUNT_FETCHES: dict[str, "_AccountFetch"] = {}
_ACCOUNT_FETCHES_LOCK = threading.Lock()


class _AccountFetch:
    """One running account fetch, shared by every refresh that wants it."""

    __slots__ = ("done", "outcome", "thread")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.outcome: tuple[str, object] | None = None
        self.thread: threading.Thread | None = None


class _SafeError(RuntimeError):
    """A controlled, user-facing error safe to cache and print."""


class _FatalAccountError(_SafeError):
    """Account error retries cannot fix (rejected or expired credentials)."""


class _DeadlineReached(_SafeError):
    """The account's share of the fetch deadline ran out."""


class _RefreshTracker:
    """Counts refresh attempts so the caller can wait out one in flight."""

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


def _budget_timeout(deadline: float | None, default: float = 10.0) -> float:
    if deadline is None:
        return default
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _DeadlineReached("Codex account fetch deadline reached")
    return max(0.1, min(default, remaining))


def _sleep_within_budget(deadline: float | None, seconds: float) -> None:
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _DeadlineReached("Codex account fetch deadline reached")
        if remaining <= seconds:
            raise _DeadlineReached(
                "Codex account fetch deadline reached before a retry"
            )
    time.sleep(seconds)


def is_read_only(account: dict) -> bool:
    if account.get("read_only") or account.get("ambient"):
        return True
    home = account.get("home") or account.get("path") or ""
    return bool(home) and codex_accounts.is_ambient_home(home)


def _account_command(account: dict) -> str:
    home = str(account.get("home") or account.get("path") or "")
    if account.get("ambient"):
        return "codex login"
    return f"CODEX_HOME={home} codex login"


def _exchange_refresh_token(
    refresh_token: str, timeout: float = 15
) -> tuple[str, str, str]:
    """Exchange a Codex CLI refresh token for a fresh access token.

    Every raised message is controlled: transport text is never echoed
    because it may carry the token that was sent.
    """
    try:
        response = requests.post(
            OAUTH_TOKEN_URL,
            json={
                "client_id": OAUTH_CLIENT_ID,
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
            timeout=timeout,
        )
    except Exception:
        raise CodexRefreshTransient(
            "Could not reach the Codex token refresh endpoint"
        ) from None
    status = getattr(response, "status_code", None)
    if status != 200:
        code = status if isinstance(status, int) else "unknown"
        if status in (400, 401, 403):
            raise CodexRefreshRejected(
                f"Codex token refresh failed (HTTP {code}): the refresh token "
                "was rejected. Sign in again with the CLI."
            )
        raise CodexRefreshTransient(
            f"Codex token refresh endpoint unavailable (HTTP {code})"
        )
    try:
        payload = response.json()
    except Exception:
        raise CodexAccountError(
            "Codex token refresh returned an invalid response"
        ) from None
    if not isinstance(payload, dict):
        raise CodexAccountError("Codex token refresh returned an invalid response")
    access = payload.get("access_token")
    if not isinstance(access, str) or not access.strip():
        raise CodexAccountError("Codex token refresh returned no access token")
    rotated = payload.get("refresh_token")
    refresh = rotated.strip() if isinstance(rotated, str) and rotated.strip() else ""
    raw_id_token = payload.get("id_token")
    id_token = (
        raw_id_token.strip()
        if isinstance(raw_id_token, str) and raw_id_token.strip()
        else ""
    )
    return access.strip(), refresh, id_token


def _usage_headers(access_token: str, account_id: str) -> dict[str, str]:
    headers = {
        **BASE_HEADERS,
        "Authorization": f"Bearer {access_token}",
    }
    if account_id:
        headers["ChatGPT-Account-Id"] = account_id
    return headers


def _scalar(value: object) -> bool:
    return isinstance(value, (str, int, float, bool)) or value is None


def _clean_codex_window(value: object) -> dict:
    if not isinstance(value, Mapping):
        return {}
    allowed = ("used_percent", "reset_at", "resets_at", "limit_window_seconds")
    return {key: value[key] for key in allowed if key in value and _scalar(value[key])}


def _clean_codex_limit(value: object) -> dict:
    if not isinstance(value, Mapping):
        return {}
    allowed = (
        "limit",
        "used",
        "remaining",
        "remaining_percent",
        "used_percent",
        "limit_percent",
        "reset_at",
        "resets_at",
        "reset_after_seconds",
        "unit",
        "currency",
        "amount",
    )
    return {key: value[key] for key in allowed if key in value and _scalar(value[key])}


def _clean_codex_rate_limit(value: object) -> dict:
    if not isinstance(value, Mapping):
        return {}
    cleaned: dict[str, object] = {}
    for key in ("primary_window", "secondary_window"):
        if key in value:
            cleaned[key] = _clean_codex_window(value[key])
    for key in ("individual_limit", "individualLimit"):
        if key in value:
            cleaned[key] = _clean_codex_limit(value[key])
    for key in ("allowed", "limit_reached", "limitReached"):
        if key in value and _scalar(value[key]):
            cleaned[key] = value[key]
    return cleaned


def _clean_codex_credits(value: object) -> dict:
    if not isinstance(value, Mapping):
        return {}
    allowed = ("has_credits", "unlimited", "balance")
    return {key: value[key] for key in allowed if key in value and _scalar(value[key])}


def _clean_codex_spend_control(value: object) -> dict:
    if not isinstance(value, Mapping):
        return {}
    cleaned: dict[str, object] = {}
    if "reached" in value and _scalar(value["reached"]):
        cleaned["reached"] = value["reached"]
    for key in ("individual_limit", "individualLimit"):
        if key in value:
            cleaned[key] = _clean_codex_limit(value[key])
    return cleaned


def _clean_codex_additional_limits(value: object) -> list[dict]:
    if not isinstance(value, list):
        return []
    cleaned: list[dict] = []
    for item in value:
        if not isinstance(item, Mapping):
            continue
        entry: dict[str, object] = {}
        for key in ("limit_name", "metered_feature", "name", "id"):
            if key in item and isinstance(item[key], str):
                entry[key] = item[key]
        if "rate_limit" in item:
            entry["rate_limit"] = _clean_codex_rate_limit(item["rate_limit"])
        cleaned.append(entry)
    return cleaned


def _clean_codex_usage_payload(payload: Mapping[str, object]) -> dict:
    """Keep only the known Codex usage fields, recursively."""
    cleaned: dict[str, object] = {}
    for key in ("plan_type", "account_id", "accountId", "email"):
        if key in payload and _scalar(payload[key]):
            cleaned[key] = payload[key]
    if "rate_limit" in payload:
        cleaned["rate_limit"] = _clean_codex_rate_limit(payload["rate_limit"])
    for key, value in payload.items():
        if key == "rate_limit" or not isinstance(key, str):
            continue
        if key.endswith("_rate_limit") and isinstance(value, Mapping):
            cleaned[key] = _clean_codex_rate_limit(value)
    if "credits" in payload:
        cleaned["credits"] = _clean_codex_credits(payload["credits"])
    if "spend_control" in payload:
        cleaned["spend_control"] = _clean_codex_spend_control(payload["spend_control"])
    if "spendControl" in payload:
        cleaned["spendControl"] = _clean_codex_spend_control(payload["spendControl"])
    if "individual_limit" in payload:
        cleaned["individual_limit"] = _clean_codex_limit(payload["individual_limit"])
    if "individualLimit" in payload:
        cleaned["individualLimit"] = _clean_codex_limit(payload["individualLimit"])
    if "additional_rate_limits" in payload:
        cleaned["additional_rate_limits"] = _clean_codex_additional_limits(
            payload["additional_rate_limits"]
        )
    return cleaned


def _safe_request_error(error: Exception) -> str:
    status = getattr(getattr(error, "response", None), "status_code", None)
    if isinstance(status, int):
        return f"HTTP {status}"
    name = type(error).__name__
    if "timeout" in name.lower():
        return "timeout"
    if "ssl" in name.lower() or "tls" in name.lower():
        return "TLS error"
    return "network error"


def _refresh_account(
    account: dict,
    auth: dict,
    *,
    deadline: float | None,
    refreshing: _RefreshTracker | None,
) -> dict:
    command = _account_command(account)
    if is_read_only(account):
        raise _FatalAccountError(
            "Codex sign-in expired; sign in again with the CLI "
            f"({command})"
        )
    if not auth.get("refresh_token"):
        raise _FatalAccountError(
            "Codex sign-in expired and has no refresh token; sign in again with "
            f"the CLI ({command})"
        )
    snapshot = {
        **account,
        "access_token": auth.get("access_token", ""),
        "refresh_token": auth.get("refresh_token", ""),
        "read_only": False,
        "ambient": False,
    }
    attempts = 0
    while True:
        if refreshing is not None:
            refreshing.begin()
        try:
            updated = codex_accounts.refresh_saved_account(
                snapshot,
                lambda token: _exchange_refresh_token(
                    token, timeout=_budget_timeout(deadline, 15)
                ),
                deadline=deadline,
            )
        except CodexRefreshTransient as error:
            if attempts >= ACCOUNTS_REQUEST_ATTEMPTS - 1:
                raise _SafeError(str(error)) from None
            attempts += 1
            _sleep_within_budget(deadline, attempts)
            continue
        except CodexRefreshDeferred as error:
            raise _DeadlineReached(str(error)) from None
        except CodexAccountError as error:
            message = str(error)
            if "sign in again" not in message:
                message = f"{message}. Sign in again with the CLI ({command})"
            raise _FatalAccountError(message) from None
        except Exception:
            raise _FatalAccountError("Codex token refresh failed") from None
        finally:
            if refreshing is not None:
                refreshing.end()
        break
    if updated is None:
        raise _FatalAccountError(
            "The Codex account directory changed or was removed while its token "
            "was being refreshed."
        )
    return updated


def _fetch_codex_account_usage_uncached(
    account: dict,
    *,
    deadline: float | None = None,
    refreshing: _RefreshTracker | None = None,
    ambiguous_ids: set[str] | None = None,
) -> tuple[dict, dict]:
    """Fetch one Codex directory's usage, returning (usage, used_auth)."""
    del ambiguous_ids
    home = Path(account.get("home") or account.get("path") or "")
    if not str(home):
        raise _SafeError("Codex account has no config directory")
    command = _account_command(account)
    try:
        auth = codex_accounts.read_auth_json(home)
    except ValueError as error:
        message = str(error)
        if account.get("legacy"):
            message = (
                "This account was migrated from codex.conf: re-auth with the CLI "
                f"in this directory; sign in again with the CLI ({command})."
            )
        else:
            message = f"{message}; sign in again with the CLI ({command})"
        raise _FatalAccountError(message) from None
    mode = auth.get("mode")
    if mode == "api_key":
        raise _FatalAccountError(
            "Codex auth.json contains an OpenAI API key, not a ChatGPT OAuth "
            "sign-in. Only ChatGPT OAuth works with wham/usage; run "
            f"`{command}`."
        )
    if mode == "pat":
        raise _FatalAccountError(
            "Codex auth.json contains a personal access token, not a ChatGPT "
            "OAuth sign-in. Only ChatGPT OAuth works with wham/usage; run "
            f"`{command}`."
        )
    if mode != "oauth":
        raise _FatalAccountError(
            "Codex auth.json contains no recognized OAuth sign-in; sign in "
            f"again with the CLI ({command})"
        )
    now_ms = time.time() * 1000
    expires_at = auth.get("expires_at")
    needs_refresh = isinstance(expires_at, (int, float)) and expires_at <= now_ms + 60_000
    refreshed = False
    if needs_refresh:
        if is_read_only(account):
            raise _FatalAccountError(
                "Codex sign-in expired; sign in again with the CLI "
                f"({command})"
            )
        if not auth.get("refresh_token"):
            raise _FatalAccountError(
                "Codex sign-in expired with no refresh token; sign in again with "
                f"the CLI ({command})"
            )
        auth = _refresh_account(
            account, auth, deadline=deadline, refreshing=refreshing
        )
        refreshed = True

    transient_attempts = 0
    while True:
        try:
            request_timeout = _budget_timeout(deadline, 10)
            try:
                http = requests.Session()
            except Exception:
                raise _SafeError(
                    "Codex usage request failed (network error)"
                ) from None
            try:
                response = http.get(
                    USAGE_URL,
                    headers=_usage_headers(
                        str(auth.get("access_token") or ""),
                        str(auth.get("account_id") or ""),
                    ),
                    timeout=_budget_timeout(deadline, request_timeout),
                )
            except _DeadlineReached:
                raise
            except Exception as error:
                transient_attempts += 1
                if transient_attempts >= ACCOUNTS_REQUEST_ATTEMPTS:
                    raise _SafeError(
                        "Codex usage request failed "
                        f"({_safe_request_error(error)})"
                    ) from None
                _sleep_within_budget(deadline, transient_attempts)
                continue
            status = getattr(response, "status_code", None)
            if status == 401:
                if is_read_only(account):
                    raise _FatalAccountError(
                        "401 Unauthorized from the Codex usage endpoint; sign in "
                        f"again with the CLI ({command})"
                    )
                if refreshed:
                    raise _FatalAccountError(
                        "401 Unauthorized after a token refresh: the new access "
                        "token was rejected too. Sign in again with the CLI "
                        f"({command})"
                    )
                if not auth.get("refresh_token"):
                    raise _FatalAccountError(
                        "401 Unauthorized from the Codex usage endpoint: no "
                        "refresh token is saved. Sign in again with the CLI "
                        f"({command})"
                    )
                auth = _refresh_account(
                    account, auth, deadline=deadline, refreshing=refreshing
                )
                refreshed = True
                continue
            if status == 429:
                transient_attempts += 1
                if transient_attempts >= ACCOUNTS_REQUEST_ATTEMPTS:
                    raise _SafeError("429 Rate limited by Codex usage endpoint")
                _sleep_within_budget(deadline, transient_attempts)
                continue
            if not isinstance(status, int):
                raise _SafeError("Codex usage request failed")
            if status >= 500:
                transient_attempts += 1
                if transient_attempts >= ACCOUNTS_REQUEST_ATTEMPTS:
                    raise _SafeError(f"HTTP {status} from Codex usage endpoint")
                _sleep_within_budget(deadline, transient_attempts)
                continue
            if status != 200:
                raise _SafeError(f"HTTP {status} from Codex usage endpoint")
            try:
                usage_data = response.json()
            except Exception:
                raise _SafeError("Codex usage returned an invalid response") from None
            if not isinstance(usage_data, dict):
                raise _SafeError("Codex usage returned an invalid response")
            if "error" in usage_data and not usage_data.get("rate_limit"):
                raise _SafeError("Codex usage returned an error response")
            usage_data = _clean_codex_usage_payload(usage_data)
            usage_data = common.redact_known_secret_json(
                usage_data,
                auth.get("access_token"),
                auth.get("refresh_token"),
                auth.get("id_token"),
            )
            return usage_data, auth
        except _DeadlineReached:
            raise
        except (_FatalAccountError, _SafeError):
            raise


_fetch_codex_account_usage = _fetch_codex_account_usage_uncached


def _extract_codex_identity(
    usage_data: dict, session_data: dict, workspace_name: str = ""
) -> dict:
    session = session_data if isinstance(session_data, dict) else {}
    account = session.get("account") or {}
    user = session.get("user") or {}
    team_name = (
        account.get("name")
        or account.get("displayName")
        or account.get("organizationName")
        or account.get("workspaceName")
        or workspace_name
    )
    return {
        "plan": usage_data.get("plan_type") or account.get("planType"),
        "account_plan": account.get("planType") or "",
        "team_name": team_name or "",
        "workspace_id": account.get("id") or "",
        "organization_id": account.get("organizationId") or account.get("id") or "",
        "user_name": user.get("name") or "",
        "account_name": user.get("email") or usage_data.get("email") or "",
        "account_kind": account.get("structure") or "",
    }


def extract_codex_identity(raw: dict) -> dict:
    identity = raw.get("identity")
    merged = dict(identity) if isinstance(identity, dict) else {}
    fresh = _extract_codex_identity(raw, raw.get("_session") or {})
    for key, value in fresh.items():
        if value not in (None, "") and not merged.get(key):
            merged[key] = value
    return merged


def _account_digest(account: dict, auth: dict | None = None) -> str:
    if auth and auth.get("digest"):
        return str(auth["digest"])
    home = Path(account.get("home") or account.get("path") or "")
    if not str(home):
        return ""
    try:
        return str(codex_accounts.read_auth_json(home).get("digest") or "")
    except ValueError:
        return ""


def _credential_digest(account: dict, title: str = "") -> str:
    if account.get("digest"):
        return str(account["digest"])
    if account.get("access_token") is not None or account.get("refresh_token") is not None:
        material = "\x00".join(
            (
                str(account.get("access_token") or account.get("key") or ""),
                str(account.get("refresh_token") or ""),
                str(account.get("account_id") or ""),
                str(title or ""),
            )
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]
    return _account_digest(account)


def _identity(
    usage_data: dict,
    account: dict,
    title: str,
    workspace_id: str,
    auth: dict | None,
) -> dict:
    identity = _extract_codex_identity(usage_data, {})
    configured_title = str(account.get("title") or "").strip()
    digest = _account_digest(account, auth)
    api_plan = str(identity.get("plan") or "").strip()
    identity["api_plan"] = api_plan
    identity["workspace_id"] = workspace_id
    identity["account_title"] = configured_title
    identity["credential_digest"] = digest
    identity["key_fingerprint"] = str(
        account.get("id") or account.get("card_id") or workspace_id or ""
    )
    identity["source"] = "codex-home"
    identity["account"] = not account.get("ambient")
    if configured_title:
        identity["plan"] = configured_title
    elif api_plan:
        identity["plan"] = format_plan_value(api_plan)
    else:
        identity["plan"] = ""
    return identity


def _failed_identity(
    account: dict, title: str, workspace_id: str, digest: str
) -> dict:
    configured_title = str(account.get("title") or "").strip()
    identity = _extract_codex_identity({}, {})
    identity.update(
        {
            "plan": configured_title or title,
            "team_name": "",
            "user_name": "",
            "account_name": "",
            "workspace_id": workspace_id,
            "account_title": configured_title,
            "credential_digest": digest,
            "key_fingerprint": str(
                account.get("id") or account.get("card_id") or workspace_id or ""
            ),
            "source": "codex-home",
            "account": not account.get("ambient"),
        }
    )
    return identity


def _account_secrets(account: dict) -> tuple[str, ...]:
    try:
        auth = codex_accounts.read_auth_json(Path(account.get("home") or ""))
    except ValueError:
        return ()
    values = (
        auth.get("access_token"),
        auth.get("refresh_token"),
        auth.get("id_token"),
    )
    return tuple(str(value) for value in values if isinstance(value, str) and value)


def _account_error_message(error: Exception, account: dict | None = None) -> str:
    if isinstance(error, (CodexAccountError, _SafeError)):
        message = str(error)
    else:
        message = "Codex account fetch failed"
    if account:
        message = common.redact_known_secret(message, *_account_secrets(account))
    return common.redact_secrets(message)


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
    account: dict,
    deadline_at: float,
    refreshing: _RefreshTracker,
) -> tuple[str, object]:
    if time.monotonic() >= deadline_at:
        return ("timeout", None)
    if not _ACCOUNT_SLOTS.acquire(timeout=max(0.0, deadline_at - time.monotonic())):
        return ("timeout", None)
    try:
        if time.monotonic() >= deadline_at:
            return ("timeout", None)
        result = _fetch_codex_account_usage_uncached(
            account, deadline=deadline_at, refreshing=refreshing
        )
        if isinstance(result, tuple) and len(result) == 2:
            return ("ok", result)
        if isinstance(result, dict):
            return ("ok", (result, {}))
        return ("ok", result)
    except _DeadlineReached:
        return ("timeout", None)
    except Exception as error:
        return ("error", error)
    finally:
        _ACCOUNT_SLOTS.release()


def _run_fetch_thread(
    key: str,
    account: dict,
    deadline_at: float,
    refreshing: _RefreshTracker,
    fetch: _AccountFetch,
) -> None:
    try:
        outcome = _run_account_fetch(account, deadline_at, refreshing)
    except BaseException as error:
        outcome = ("error", error)
    with _ACCOUNT_FETCHES_LOCK:
        fetch.outcome = outcome
        if _ACCOUNT_FETCHES.get(key) is fetch:
            del _ACCOUNT_FETCHES[key]
    fetch.done.set()


def _start_account_fetch_locked(
    key: str,
    account: dict,
    deadline_at: float,
    refreshing: _RefreshTracker,
) -> _AccountFetch:
    fetch = _AccountFetch()
    _ACCOUNT_FETCHES[key] = fetch
    fetch.thread = threading.Thread(
        target=_run_fetch_thread,
        args=(key, account, deadline_at, refreshing, fetch),
        daemon=True,
    )
    try:
        fetch.thread.start()
    except BaseException:
        if _ACCOUNT_FETCHES.get(key) is fetch:
            del _ACCOUNT_FETCHES[key]
        raise
    return fetch


def _fetch_codex_account_usages_uncached(
    accounts: list[dict],
    deadline_at: float | None = None,
    deadline_seconds: float | None = None,
    refreshing: _RefreshTracker | None = None,
) -> list[dict]:
    titles = account_titles(accounts)
    workspace_ids = account_ids(accounts)
    if deadline_seconds is None:
        deadline_seconds = (
            ACCOUNTS_DEADLINE_SECONDS
            if deadline_at is None
            else max(0.0, deadline_at - time.monotonic())
        )
    if deadline_at is None:
        deadline_at = time.monotonic() + deadline_seconds
    timeout_label = f"timed out after {deadline_seconds:g}s"
    tracker = refreshing if refreshing is not None else _ACTIVE_REFRESHES
    entries = list(zip(accounts, titles, workspace_ids))

    pending: dict[int, _AccountFetch] = {}
    with _ACCOUNT_FETCHES_LOCK:
        for index, (account, title, workspace_id) in enumerate(entries):
            key = _fetch_key(account, title, workspace_id)
            fetch = _ACCOUNT_FETCHES.get(key)
            if fetch is None:
                fetch = _start_account_fetch_locked(
                    key, account, deadline_at, tracker
                )
            pending[index] = fetch

    outcomes: dict[int, tuple[str, object]] = {}
    for index, fetch in pending.items():
        remaining = max(0.0, deadline_at - time.monotonic())
        if fetch.done.wait(remaining) and fetch.outcome is not None:
            outcomes[index] = fetch.outcome

    usages: list[dict] = []
    for index, (account, title, workspace_id) in enumerate(entries):
        outcome = outcomes.get(index)
        if outcome is not None and outcome[0] == "ok":
            usage_data, used_auth = outcome[1]
            usages.append(
                {
                    **usage_data,
                    "identity": _identity(
                        usage_data, account, title, workspace_id, used_auth
                    ),
                    "source": "codex-home",
                }
            )
            continue
        if outcome is None or outcome[0] == "timeout":
            message = (
                "Codex account fetch did not finish in time; "
                "the other accounts were kept"
            )
        else:
            message = _account_error_message(outcome[1], account)
        digest = _account_digest(account)
        usages.append(
            {
                "identity": _failed_identity(
                    account, title, workspace_id, digest
                ),
                "_error": {"message": message},
            }
        )
    return usages


def _account_cache_name(account: dict, title: str, workspace_id: str) -> str:
    return codex_accounts.account_cache_name(account, title, workspace_id)


def _clean_account_caches(accounts: list[dict], titles: list[str], workspace_ids: list[str]) -> None:
    keep = {
        _account_cache_name(account, title, workspace_id)
        for account, title, workspace_id in zip(accounts, titles, workspace_ids)
    }
    keep.add(codex_accounts.ambient_cache_name())
    try:
        for pattern in ("codex-home-*.json", "codex-home-*.updating"):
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


def _expected_from_item(item: object) -> tuple[str, str, str]:
    identity = item.get("identity") if isinstance(item, dict) else None
    identity = identity if isinstance(identity, dict) else {}
    return (
        str(identity.get("account_title") or ""),
        str(identity.get("workspace_id") or ""),
        str(identity.get("credential_digest") or ""),
    )


def _cache_matches(data: object, expected: list[tuple[str, str, str]]) -> bool:
    if not isinstance(data, list) or len(data) != len(expected):
        return False
    for item, (title, workspace_id, digest) in zip(data, expected):
        identity = item.get("identity") if isinstance(item, dict) else None
        if not isinstance(identity, dict):
            return False
        if str(identity.get("account_title") or "") != title:
            return False
        if str(identity.get("workspace_id") or "") != workspace_id:
            return False
        if str(identity.get("credential_digest") or "") != digest:
            return False
    return True


def _has_account_error(data: object) -> bool:
    return isinstance(data, list) and any(
        isinstance(item, dict) and "_error" in item for item in data
    )


def _account_ttl_for(data: list[dict]) -> int:
    return ACCOUNTS_ERROR_TTL if _has_account_error(data) else ACCOUNTS_CACHE_TTL


def get_codex_account_usages(accounts: list[dict]) -> list[dict]:
    """Fetch every saved Codex directory under a stable per-directory name.

    The cache name is built from the workspace id, display title and config
    directory path, not the credential.  A cached item is accepted only when
    its identity matches the configured title, immutable workspace id and the
    exact digest of the current auth.json.  A mismatch, including a credential
    replaced while a request is in flight, forces a ``ttl=0`` refetch and the
    stale generation is never served.
    """
    titles = account_titles(accounts)
    workspace_ids = account_ids(accounts)
    _clean_account_caches(accounts, titles, workspace_ids)
    entries = list(zip(accounts, titles, workspace_ids))
    deadline_at = time.monotonic() + ACCOUNTS_DEADLINE_SECONDS
    wait_until = time.monotonic() + ACCOUNTS_DEADLINE_SECONDS / 2
    results: list[object] = [None] * len(entries)
    tracker = _ACTIVE_REFRESHES

    def fetch_one(index: int) -> None:
        account, title, workspace_id = entries[index]
        cache_name = _account_cache_name(account, title, workspace_id)

        def fetch() -> list[dict]:
            return _fetch_codex_account_usages_uncached(
                [account],
                deadline_at=deadline_at,
                deadline_seconds=ACCOUNTS_DEADLINE_SECONDS,
                refreshing=tracker,
            )

        def matches_current(data: object) -> bool:
            expected = (
                str(account.get("title") or "").strip(),
                workspace_id,
                _account_digest(account),
            )
            return _cache_matches(
                [data[0]] if isinstance(data, list) and data else [],
                [expected],
            )

        try:
            data = get_cached_or_fetch(
                cache_name,
                fetch,
                ttl=ACCOUNTS_CACHE_TTL,
                ttl_for=_account_ttl_for,
                wait_timeout=max(0.0, wait_until - time.monotonic()),
            )
            if not matches_current(data):
                data = get_cached_or_fetch(
                    cache_name,
                    fetch,
                    ttl=0,
                    ttl_for=_account_ttl_for,
                    policy_ttl=ACCOUNTS_CACHE_TTL,
                    wait_timeout=max(0.0, wait_until - time.monotonic()),
                )
                if not matches_current(data):
                    data = []
            if not isinstance(data, list) or not data:
                raise _SafeError("Codex usage returned an invalid response")
            item = data[0]
            events = common.take_cache_events()
            if isinstance(item, dict) and events:
                item = {**item, "_cache_event": events[-1]}
            results[index] = item
        except Exception as error:
            digest = _account_digest(account)
            results[index] = {
                "identity": _failed_identity(
                    account, title, workspace_id, digest
                ),
                "_error": {"message": _account_error_message(error, account)},
            }

    threads = [
        threading.Thread(target=fetch_one, args=(index,), daemon=True)
        for index in range(len(entries))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=max(0.0, deadline_at - time.monotonic()))
    tracker.wait(ACCOUNTS_REFRESH_GRACE_SECONDS)
    usages: list[dict] = []
    for index, (account, title, workspace_id) in enumerate(entries):
        result = results[index]
        if result is None:
            digest = _account_digest(account)
            result = {
                "identity": _failed_identity(
                    account, title, workspace_id, digest
                ),
                "_error": {
                    "message": f"timed out after {ACCOUNTS_DEADLINE_SECONDS:g}s"
                },
            }
        usages.append(result)
    return usages


def load_codex_accounts(
    config_path=None, *, homes_dir: Path | None = None, fallback_to_browser: bool = True
) -> list[dict]:
    """Codex accounts from codex-homes, or the user's own ``~/.codex`` fallback.

    Saved directories replace the ambient fallback whenever any exist; the
    ambient fallback is read-only and never refreshed or written.
    """
    if config_path is not None and homes_dir is None:
        if str(config_path).endswith(".conf"):
            legacy = Path(config_path)
            homes_dir = legacy.parent / "codex-homes"
        else:
            homes_dir = Path(config_path)
    if homes_dir is not None:
        accounts = load_saved_accounts(homes_dir)
    else:
        accounts = load_saved_accounts()
    if not fallback_to_browser or accounts:
        return accounts
    ambient_dir = codex_accounts.ambient_dir_default()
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


def get_codex_usages(browsers: list[str] | None = None) -> list[dict]:
    del browsers  # browser cookies were removed; argument kept for call-site compatibility
    accounts = load_codex_accounts()
    return get_codex_account_usages(accounts)


def get_codex_usage(browsers: list[str] | None = None) -> dict:
    return get_codex_usages(browsers)[0]


# ===== Adapters: normalized metrics and plan label =====


def codex_rate_limit_windows_with_scope(
    usage: Mapping[str, object],
) -> list[tuple[str, Mapping[str, object], bool]]:
    candidates: list[tuple[str, Mapping[str, object], bool]] = []

    def visit(value: object, path: str, provider_wide: bool) -> None:
        if isinstance(value, Mapping):
            if "used_percent" in value or "limit_window_seconds" in value:
                candidates.append((_window_label(value, path), value, provider_wide))
                return
            for key, child in value.items():
                visit(child, f"{path}_{key}" if path else str(key), provider_wide)
        elif isinstance(value, list):
            for index, child in enumerate(value, start=1):
                visit(child, f"{path}_{index}", provider_wide)

    for key, value in usage.items():
        if key == "rate_limit" or "rate_limit" in key:
            visit(value, key, key == "rate_limit")
    labels: dict[str, int] = {}
    windows: list[tuple[str, Mapping[str, object], bool]] = []
    for label, window, provider_wide in candidates:
        labels[label] = labels.get(label, 0) + 1
        unique_label = label if labels[label] == 1 else f"{label} {labels[label]}"
        windows.append((unique_label, window, provider_wide))
    return windows


def codex_rate_limit_windows(
    usage: Mapping[str, object],
) -> list[tuple[str, Mapping[str, object]]]:
    return [
        (label, window)
        for label, window, _provider_wide in codex_rate_limit_windows_with_scope(usage)
    ]


def _window_label(window: Mapping[str, object], fallback: str) -> str:
    raw_seconds = window.get("limit_window_seconds")
    try:
        seconds = int(raw_seconds) if isinstance(raw_seconds, (str, int, float)) else 0
    except ValueError:
        seconds = 0
    if seconds == 7 * 24 * 60 * 60:
        return "7d"
    if seconds == 24 * 60 * 60:
        return "Daily"
    if seconds and seconds % (60 * 60) == 0:
        return f"{seconds // (60 * 60)}h"
    if seconds and seconds % 60 == 0:
        return f"{seconds // 60}m"
    if seconds:
        return f"{seconds}s"
    return fallback.removesuffix("_window").replace("_", " ").title()


def codex_credit_limit(usage: Mapping[str, object]) -> Mapping[str, object] | None:
    spend_control = usage.get("spend_control")
    if not isinstance(spend_control, Mapping):
        return None
    limit = spend_control.get("individual_limit")
    return limit if isinstance(limit, Mapping) else None


def format_credit_amount(value: object) -> str:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return str(value)
    if not math.isfinite(number):
        return "—"
    return f"{number:.2f}".rstrip("0").rstrip(".")


def codex_credit_metric(raw: dict) -> Metric | None:
    credits = raw.get("credits")
    credits = credits if isinstance(credits, dict) else {}
    unlimited = bool(credits.get("unlimited"))
    balance = (
        finite_float(credits["balance"])
        if credits.get("balance") not in (None, "")
        else None
    )
    insufficient = not unlimited and balance is not None and balance <= 0
    limit = codex_credit_limit(raw)
    if limit is not None:
        pct = finite_float(limit.get("remaining_percent"))
        if pct is None:
            remaining_amount = finite_float(limit.get("remaining"))
            limit_amount = finite_float(limit.get("limit"))
            if remaining_amount is not None and limit_amount:
                pct = finite_float(remaining_amount / limit_amount * 100)
        remaining = limit.get("remaining")
        total = limit.get("limit")
        if (
            remaining in (None, "")
            or total in (None, "")
            or finite_float(remaining) is None
            or finite_float(total) is None
        ):
            value = f"{pct:.0f}%" if pct is not None else "—"
        else:
            value = f"{format_credit_amount(remaining)} / {format_credit_amount(total)}"
        reset_at = limit.get("reset_at")
        return Metric(
            "Credits",
            value,
            None if pct is None else max(0.0, min(100.0, pct)),
            pad_reset(format_eta(reset_at)) if reset_at else "—",
            is_remaining=True,
            is_credit=True,
            insufficient=insufficient,
        )
    if unlimited:
        return Metric(
            "Credits", "Unlimited", None, "—", is_remaining=True, is_credit=True
        )
    if balance is not None:
        return Metric(
            "Credits",
            f"{format_credit_amount(balance)} credits",
            None,
            "—",
            is_remaining=True,
            is_credit=True,
            insufficient=insufficient,
        )
    if credits.get("has_credits"):
        return Metric(
            "Credits", "Available", None, "—", is_remaining=True, is_credit=True
        )
    return None


def adapt_codex(raw: dict) -> list[Metric]:
    metrics = []
    for label, raw_window, provider_wide in codex_rate_limit_windows_with_scope(raw):
        window = parse_window_direct(raw_window)
        remaining = max(0.0, min(100.0, 100.0 - window.utilization))
        metrics.append(
            Metric(
                label,
                f"{remaining:.0f}%",
                remaining,
                window_reset(window),
                is_remaining=True,
                is_blocking_period=provider_wide and is_weekly_window(raw_window),
            )
        )
    credit = codex_credit_metric(raw)
    identity = extract_codex_identity(raw)
    api_plan = identity.get("api_plan")
    if api_plan in (None, ""):
        api_plan = identity.get("plan")
    plan = str(api_plan or raw.get("plan_type") or "").strip().lower()
    if plan == "self_serve_business_usage_based":
        return [credit] if credit is not None else metrics
    if credit is not None and credit.pct is not None:
        metrics.append(credit)
    return metrics


def plan_codex(raw: dict) -> str:
    identity = raw.get("identity") or {}
    value = identity.get("api_plan")
    if value in (None, ""):
        value = identity.get("plan")
    if value in (None, ""):
        session = raw.get("_session") or {}
        account = session.get("account") or {}
        value = raw.get("plan_type") or account.get("planType")
    if identity.get("account_kind") == "personal":
        value = identity.get("account_plan") or value
    account_title = str(identity.get("account_title") or "").strip()
    if identity.get("account") and account_title:
        return account_title
    if str(value or "").strip().lower() in {
        "team",
        "self_serve_business_prolite",
        "self_serve_business_usage_based",
    }:
        team_name = identity.get("team_name")
        return f"Business ({team_name})" if team_name else "Business"
    plan = format_plan_value(value)
    return plan


def print_cli(usage: dict) -> None:
    identity = extract_codex_identity(usage)
    print(f"Plan              : {plan_codex(usage)}")
    if identity.get("team_name"):
        print(f"Team              : {identity['team_name']}")
    print(
        f"User              : "
        f"{identity.get('user_name') or identity.get('account_name') or 'Unknown'}"
    )
    error = usage.get("_error") if isinstance(usage, dict) else None
    if isinstance(error, dict):
        print(f"Error             : {common.redact_secrets(str(error.get('message') or 'fetch failed'))}")
        return
    for metric in adapt_codex(usage):
        print(
            f"{metric.label:<18}: {metric.value:>8} | "
            f"Reset in {metric.reset}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Print ChatGPT Codex usage to terminal.")
    parser.parse_args()
    try:
        usages = get_codex_usages()
    except Exception as e:
        print(f"[!] {common.redact_secrets(str(e))}", file=sys.stderr)
        sys.exit(1)
    for index, usage in enumerate(usages):
        if index:
            print()
        print_cli(usage)
    if usages and all("_error" in item for item in usages):
        sys.exit(1)


if __name__ == "__main__":
    main()
