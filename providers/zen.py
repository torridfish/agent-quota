"""OpenCode Zen balance fetcher.

Fetches current Zen balance from the OpenCode console using browser cookies.

The workspace was migrated to the new console (`/console/...`): the `/auth`
redirect no longer lands on `/workspace/<id>` for migrated workspaces, so
the workspace id is now discovered via `GET /console/api/orgs` and the
balance is read from `GET /console/api/billing/status` (header-scoped with
`x-org-id`). The legacy `/workspace/<id>/billing` scrape is kept as a
fallback for workspaces that were not migrated.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import threading
import time
from concurrent.futures import Future
from pathlib import Path

from curl_cffi import requests

import common
import zen_workspaces
from browser_cookies import load_cookies
from common import get_cached_or_fetch


# ==================== Configuration ====================

ZEN_DOMAIN = "opencode.ai"
AUTH_URL = "https://opencode.ai/auth"
CONSOLE_API_BASE = f"https://{ZEN_DOMAIN}/console/api"

BASE_HEADERS = {
    "Referer": "https://opencode.ai/",
    "Origin": "https://opencode.ai",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

API_HEADERS = {
    "Referer": "https://opencode.ai/console/",
    "Origin": "https://opencode.ai",
    "Accept": "application/json",
}

CACHE_TTL = 120  # Cache for 120 seconds
REQUEST_TIMEOUT = 25
MAX_REQUEST_ATTEMPTS = 3

# Balance is stored as micro-cents: 1 dollar = 100 cents = 1e8 micro-cents
# (the console's centsToMicroCents() multiplies cents by 1e6).
MICRO_CENTS_PER_DOLLAR = 100_000_000

CONFIG_PATH = zen_workspaces.ZEN_CONFIG_PATH
WORKSPACE_FETCH_DEADLINE = 20.0
MAX_CONCURRENT_WORKSPACES = 4
MAX_ERROR_LENGTH = 200
# Limit network requests across watch rounds, including workers still in a
# blocking call. Cache reads happen before a request slot is acquired.
_IN_FLIGHT: dict[str, Future] = {}
_REQUEST_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_WORKSPACES)
_SLOTS = threading.Condition()


def load_zen_config(config_path: Path | None = None) -> dict:
    return zen_workspaces.load_zen_config(config_path or CONFIG_PATH)


class _FatalUsageError(RuntimeError):
    """An error that retrying will not fix (e.g. expired cookies)."""

    state = "auth_err"


_WORKSPACE_RE = re.compile(r"/workspace/(wrk_[A-Za-z0-9]+)")


# ==================== Core Logic: Get Balance ====================


def _parse_balance_from_html(html_content: str) -> float | None:
    """Parse balance from the billing page HTML.

    The page renders the balance as:
        <span data-slot="balance-value">$<!--$-->17.66<!--/--></span>
    where `<!--$-->` / `<!--/-->` are React server-rendered boundary
    markers. The legacy patterns are kept as a safety net in case the
    template changes again, but the data-slot anchor is the load-bearing
    one — DO NOT replace it with a loose `balance:<number>` regex, which
    matches an unrelated unix-timestamp-shaped field in the inline JS
    state and silently returns wildly wrong numbers.
    """

    # Pattern 1 (current): data-slot="balance-value">$<!--$-->NN.NN<!--/-->
    m = re.search(
        r'data-slot="balance-value">\s*\$\s*(?:<!--\$-->\s*)?'
        r'(-?[0-9]+(?:\.[0-9]+)?)',
        html_content,
    )
    if m:
        return float(m.group(1))

    # Pattern 2: data-slot="balance" with "Current balance" label (legacy)
    m = re.search(
        r'data-slot="balance"[^>]*>.*?Current balance.*?<b>\$\s*<!--\$-->([0-9]+\.[0-9]{2})<!--/-->',
        html_content,
        re.DOTALL,
    )
    if m:
        return float(m.group(1))

    # Pattern 3: bare "Current balance $XX.XX" text (legacy)
    m = re.search(
        r"Current balance\s*\$\s*([0-9]+\.[0-9]{2})",
        html_content,
    )
    if m:
        return float(m.group(1))

    return None


def _request_timeout(deadline: float | None) -> float:
    if deadline is None:
        return REQUEST_TIMEOUT
    remaining = deadline - time.monotonic()
    # curl converts seconds to integer milliseconds. Zero disables the timeout.
    if remaining < 0.001:
        raise TimeoutError("Zen workspace timed out")
    return min(REQUEST_TIMEOUT, remaining)


def _list_orgs(cookies: dict, deadline: float | None = None) -> list[str]:
    """Read workspace ids from the console API.

    The old discovery (the ``/auth`` redirect to ``/workspace/<id>``) no
    longer works for migrated workspaces: ``/auth`` now redirects to
    ``/console/login`` instead. The console SPA lists the signed-in
    account's workspaces at ``GET /console/api/orgs``, authenticated by
    the ``__Host-console_session`` cookie.

    """
    resp = requests.get(
        f"{CONSOLE_API_BASE}/orgs",
        cookies=cookies,
        headers=API_HEADERS,
        impersonate="chrome",
        timeout=_request_timeout(deadline),
    )
    if resp.status_code == 403:
        raise _FatalUsageError(
            "403 Forbidden on /console/api/orgs: cookies expired? "
            "Refresh opencode.ai in your browser."
        )
    resp.raise_for_status()
    try:
        orgs = resp.json()
    except ValueError as e:
        raise RuntimeError(f"Could not parse /console/api/orgs response: {e}")
    if not isinstance(orgs, list):
        raise RuntimeError("Invalid response from /console/api/orgs")
    return [org["id"] for org in orgs
            if isinstance(org, dict) and isinstance(org.get("id"), str)]


def _resolve_org(cookies: dict, workspace_id: str | None = None) -> str:
    orgs = _list_orgs(cookies)
    if workspace_id:
        if workspace_id in orgs:
            return workspace_id
        raise _FatalUsageError(
            f"Workspace {workspace_id} is not among the account's "
            "workspaces. Check WORKSPACE_ID in ~/.config/agent-quota/zen.conf."
        )
    for org_id in orgs:
        if org_id.startswith("wrk_"):
            return org_id
    raise RuntimeError(
        "Could not locate workspace id in /console/api/orgs response. "
        "Open opencode.ai/console in your browser and confirm you are signed in."
    )


def _fetch_balance_from_console(
    cookies: dict, org_id: str, deadline: float | None = None
) -> float:
    """Read the balance from ``GET /console/api/billing/status``.

    The response carries ``balanceMicroCents``; 1 dollar = 1e8 micro-cents.
    """
    resp = requests.get(
        f"{CONSOLE_API_BASE}/billing/status",
        cookies=cookies,
        headers={**API_HEADERS, "x-org-id": org_id},
        impersonate="chrome",
        timeout=_request_timeout(deadline),
    )
    if resp.status_code == 403:
        raise _FatalUsageError(
            "403 Forbidden on /console/api/billing/status: cookies expired? "
            "Refresh opencode.ai in your browser."
        )
    resp.raise_for_status()
    try:
        data = resp.json()
    except ValueError as e:
        raise RuntimeError(f"Could not parse /console/api/billing/status response: {e}")
    if not isinstance(data, dict) or data.get("balanceMicroCents") is None:
        raise RuntimeError(
            "Could not find balanceMicroCents in /console/api/billing/status response."
        )
    return int(data["balanceMicroCents"]) / MICRO_CENTS_PER_DOLLAR


def _resolve_workspace(cookies: dict) -> str:
    """Legacy: read the workspace id from ``/auth``'s redirect.

    Only works for workspaces that were not migrated to the new console.
    OpenCode's workspace landing page can respond with HTTP 500 while the
    pages used by this provider remain available, so following the redirect
    would incorrectly discard a valid workspace id.
    """
    resp = requests.get(
        AUTH_URL,
        cookies=cookies,
        headers=BASE_HEADERS,
        impersonate="chrome",
        timeout=REQUEST_TIMEOUT,
        allow_redirects=False,
    )
    if resp.status_code == 403:
        raise _FatalUsageError(
            "403 Forbidden on /auth: cookies expired? Refresh opencode.ai in your browser."
        )
    resp.raise_for_status()
    location = resp.headers.get("Location", "")
    m = _WORKSPACE_RE.search(location)
    if not m:
        raise RuntimeError(
            f"Could not locate workspace id in /auth redirect: {location or resp.url}"
        )
    return m.group(1)


def _fetch_balance_from_legacy_page(cookies: dict) -> float:
    """Legacy: scrape the balance off the /workspace/<id>/billing page."""
    ws_id = _resolve_workspace(cookies)
    resp = requests.get(
        f"https://{ZEN_DOMAIN}/workspace/{ws_id}/billing",
        cookies=cookies,
        headers=BASE_HEADERS,
        impersonate="chrome",
        timeout=REQUEST_TIMEOUT,
        allow_redirects=True,
    )
    if resp.status_code == 403:
        raise _FatalUsageError(
            "403 Forbidden on /billing: cookies expired? Refresh opencode.ai in your browser."
        )
    resp.raise_for_status()
    balance = _parse_balance_from_html(resp.text)
    if balance is None:
        raise RuntimeError(
            "Could not find balance on the billing page. "
            "Open opencode.ai in your browser and confirm the page renders correctly."
        )
    return balance


def _fetch_zen_balance_uncached(browsers: list[str] | None = None) -> dict:
    """Discover the workspace and read the Zen balance.

    Primary path is the console API (`/console/api/orgs` +
    `/console/api/billing/status`); the legacy workspace-page scrape is
    kept as a fallback for workspaces that were never migrated.
    """
    try:
        cookies, _browser = load_cookies(ZEN_DOMAIN, browsers)
    except Exception as e:
        raise RuntimeError(f"Failed to read cookies: {e}")

    workspace_id = load_zen_config()["WORKSPACE_ID"]

    last_error = None
    for attempt in range(MAX_REQUEST_ATTEMPTS):
        try:
            try:
                balance = _fetch_balance_from_console(
                    cookies, _resolve_org(cookies, workspace_id)
                )
            except Exception as console_err:
                # Migrated workspaces are served by the console API;
                # anything else (including unmigrated workspaces) falls
                # back to the legacy workspace page.  A fatal error means
                # the console path already knows retrying and fallback
                # will not help (expired cookies, a pinned workspace that
                # is not among the account's) — surface it instead of
                # silently returning the first workspace's balance.
                if isinstance(console_err, _FatalUsageError):
                    raise
                try:
                    balance = _fetch_balance_from_legacy_page(cookies)
                except Exception:
                    raise console_err from None

            return {"balance": round(balance, 2), "currency": "USD"}

        except _FatalUsageError:
            raise
        except Exception as e:
            last_error = e
            if attempt < MAX_REQUEST_ATTEMPTS - 1:
                # A fresh connection usually recovers OpenCode's occasional
                # Cloudflare connection timeout without user intervention.
                time.sleep(attempt + 1)

    raise RuntimeError(f"Request failed: {last_error}")


def _safe_error(exc: BaseException, secrets: tuple[str, ...] = ()) -> str:
    """One redacted, bounded error line that names a useful failure reason."""
    message = common.redact_known_secret(str(exc), *secrets)
    message = common.redact_secrets(message)
    message = " ".join(message.split())
    return message[:MAX_ERROR_LENGTH] or "Zen workspace request failed"


class _ConsoleSession:
    """Discover accessible workspaces once, on the first cache miss of a round."""

    def __init__(self, browsers: list[str] | None, deadline: float):
        self.browsers = browsers
        self.deadline = deadline
        self._lock = threading.Lock()
        self._session = Future()
        self.secrets: tuple[str, ...] = ()

    def balance(self, workspace_id: str) -> float:
        with self._lock:
            if not self._session.done():
                try:
                    _request_timeout(self.deadline)
                    try:
                        cookies, _ = load_cookies(ZEN_DOMAIN, self.browsers)
                    except Exception as exc:
                        raise _FatalUsageError(f"Failed to read cookies: {exc}") from exc
                    self.secrets = tuple(
                        value for value in cookies.values() if isinstance(value, str)
                    )
                    orgs = _list_orgs(cookies, self.deadline)
                    self._session.set_result((cookies, set(orgs)))
                except Exception as exc:
                    self._session.set_exception(exc)
        cookies, orgs = self._session.result()
        if workspace_id not in orgs:
            raise _FatalUsageError(
                f"Workspace {workspace_id} is not in this browser session; "
                "check zen.conf or sign in again."
            )
        # The legacy redirect chooses the default workspace. It cannot be
        # used as a fallback for a numbered selector.
        return _fetch_balance_from_console(cookies, workspace_id, self.deadline)


def _run_workspace(
    session: _ConsoleSession, name: str, identity: dict, result: Future
) -> None:
    def fetch() -> dict:
        remaining = session.deadline - time.monotonic()
        if remaining <= 0 or not _REQUEST_SLOTS.acquire(timeout=remaining):
            raise TimeoutError("Zen workspace timed out")
        try:
            balance = session.balance(identity["workspace_id"])
            _request_timeout(session.deadline)
            return {"balance": round(balance, 2), "currency": "USD", "identity": identity}
        finally:
            _REQUEST_SLOTS.release()

    try:
        data = get_cached_or_fetch(
            name, fetch, ttl=CACHE_TTL,
            ttl_for=lambda item: CACHE_TTL if isinstance(item, dict)
            and item.get("identity") == identity and "balance" in item else 0,
            wait_timeout=_request_timeout(session.deadline) / 2,
        )
        # Cache events are thread-local. Pass the event to the adapter only
        # after writing the JSON cache so each card reports its own age.
        events = common.take_cache_events()
        result.set_result({**data, "_cache_event": events[-1] if events else None})
    except Exception as exc:
        result.set_exception(exc)
    finally:
        with _SLOTS:
            if _IN_FLIGHT.get(name) is result:
                del _IN_FLIGHT[name]
            _SLOTS.notify_all()


def _workspace_balances(workspaces: list[dict], browsers: list[str] | None) -> list[dict]:
    budget = WORKSPACE_FETCH_DEADLINE
    if common.ACTIVE_PROVIDER_TIMEOUT and common.ACTIVE_PROVIDER_TIMEOUT > 0:
        budget = min(budget, common.ACTIVE_PROVIDER_TIMEOUT / 2)
    deadline = time.monotonic() + budget
    session = _ConsoleSession(browsers, deadline)
    pending = []
    for workspace, title in zip(workspaces, zen_workspaces.workspace_titles(workspaces)):
        workspace_id = workspace["workspaceId"]
        identity = {"workspace_id": workspace_id, "plan": title,
                    "account_title": title, "source": "browser"}
        # Keep titles and browser names out of file paths. A title change
        # also needs a new in-flight request, even during a slow refresh.
        scope = json.dumps([workspace_id, title, browsers or []]).encode()
        name = "zen-workspace-" + hashlib.sha256(scope).hexdigest()[:24]
        # One thread per configured workspace is deliberate: a fresh cache hit
        # must not wait behind workers that hold the four request slots. The
        # editor and save cap growth at MAX_WORKSPACES; a hand-edited file can
        # start more workers, but network concurrency still stays at four.
        with _SLOTS:
            future = _IN_FLIGHT.get(name)
            if future is None and time.monotonic() < deadline:
                candidate = Future()
                _IN_FLIGHT[name] = candidate
                try:
                    threading.Thread(
                        target=_run_workspace,
                        args=(session, name, identity, candidate),
                        daemon=True,
                    ).start()
                except Exception as exc:
                    if _IN_FLIGHT.get(name) is candidate:
                        del _IN_FLIGHT[name]
                    candidate.set_exception(exc)
                    future = candidate
                except BaseException:
                    if _IN_FLIGHT.get(name) is candidate:
                        del _IN_FLIGHT[name]
                    raise
                else:
                    future = candidate
        pending.append((identity, future))

    results = []
    for identity, future in pending:
        try:
            if future is None:
                raise TimeoutError
            results.append(future.result(timeout=max(0, deadline - time.monotonic())))
            continue
        except TimeoutError:
            message = f"Zen workspace timed out after {budget:g}s"
            state = None
        except Exception as exc:
            message = _safe_error(exc, session.secrets)
            state = getattr(exc, "state", None)
        error = {"message": message}
        if state in ("auth_err", "net_err"):
            error["state"] = state
        results.append({"identity": identity, "_error": error})
    return results


def get_zen_balance(browsers: list[str] | None = None) -> dict | list[dict]:
    """
    Fetch Zen balance using curl_cffi to impersonate Chrome.
    Uses file-based caching to prevent multiple Waybar instances from making
    concurrent API requests.  The cache key includes the pinned workspace
    (if any) so changing WORKSPACE_ID in zen.conf is not masked by a stale
    cache entry within its TTL.
    """
    config = load_zen_config()
    if config.get("workspaces"):
        return _workspace_balances(config["workspaces"], browsers)
    workspace_id = config["WORKSPACE_ID"]
    cache_key = f"zen-balance-{workspace_id}" if workspace_id else "zen-balance"
    if browsers:
        # Different browsers can be signed in to different accounts.
        cache_key += ":" + ",".join(browsers)
    return get_cached_or_fetch(
        cache_key, lambda: _fetch_zen_balance_uncached(browsers), ttl=CACHE_TTL
    )


# ==================== Output: CLI / Waybar ====================


def print_cli(balance_data: dict) -> None:
    """Print balance to terminal (for debugging)."""
    print(f"Zen Balance: ${balance_data['balance']:.2f} {balance_data['currency']}")


# ==================== CLI Entry Point ====================


def main() -> None:
    parser = argparse.ArgumentParser(description="Print OpenCode Zen balance to terminal.")
    parser.add_argument(
        "--browser",
        action="append",
        help="Browser cookie source to try (repeatable). Example: --browser chromium",
    )
    args = parser.parse_args()

    try:
        balance_data = get_zen_balance(args.browser)
    except Exception as e:
        print(f"[!] {e}", file=sys.stderr)
        sys.exit(1)

    if isinstance(balance_data, list):
        for item in balance_data:
            title = item["identity"]["plan"]
            if "_error" in item:
                print(f"{title}: {item['_error']['message']}", file=sys.stderr)
            else:
                print(f"{title}: ${item['balance']:.2f} {item['currency']}")
        if all("_error" in item for item in balance_data):
            sys.exit(1)
    else:
        print_cli(balance_data)


if __name__ == "__main__":
    main()
