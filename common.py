"""Common utilities shared by all provider modules."""
from __future__ import annotations

import configparser
import glob
import json
import math
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional, TypeVar, cast

import browser_cookie3


DEFAULT_BROWSERS = ("chrome", "chromium", "brave", "edge", "firefox", "helium")


# Cache configuration
CACHE_DIR = Path.home() / ".cache" / "agent-quota"
CACHE_TTL = 60  # Cache valid for 60 seconds
T = TypeVar("T")

# Deadline of the provider fetch in flight, set by agent_quota.fetch_all.  A
# provider that fans out internally (Claude accounts) reads it so its own
# deadline returns completed results before the orchestrator replaces every
# card with a generic timeout status.  None means "no outer deadline known".
ACTIVE_PROVIDER_TIMEOUT: float | None = None


def _effective_ttl(ttl: int, ttl_for: Callable[[object], int] | None, data: object) -> int:
    """The shorter of the cache TTL and the entry's own TTL, if it has one."""
    if ttl_for is None:
        return ttl
    try:
        return min(ttl, ttl_for(data))
    except Exception:
        return ttl


def _tighten_cache_mode(path: Path) -> bool:
    """Make an existing cache file 0600; False when that is not possible.

    Older releases created cache files with the process umask, so a hit on an
    upgraded machine should tighten the file it already trusts.  A caller must
    not reuse the file when this returns False: it is still readable by other
    users.
    """
    try:
        if path.stat().st_mode & 0o077:
            os.chmod(path, 0o600)
        return True
    except OSError:
        return False


def _discard_loose_cache(path: Path) -> None:
    """Drop a cache file that could not be made private, when possible."""
    try:
        path.unlink()
    except OSError:
        pass


def get_cached_or_fetch(
    cache_name: str,
    fetch_func: Callable[[], T],
    ttl: int = CACHE_TTL,
    ttl_for: Callable[[T], int] | None = None,
    *,
    wait_timeout: float | None = None,
) -> T:
    """
    Get data from cache if fresh, otherwise fetch and cache.

    The cross-process locking via .updating markers is kept so the cache
    behaves correctly when --watch is run concurrently with one-shot calls.

    Args:
        cache_name: Name of cache file (e.g., "claude", "codex")
        fetch_func: Function to call to fetch fresh data
        ttl: Cache time-to-live in seconds
        ttl_for: Optional per-entry TTL. Called with the cached value; the
            smaller of it and `ttl` decides freshness. Used for results that
            should expire sooner, such as an error that deserves a retry.
        wait_timeout: Optional bound in seconds on the wait for another
            process's .updating marker.  None keeps the historical wait (up
            to 3 s).  A caller with a short overall budget passes what it can
            spare, so the marker wait cannot consume the whole deadline.

    Returns:
        Cached or freshly fetched data
    """
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    cache_file = CACHE_DIR / f"{cache_name}.json"
    updating_file = CACHE_DIR / f"{cache_name}.updating"

    # Check if cache is fresh
    trusted = True
    if cache_file.exists():
        trusted = _tighten_cache_mode(cache_file)
        if not trusted:
            # A cache that cannot be made private is never reused: drop it
            # (when possible) and refetch into a private file.
            _discard_loose_cache(cache_file)
    if trusted and cache_file.exists():
        cache_age = time.time() - cache_file.stat().st_mtime
        cached: T | None = None
        loaded = False
        try:
            with open(cache_file, 'r') as f:
                cached = cast(T, json.load(f))
            loaded = True
        except Exception:
            # Cache file corrupted, proceed to fetch
            pass
        if loaded:
            effective_ttl = _effective_ttl(ttl, ttl_for, cached)
            if cache_age < effective_ttl:
                return cached  # type: ignore[return-value]

    # Check if another process is already updating
    if updating_file.exists():
        update_age = time.time() - updating_file.stat().st_mtime
        # If update marker is older than 5 seconds, assume stale and proceed
        if update_age < 5:
            wait_deadline = (
                None
                if wait_timeout is None
                else time.monotonic() + max(0.0, wait_timeout)
            )
            # Wait briefly for the other process to finish (at most 3 s, and
            # no longer than the caller's wait_timeout).
            for _ in range(6):  # 6 * 0.5s
                sleep_for = 0.5
                if wait_deadline is not None:
                    remaining = wait_deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    sleep_for = min(sleep_for, remaining)
                time.sleep(sleep_for)
                if cache_file.exists():
                    cache_age = time.time() - cache_file.stat().st_mtime
                    try:
                        with open(cache_file, 'r') as f:
                            waiting_data = json.load(f)
                    except Exception:
                        continue
                    if not _tighten_cache_mode(cache_file):
                        _discard_loose_cache(cache_file)
                        break
                    effective_ttl = _effective_ttl(ttl, ttl_for, waiting_data)
                    # A forced refresh (ttl=0) never accepts the other
                    # process's cache; it waits, then fetches itself.
                    if effective_ttl > 0 and cache_age < effective_ttl + 10:
                        return cast(T, waiting_data)

    # Need to fetch fresh data
    # Create updating marker
    try:
        updating_file.touch()
    except Exception:
        pass

    try:
        # Fetch fresh data
        data = fetch_func()

        # Save to cache.  The payload holds account identities (plan, user,
        # workspace ids) and, transiently, provider error text, so the file
        # must be private.  O_CREAT's mode only applies to new files, so an
        # existing cache is tightened before it is truncated; if the mode
        # cannot be pinned, write nothing rather than expose the payload.
        try:
            descriptor = os.open(cache_file, os.O_WRONLY | os.O_CREAT, 0o600)
            # Manual cleanup covers only the window before fdopen takes
            # ownership.  Once it does, its context manager closes the
            # descriptor exactly once, including when serialization fails.
            try:
                try:
                    os.fchmod(descriptor, 0o600)
                except AttributeError:  # pragma: no cover - non-Unix
                    os.chmod(cache_file, 0o600)
                os.ftruncate(descriptor, 0)
            except BaseException:
                os.close(descriptor)
                raise
            with os.fdopen(descriptor, 'w') as f:
                json.dump(data, f)
        except Exception:
            # Failed to save cache, but we have the data
            pass

        return data

    finally:
        # Always remove updating marker
        try:
            updating_file.unlink(missing_ok=True)
        except Exception:
            pass


# Linux cookie database globs for Chromium-family browsers, matching the
# paths browser_cookie3 searches.  browser_cookie3 queries the Linux keyring
# (Secret Service, then KWallet over D-Bus) in ChromiumBased.__init__ before
# checking whether a Cookies file exists on disk, so we verify that at least
# one Cookies file is present before invoking the loader.
_LINUX_CHROMIUM_COOKIE_GLOBS: Mapping[str, tuple[str, ...]] = {
    "chrome": tuple(
        pattern.format(channel=channel)
        for channel in ("", "-beta", "-unstable")
        for pattern in (
            "~/.config/google-chrome{channel}/Default/Cookies",
            "~/.config/google-chrome{channel}/Profile */Cookies",
            "~/.var/app/com.google.Chrome/config/google-chrome{channel}/Default/Cookies",
            "~/.var/app/com.google.Chrome/config/google-chrome{channel}/Profile */Cookies",
        )
    ),
    "chromium": (
        "~/.config/chromium/Default/Cookies",
        "~/.config/chromium/Profile */Cookies",
        "~/.var/app/org.chromium.Chromium/config/chromium/Default/Cookies",
        "~/.var/app/org.chromium.Chromium/config/chromium/Profile */Cookies",
    ),
    "brave": tuple(
        pattern.format(channel=channel)
        for channel in ("", "-Beta", "-Dev", "-Nightly")
        for pattern in (
            "~/.config/BraveSoftware/Brave-Browser{channel}/Default/Cookies",
            "~/.config/BraveSoftware/Brave-Browser{channel}/Profile */Cookies",
            "~/.var/app/com.brave.Browser/config/BraveSoftware/Brave-Browser{channel}/Default/Cookies",
            "~/.var/app/com.brave.Browser/config/BraveSoftware/Brave-Browser{channel}/Profile */Cookies",
        )
    ),
    "edge": tuple(
        pattern.format(channel=channel)
        for channel in ("", "-beta", "-dev")
        for pattern in (
            "~/.config/microsoft-edge{channel}/Default/Cookies",
            "~/.config/microsoft-edge{channel}/Profile */Cookies",
            "~/.var/app/com.microsoft.Edge/config/microsoft-edge{channel}/Default/Cookies",
            "~/.var/app/com.microsoft.Edge/config/microsoft-edge{channel}/Profile */Cookies",
        )
    ),
    "helium": (
        "~/.config/net.imput.helium/Default/Cookies",
        "~/.config/net.imput.helium/Profile */Cookies",
    ),
    "vivaldi": (
        "~/.config/vivaldi/Default/Cookies",
        "~/.config/vivaldi/Profile */Cookies",
        "~/.config/vivaldi-snapshot/Default/Cookies",
        "~/.config/vivaldi-snapshot/Profile */Cookies",
        "~/.var/app/com.vivaldi.Vivaldi/config/vivaldi/Default/Cookies",
        "~/.var/app/com.vivaldi.Vivaldi/config/vivaldi/Profile */Cookies",
    ),
    "opera": (
        "~/.config/opera/Cookies",
        "~/.config/opera-beta/Cookies",
        "~/.config/opera-developer/Cookies",
        "~/.var/app/com.opera.Opera/config/opera/Cookies",
        "~/.var/app/com.opera.Opera/config/opera-beta/Cookies",
        "~/.var/app/com.opera.Opera/config/opera-developer/Cookies",
    ),
    # browser_cookie3.Arc inherits from ChromiumBased and queries the Linux
    # keyring in __init__ before failing on linux_cookies=None.
    "arc": (),
}


def _has_cookie_file(name: str) -> bool:
    """Return False when a Chromium-family browser has no Cookies file on disk."""
    if not (sys.platform.startswith("linux") or "bsd" in sys.platform.lower()):
        return True
    patterns = _LINUX_CHROMIUM_COOKIE_GLOBS.get(name)
    if patterns is None:
        return True
    for pattern in patterns:
        for match in glob.glob(os.path.expanduser(pattern)):
            if os.path.isfile(match):
                return True
    return False


def helium(cookie_file=None, domain_name="", key_file=None):
    """Returns a cookiejar of the cookies used by Helium browser.

    Helium is a Chromium-based browser, so we use the chromium loader
    with Helium's cookie file path.
    """
    if cookie_file is None:
        for pattern in _LINUX_CHROMIUM_COOKIE_GLOBS["helium"]:
            for match in sorted(glob.glob(os.path.expanduser(pattern))):
                if os.path.isfile(match):
                    cookie_file = match
                    break
            if cookie_file is not None:
                break
    if not cookie_file or not os.path.isfile(cookie_file):
        raise browser_cookie3.BrowserCookieError("Failed to find cookies for Helium browser")
    return browser_cookie3.chromium(cookie_file=cookie_file, domain_name=domain_name, key_file=key_file)


def _firefox_xdg_fallback(domain: str):
    """Try ~/.config/mozilla/firefox when browser_cookie3 can't find the profile.

    Newer distros (Arch, Fedora, etc.) put Firefox data under XDG_CONFIG_HOME
    instead of ~/.mozilla. browser_cookie3 doesn't check this path, so we
    locate cookies.sqlite ourselves and pass it via cookie_file=.
    """
    xdg_dir = os.path.expanduser("~/.config/mozilla/firefox")
    if not os.path.isdir(xdg_dir):
        return None
    # Reuse browser_cookie3's profile.ini parsing to find the default profile
    try:
        profile_path = browser_cookie3.Firefox.get_default_profile(xdg_dir)
        cookie_files = glob.glob(os.path.join(profile_path, "cookies.sqlite"))
        if cookie_files:
            return browser_cookie3.firefox(cookie_file=cookie_files[0], domain_name=domain)
    except Exception:
        return None
    return None


def _load_cookie_candidates(
    domain: str,
    browsers: Iterable[str] | None = None,
    *,
    first_only: bool = False,
) -> list[tuple[dict, str]]:
    browsers = list(browsers or DEFAULT_BROWSERS)
    errors: list[str] = []
    candidates: list[tuple[dict, str]] = []

    for name in browsers:
        # First check if we have a local implementation (e.g., helium)
        loader = globals().get(name)
        if loader is None:
            # Fall back to browser_cookie3
            loader = getattr(browser_cookie3, name, None)
        if loader is None:
            errors.append(f"{name}: unsupported by browser_cookie3")
            continue

        if not _has_cookie_file(name):
            errors.append(f"{name}: no cookie file found")
            continue

        try:
            cj = loader(domain_name=domain)
            cookies = {c.name: c.value for c in cj}
        except Exception as exc:
            # Workaround: browser_cookie3 doesn't check ~/.config/mozilla/firefox
            # which is the default on newer distros following XDG Base Directory spec.
            # See https://github.com/NihilDigit/waybar-ai-usage/issues/9
            if name == "firefox":
                cj = _firefox_xdg_fallback(domain)
                if cj is not None:
                    cookies = {c.name: c.value for c in cj}
                    if cookies:
                        candidates.append((cookies, name))
                        if first_only:
                            return candidates
                        continue
            errors.append(f"{name}: {exc}")
            continue

        if cookies:
            candidates.append((cookies, name))
            if first_only:
                return candidates
            continue

        errors.append(f"{name}: no cookies found")

    if candidates:
        return candidates
    detail = "; ".join(errors) if errors else "no browsers provided"
    raise RuntimeError(f"Failed to read cookies for {domain}: {detail}")


def load_cookie_candidates(
    domain: str, browsers: Iterable[str] | None = None
) -> list[tuple[dict, str]]:
    """Load all non-empty cookie jars for a domain, in browser preference order."""
    return _load_cookie_candidates(domain, browsers, first_only=False)


def load_cookies(domain: str, browsers: Iterable[str] | None = None) -> tuple[dict, str]:
    """Load cookies for a domain from the first available browser in order."""
    return _load_cookie_candidates(domain, browsers, first_only=True)[0]


@dataclass
class WindowUsage:
    """Usage information for a time window."""
    utilization: float
    resets_at: Optional[str | int]


def finite_float(value: object) -> float | None:
    """`float(value)`, or None when it is unparsable or not finite.

    json.loads accepts NaN/Infinity and float() accepts "nan", "inf" and 1e999,
    none of which is a usable quota number: NaN slips through min/max clamps
    (``max(0.0, min(100.0, nan))`` is 100.0, a full gauge for bad data).
    """
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def parse_window_percent(raw: Mapping[str, object] | None, key: str = "utilization") -> WindowUsage:
    """Parse window where Claude returns utilization as 0–100% (may be float)."""
    raw = raw or {}
    util = raw.get(key)
    raw_resets = raw.get("resets_at")
    resets = raw_resets if isinstance(raw_resets, (str, int)) else None

    util_f = finite_float(util) if isinstance(util, (str, int, float)) else None
    if util_f is None:
        util_f = 0.0

    return WindowUsage(utilization=util_f, resets_at=resets)


def parse_window_direct(raw: Mapping[str, object] | None) -> WindowUsage:
    """Parse window where used_percent is already 0-100 - used by ChatGPT."""
    raw = raw or {}
    used = raw.get("used_percent")
    raw_reset_at = raw.get("reset_at")
    reset_at = raw_reset_at if isinstance(raw_reset_at, (str, int)) else None

    used_f = finite_float(used) if isinstance(used, (str, int, float)) else None
    if used_f is None:
        used_f = 0.0

    return WindowUsage(utilization=used_f, resets_at=reset_at)


def format_eta(reset_at: str | int | None) -> str:
    """Format ETA from ISO string or Unix timestamp -> '4h19′' or '19′30″'."""
    if not reset_at:
        return "0′00″"

    try:
        # Handle both ISO string and Unix timestamp
        if isinstance(reset_at, str):
            if reset_at.endswith('Z'):
                reset_at = reset_at[:-1] + '+00:00'
            reset_dt = datetime.fromisoformat(reset_at)
        else:
            reset_dt = datetime.fromtimestamp(reset_at, tz=timezone.utc)

        now = datetime.now(timezone.utc)
        delta = reset_dt - now
    except Exception:
        return "??′??″"

    secs = int(delta.total_seconds())
    if secs <= 0:
        return "0m00s"

    # Show days+hours if > 24 hours
    if secs >= 86400:  # 24 * 3600
        days = secs // 86400
        hours = (secs % 86400) // 3600
        return f"{days}d{hours:02}h"

    # Show hours+minutes if > 1 hour
    if secs >= 3600:
        hours = secs // 3600
        mins = (secs % 3600) // 60
        return f"{hours}h{mins:02}m"

    # Show minutes+seconds
    mins = secs // 60
    secs_rem = secs % 60
    return f"{mins}m{secs_rem:02}s"
