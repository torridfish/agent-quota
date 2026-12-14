"""Common utilities shared by all provider modules."""
from __future__ import annotations

import configparser
import glob
import json
import math
import os
import re
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from http.client import responses as _HTTP_STATUS_REASONS
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional, TypeVar, cast

import browser_cookie3


DEFAULT_BROWSERS = ("chrome", "chromium", "brave", "edge", "firefox", "helium")


# ===== Credential handling =====
#
# Errors can quote an HTTP response body, and some gateways echo the rejected
# key or token back. Providers therefore never copy response bodies into error
# messages (see http_error_message), and any text that leaves the backend also
# passes through redact_secrets as a second line of defense.

# Labels that introduce a credential value.
_SECRET_LABEL = (
    r"(?:api|access|secret|private|master)[_-]?key|key|"
    r"access[_-]?token|refresh[_-]?token|"
    r"auth(?:orization)?(?:[_-]?(?:token|key))?|"
    r"token|secret|password|passwd|cookie|set-cookie|"
    r"session[_-]?key|session(?:[_-]?id)?"
)

# Date and timestamp values follow "Session 2026-04-14" prose in ordinary
# errors; they are not credentials.
_DATE_LIKE_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}"
    r"(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?"
)

# A password label names its value explicitly, so no length/case/digit
# heuristic may leave it readable ("password secret" is a credential even
# though both words are plain lowercase letters).
_ALWAYS_SECRET_LABELS = frozenset({"password", "passwd"})

# Credential-bearing headers are redacted whole: one header can carry several
# assignments or a scheme and a value, and redacting only the first part would
# leave the rest behind.
_AUTH_HEADER_RE = re.compile(
    r"(?i)\b(proxy-authorization|authorization)\b\s*[:=]\s*[^\n]*"
)
_COOKIE_HEADER_RE = re.compile(
    r"(?i)\b(set-cookie|cookie)\b\s*[:=]\s*[^\s][^\n]*"
)

# A quoted credential value (`"api_key":"alpha beta"`). Quotes are handled
# before the unquoted assignment pattern so a space, `#` or other delimiter
# inside the quotes cannot end the match early; escaped characters are
# covered by `\\.`.
_QUOTED_SECRET_RE = re.compile(
    rf"(?i)\b({_SECRET_LABEL})\b[\"']?\s*[=:]\s*"
    r"(\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*')"
)

# A labelled credential in assignment form (`key=value`, `token: value`,
# `"api_key":"value"`). Any non-empty value is redacted, regardless of
# length. A following clause is left alone so a second labelled assignment is
# not swallowed; it is redacted by its own match.
_ASSIGNED_SECRET_RE = re.compile(
    rf"(?i)\b({_SECRET_LABEL})\b[\"']?\s*[=:]\s*[\"']?([^\s,;\"'&#]+)"
)

# A labelled credential in prose (`invalid token ABC123`). Its value may be
# quoted. One or more further credential labels may sit between the first one
# and the real value (`token password summerhouse`); the chain is redacted as
# one credential. The match deliberately stops at the value: capturing the
# remainder of the clause made the scanner re-match the whole suffix on every
# step, which was quadratic on long prose. A following assignment is searched
# for only when the value is redacted.
_QUOTED_VALUE_RE = r"\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'"
_LABEL_CHAIN_RE = rf"(?:{_SECRET_LABEL})(?:[ \t]+(?:{_SECRET_LABEL}))*"
_CONTEXT_SECRET_RE = re.compile(
    rf"(?i)\b({_LABEL_CHAIN_RE})\b[ \t]+"
    rf"({_QUOTED_VALUE_RE}|[^\s,;\"'&#]+)"
)
_ASSIGNMENT_START_RE = re.compile(r"\s+[A-Za-z_][\w.-]*\s*=")
_CLAUSE_END_RE = re.compile(r"[,;\"'&#\n]")

# Explicit password labels are handled independently of the general heuristic:
# their value is redacted regardless of its shape, including values that
# contain `=`. The general prose value pattern also allows `=` (Base64 tokens
# often end in `=` or `==`); a meaningful `name=value` assignment after a
# value is still recognized and redacted by the assignment pass.
_PASSWORD_LABEL_RE = re.compile(r"(?i)\b(?:password|passwd)\b[ \t]+")
_TOKEN_RE = re.compile(rf"{_QUOTED_VALUE_RE}|[^\s,;\"'&#]+")
_BARE_LABEL_RE = re.compile(rf"(?i)^(?:{_SECRET_LABEL})$")
_ASSIGNMENT_TOKEN_RE = re.compile(r"^[A-Za-z_][\w.-]*\s*[:=]")

# Well-known credential shapes, labelled or not.
_SECRET_SHAPE_RES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=\-]+"), "Bearer [redacted]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), "[redacted]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}"), "[redacted]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "[redacted]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"), "[redacted]"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), "[redacted]"),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
        "[redacted]",
    ),
)


def _looks_secret(value: str) -> bool:
    """Heuristic for an unlabelled-but-labelled-context value.

    Digit or symbol, all-caps, or long mixed case: the shapes a key or token
    takes. A plain word ("expired", "available") stays readable. A date is
    handled by the scanner, which exempts it only for display-name labels.
    """
    if len(value) < 6:
        return False
    if any(char.isdigit() or char in "_-./+=~:" for char in value):
        return True
    if value.isupper():
        return True
    return len(value) >= 10 and any(c.isupper() for c in value) and any(
        c.islower() for c in value
    )


def _redact_assigned(match: re.Match[str]) -> str:
    return f"{match.group(1)}=[redacted]"


# Characters examined by the context scanner (deterministic work metric for
# the scaling regression). Thread-local so concurrent provider fetches, which
# run in their own threads, never pollute each other's counts.
_SCAN_STATE = threading.local()


def _add_scan_count(count: int) -> None:
    _SCAN_STATE.chars = getattr(_SCAN_STATE, "chars", 0) + max(0, count)


def _strip_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
        return token[1:-1]
    return token


def _skip_blanks(text: str, pos: int) -> int:
    while pos < len(text) and text[pos] in " \t":
        pos += 1
    return pos


def _redact_quoted(match: re.Match[str]) -> str:
    return f"{match.group(1)}=[redacted]"


def _normalized_labels(chain: str) -> list[str]:
    """The labels of a context match, normalized for comparison."""
    return [
        part.lower().replace("_", "").replace("-", "") for part in chain.split()
    ]


def _redact_password_pass(text: str) -> str:
    """Redact the value of an explicit password/passwd label.

    Runs before the general prose scan so a password is redacted regardless of
    its shape (including `=` signs). The value is the next whitespace-delimited
    token (or quoted); a bare credential label between the password label and
    the value is skipped, and an immediately following `name=` assignment means
    the previous token was the value, not the label.
    """
    pieces: list[str] = []
    pos = 0
    for label in _PASSWORD_LABEL_RE.finditer(text):
        if label.start() < pos:
            continue
        token = _TOKEN_RE.match(text, label.end())
        if token is None:
            continue
        while True:
            bare = _BARE_LABEL_RE.fullmatch(_strip_quotes(token.group(0)))
            following = _TOKEN_RE.match(text, _skip_blanks(text, token.end()))
            if (
                bare
                and following is not None
                and not _ASSIGNMENT_TOKEN_RE.match(_strip_quotes(following.group(0)))
            ):
                token = following
                continue
            break
        pieces.append(text[pos : token.start()])
        pieces.append("[redacted]")
        pos = token.end()
    pieces.append(text[pos:])
    return "".join(pieces)


def _redact_context_pass(text: str) -> str:
    """One linear scan for prose credentials.

    Walks the text left to right, never recursing and never re-matching text
    it has already passed: a kept match (ordinary prose, or a display-name
    date) resumes after its value, and a redacted value resumes after its kept
    assignment. The end of a clause is computed once and reused for later
    matches inside it, and the assignment search starts from the matched
    value, so every character is examined a constant number of times.
    """
    pieces: list[str] = []
    pos = 0
    clause_cache: tuple[int, int] | None = None
    while True:
        match = _CONTEXT_SECRET_RE.search(text, pos)
        if not match:
            _add_scan_count(len(text) - pos)
            pieces.append(text[pos:])
            return "".join(pieces)
        _add_scan_count(match.end() - pos)
        pieces.append(text[pos : match.start()])
        chain = match.group(1)
        value = match.group(2)
        labels = _normalized_labels(chain)
        if (
            labels == ["session"]
            and value[0] not in "\"'"
            and _DATE_LIKE_RE.fullmatch(value)
        ):
            # A display name followed by a date is not a credential; keep it.
            pieces.append(text[match.start() : match.end()])
            pos = match.end()
            continue
        if any(label in _ALWAYS_SECRET_LABELS for label in labels) or _looks_secret(
            value
        ):
            pieces.append(text[match.start() : match.end(1)] + " [redacted]")
            # A redacted value only: scan its clause for a recognizable
            # following assignment (`other=1`) to keep, and drop the other
            # unlabelled trailing tokens.
            scan_from = match.end()
            if (
                clause_cache is not None
                and clause_cache[0] <= scan_from <= clause_cache[1]
            ):
                clause_end = clause_cache[1]
            else:
                end_match = _CLAUSE_END_RE.search(text, scan_from)
                clause_end = end_match.start() if end_match else len(text)
                _add_scan_count(clause_end - scan_from)
                clause_cache = (scan_from, clause_end)
            later = _ASSIGNMENT_START_RE.search(text, scan_from, clause_end)
            if later is not None:
                _add_scan_count(later.end() - scan_from)
                pos = later.start()
            else:
                _add_scan_count(clause_end - scan_from)
                pos = clause_end
            continue
        # Ordinary prose: keep the match.
        pieces.append(text[match.start() : match.end()])
        pos = match.end()


def reset_scan_count() -> None:
    """Reset the scanner's scanned-character counter for this thread (tests)."""
    _SCAN_STATE.chars = 0


def scan_char_count() -> int:
    """Characters this thread's scanner examined since its last reset."""
    return getattr(_SCAN_STATE, "chars", 0)


def redact_secrets(text: str) -> str:
    """Remove credentials from text before storing or exporting it."""
    if not text:
        return ""
    # Headers first (one header can hold several values), then quoted values,
    # then prose context (it may drop a trailing token), then labelled
    # assignments, then bare credential shapes.
    text = _AUTH_HEADER_RE.sub(r"\1=[redacted]", text)
    text = _COOKIE_HEADER_RE.sub(r"\1=[redacted]", text)
    text = _QUOTED_SECRET_RE.sub(_redact_quoted, text)
    text = _redact_password_pass(text)
    text = _redact_context_pass(text)
    text = _ASSIGNED_SECRET_RE.sub(_redact_assigned, text)
    for pattern, replacement in _SECRET_SHAPE_RES:
        text = pattern.sub(replacement, text)
    return text


def redact_known_secret(text: str, *secrets: str | None) -> str:
    """Remove exact credential values a provider knows it sent.

    Pattern matching cannot recognise every key format, so a provider that
    formats server-provided data into an error or a label removes the token it
    holds.
    """
    for secret in secrets:
        if secret and len(secret) >= 4:
            text = text.replace(secret, "[redacted]")
    return text


def redact_known_secret_json(value: object, *secrets: str | None) -> object:
    """Recursively remove exact credential values from a provider payload.

    Provider metadata (plan names, window type labels) can embed the configured
    credential in any nested string. Scrubbing the whole payload before it is
    cached, formatted, or rendered keeps that value out of every later field.
    """
    if isinstance(value, str):
        return redact_known_secret(value, *secrets)
    if isinstance(value, list):
        return [redact_known_secret_json(item, *secrets) for item in value]
    if isinstance(value, dict):
        return {
            (
                redact_known_secret(key, *secrets)
                if isinstance(key, str)
                else key
            ): redact_known_secret_json(item, *secrets)
            for key, item in value.items()
        }
    return value


def http_error_message(code: int, service: str = "") -> str:
    """A controlled HTTP error description: status and standard reason only.

    Response bodies are deliberately not included. A gateway may echo the
    rejected credential in the body, and that message ends up in terminal
    output and the state file.
    """
    reason = _HTTP_STATUS_REASONS.get(code, "request failed")
    suffix = f" ({service})" if service else ""
    return f"HTTP {code} {reason}{suffix}"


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


@dataclass(frozen=True)
class CacheEvent:
    """The cache file a provider operation actually used, and its real policy.

    `ttl` is the effective lifetime the fetch applied (the shorter of the
    passed TTL and any per-entry TTL), not a global default: Gemini, OpenCode
    Go, OpenCode Zen and a Go entry that carries errors each cache for
    different spans. The state payload reports these values so a panel does
    not mark valid data stale.
    """

    name: str
    path: Path
    mtime: float
    ttl: int


# Fetch threads are one per provider (see agent_quota._submit_provider), so a
# thread-local list records exactly the cache events of one provider fetch even
# when several run concurrently. `take_cache_events` clears it after the read.
_CACHE_EVENTS = threading.local()
_CACHE_WRITE_WARNED: set[str] = set()


def _warn_cache_write_failure(name: str, path: Path, exc: BaseException) -> None:
    """Report a cache write failure once per cache name, without its payload."""
    if name in _CACHE_WRITE_WARNED:
        return
    _CACHE_WRITE_WARNED.add(name)
    sys.stderr.write(f"agent-quota: could not write cache {path}: {exc}\n")


def _record_cache_event(
    name: str, cache_file: Path, ttl: int, mtime: float | None = None
) -> None:
    if mtime is None:
        try:
            mtime = cache_file.stat().st_mtime
        except OSError:
            # The data is fresh in this process even if the cache write failed;
            # the file name still tells a reader which cache it corresponds to.
            mtime = time.time()
    events = getattr(_CACHE_EVENTS, "events", None)
    if events is None:
        events = _CACHE_EVENTS.events = []
    events.append(CacheEvent(name=name, path=cache_file, mtime=mtime, ttl=ttl))


def take_cache_events() -> list[CacheEvent]:
    """Return and clear the cache events recorded on the calling thread."""
    events = list(getattr(_CACHE_EVENTS, "events", []))
    if events:
        _CACHE_EVENTS.events = []
    return events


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
    policy_ttl: int | None = None,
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
        policy_ttl: TTL that governs the entry after a forced refresh. Callers
            pass `ttl=0` to bypass the cache; `policy_ttl` then records what a
            subsequent normal read would use, so freshness metadata stays
            accurate. Defaults to `ttl`.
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
                _record_cache_event(cache_name, cache_file, effective_ttl)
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
                        _record_cache_event(cache_name, cache_file, effective_ttl)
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
        # A failure is reported once and the freshness event keeps the fetch
        # time, not the stale mtime of the file left on disk.
        cache_written = False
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
            cache_written = True
        except Exception as exc:
            # Failed to save cache, but we have the data
            _warn_cache_write_failure(cache_name, cache_file, exc)

        # Record the policy a later normal read would apply, not the `ttl=0`
        # passed by a forced refresh.
        policy = ttl if policy_ttl is None else policy_ttl
        _record_cache_event(
            cache_name,
            cache_file,
            _effective_ttl(policy, ttl_for, data),
            mtime=None if cache_written else time.time(),
        )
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


def finite_number(value: object, field: str) -> float:
    """A required finite provider number; the error names the field only.

    Provider responses can echo a credential inside a numeric field, so the
    raw value never appears in the conversion error.
    """
    number = finite_float(value)
    if number is None:
        raise RuntimeError(f"API error: {field} is not a finite number")
    return number


def decimal_text(value: object) -> str | None:
    """A provider decimal with its precision preserved, or None.

    Monetary balances must not be rounded through float() (`12345.67` would
    become `12345.7` with `:g`), and NaN/Infinity must not reach the output.
    Non-numeric or non-finite input returns None so the caller can render a
    safe placeholder.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite():
        return None
    if number == 0:
        return "0"
    # A provider can send `1e999999999`: format(number, "f") would try to
    # materialise a billion digits. Bound both the exponent and the digit
    # count so a hostile response cannot exhaust memory.
    if abs(number.adjusted()) > 1000 or len(number.as_tuple().digits) > 1000:
        return None
    return format(number, "f")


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
