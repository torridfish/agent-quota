"""Gemini (Antigravity) usage fetcher.

With no saved accounts, get the quota from the official Antigravity CLI::

    agy -p /usage --output-format json

The command runs the ``/usage`` slash command in headless print mode. It does
not start a model turn (``num_turns`` is 0), so it does not use quota. The
provider never reads the CLI's OAuth token. Saved accounts use separate
refresh tokens in gemini.conf and either the user's Google OAuth client or
the client credentials embedded in the installed agy binary.

The JSON result carries the quota pools in ``command.data.groups``, for
example ``Gemini Models`` and ``Claude and GPT models``. Each group can have a
``5h`` and a ``weekly`` bucket.

The CLI does not report the plan or the account email. The user can write
them in ``~/.config/agent-quota/gemini.conf``, the same way as the OpenCode Go
card titles::

    GEMINI_PLAN=Pro
    GEMINI_USER=you@example.com

Both keys are optional. The standalone CLI of this module does not show a
key that is not set; agent-quota shows its usual default.
"""

from __future__ import annotations

import argparse
import codecs
import functools
import hashlib
import json
import os
import platform
import re
import selectors
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import Future, wait
from pathlib import Path

from curl_cffi import requests

import common
import gemini_accounts
from common import finite_float, format_eta, get_cached_or_fetch
from go_accounts import key_fingerprint, read_conf
from toml_edit import atomic_write_text, read_secret_lines


# ==================== Configuration ====================

# Plan and user labels that the user writes; see load_gemini_config.
CONFIG_PATH = gemini_accounts.GEMINI_CONFIG_PATH
PROJECT_ID_PATH = Path("~/.gemini/antigravity-cli/cache/default_project_id.txt").expanduser()
CONFIG_KEYS = ("GEMINI_PLAN", "GEMINI_USER")

CACHE_TTL = 120
# One deadline for the status check and the usage command together. A usage
# run takes approximately 3 s. The limit stays below the 30 s provider
# deadline in agent_quota.py, so every agy process is stopped before the
# backend gives up on the provider.
AGY_TIMEOUT = 25
USAGE_COMMAND = ("-p", "/usage", "--output-format", "json")
# Exits 0 when signed in and 1 when not. It never starts a browser login.
# It takes approximately 0.3 s.
STATUS_COMMAND = ("login", "--status")
STATUS_TIMEOUT = 5
# How often the read loop checks whether agy has exited. A detached child of
# agy can keep the pipes open after agy exits, so EOF alone is not enough.
_POLL_SECONDS = 0.1
# The extension backend can run with a PATH that omits ~/.local/bin.
_AGY_BIN_CANDIDATES = (
    Path.home() / ".local" / "bin" / "agy",
    Path("/usr/local/bin/agy"),
)
# Keep error text short enough for the GNOME popup.
_MAX_ERROR_CHARS = 300
# The CLI sends this reset time for a bucket that has no use yet.
_EPOCH_RESET_PREFIX = "1970-01-01"
# When agy is signed out, "agy -p" opens a browser login, writes this to
# stderr, and waits 60 s. _login_status prevents that run; this text is the
# second guard. It is matched case-insensitively.
_AUTH_PROMPT = "authentication required"
# Error text from agy that means that it is not signed in.
_SIGNED_OUT_HINTS = ("not signed in", "authentication")
_SIGNED_OUT_MESSAGE = "agy is not signed in. Run `agy login` to sign in."


# ==================== User labels ====================


def load_gemini_config(config_path: Path | None = None) -> dict:
    """Read the plan and user labels from ``gemini.conf``.

    The file is optional. A missing, blank, unreadable or unknown entry
    leaves the key ``None``. OAuth credentials are never included here.
    """
    path = config_path or CONFIG_PATH
    config: dict = {key: None for key in CONFIG_KEYS}
    try:
        lines = read_secret_lines(path)
    except (OSError, UnicodeDecodeError):
        return config
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if key in CONFIG_KEYS and value:
            config[key] = value
    return config


def _identity(config: dict) -> dict:
    return {
        "plan": config.get("GEMINI_PLAN") or "",
        "email": config.get("GEMINI_USER") or "",
        "source": "agy cli",
    }


# ==================== CLI invocation ====================


@functools.lru_cache(maxsize=1)
def _agy_binary() -> str | None:
    """Locate the CLI without relying on the caller's PATH."""
    found = shutil.which("agy")
    if found:
        return found
    for candidate in _AGY_BIN_CANDIDATES:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _short(text: str) -> str:
    text = " ".join(str(text or "").split())
    if len(text) > _MAX_ERROR_CHARS:
        return text[: _MAX_ERROR_CHARS - 1] + "…"
    return text


def _signed_out_text(text: str) -> bool:
    text = text.casefold()
    return any(hint in text for hint in _SIGNED_OUT_HINTS)


class _AgyTimeout(Exception):
    """agy did not finish before the deadline and was stopped."""


def _stop(proc: subprocess.Popen) -> None:
    """Stop agy and any child that it started, unless agy was reaped.

    Until Popen reaps agy, its process id cannot be used again, so the signal
    reaches only this process group, also when agy itself has already exited
    and its children still run. This function must not reap agy (as
    ``proc.poll()`` would) before it sends the signal.
    """
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, AttributeError):
        try:
            proc.kill()
        except OSError:
            pass


def _run(binary: str, args: tuple[str, ...], timeout: float) -> tuple[int, str, str, bool]:
    """Run agy and return ``(code, stdout, stderr, signed_out)``.

    agy runs in its own process group. It is stopped with all of its
    children when the timeout ends, when it asks for a login on stderr, and
    when the caller is interrupted (for example by Ctrl+C). Raises
    ``_AgyTimeout`` when the timeout ends, and before agy starts if no time
    is left.
    """
    if timeout <= 0:
        raise _AgyTimeout()
    proc = subprocess.Popen(
        [binary, *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=Path.home(),
        start_new_session=True,
    )
    try:
        return _watch(proc, time.monotonic() + timeout)
    finally:
        _stop(proc)
        proc.wait()
        # Only this thread reads the pipes, so closing them cannot block,
        # even if a detached child of agy still holds the other end.
        for stream in (proc.stdout, proc.stderr):
            try:
                stream.close()
            except OSError:
                pass


def _watch(proc: subprocess.Popen, deadline: float) -> tuple[int, str, str, bool]:
    """Read both pipes in this thread until agy exits or must be stopped."""
    stdout_fd = proc.stdout.fileno()
    stderr_fd = proc.stderr.fileno()
    parts: dict[int, list[str]] = {stdout_fd: [], stderr_fd: []}
    # Invalid UTF-8 is replaced; it must never stop the reading.
    decoders = {
        fd: codecs.getincrementaldecoder("utf-8")(errors="replace") for fd in parts
    }
    tail = ""  # end of stderr, so a prompt split across two reads is found

    def result(signed_out: bool) -> tuple[int, str, str, bool]:
        for fd, decoder in decoders.items():
            parts[fd].append(decoder.decode(b"", final=True))
        # Set only when the loop saw agy exit. No poll here: after the login
        # prompt, _run must still signal the process group of a running agy.
        code = proc.returncode
        return (
            -1 if code is None else code,
            "".join(parts[stdout_fd]),
            "".join(parts[stderr_fd]),
            signed_out,
        )

    with selectors.DefaultSelector() as selector:
        for fd in parts:
            selector.register(fd, selectors.EVENT_READ)
        exited = False
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _AgyTimeout()
            # After agy exits, read only what is already in the pipes.
            ready = selector.select(0 if exited else min(remaining, _POLL_SECONDS))
            for key, _ in ready:
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    selector.unregister(key.fd)
                    continue
                text = decoders[key.fd].decode(chunk)
                parts[key.fd].append(text)
                if key.fd == stderr_fd:
                    window = tail + text
                    if _AUTH_PROMPT in window.casefold():
                        return result(signed_out=True)
                    tail = window[-len(_AUTH_PROMPT):]
            if not selector.get_map():
                # Both pipes are closed; wait for agy itself to exit.
                try:
                    proc.wait(timeout=max(0.0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    raise _AgyTimeout() from None
                return result(signed_out=False)
            if exited and not ready:
                return result(signed_out=False)
            if proc.poll() is not None:
                exited = True


def _login_status(binary: str, timeout: float) -> bool | None:
    """Return True if agy is signed in, False if not, None if unknown.

    ``agy login --status`` only reads the stored sign-in and never opens a
    browser. The usage command runs only after this returns True, because
    a signed-out agy opens a browser login for it on every refresh.
    """
    try:
        code, stdout, stderr, signed_out = _run(binary, STATUS_COMMAND, timeout)
    except _AgyTimeout:
        raise RuntimeError(
            f"`agy login --status` did not finish in {timeout:g} s."
        ) from None
    if code == 0 and not signed_out:
        return True
    if signed_out or (code != 0 and _signed_out_text(f"{stdout}\n{stderr}")):
        return False
    return None


def _run_agy_usage() -> dict:
    """Run ``agy -p /usage --output-format json`` and return the parsed result."""
    binary = _agy_binary()
    if not binary:
        raise RuntimeError(
            "Antigravity CLI (agy) not found. Install it and run `agy` once to sign in."
        )
    deadline = time.monotonic() + AGY_TIMEOUT
    try:
        status = _login_status(binary, min(STATUS_TIMEOUT, AGY_TIMEOUT))
    except OSError as exc:
        raise RuntimeError(f"Could not run agy: {exc}") from None
    if status is False:
        raise RuntimeError(_SIGNED_OUT_MESSAGE)
    if status is None:
        raise RuntimeError(
            "Could not check the agy sign-in with `agy login --status`. "
            "Update agy, or run `agy login --status` to see the error."
        )
    try:
        code, stdout, stderr, signed_out = _run(
            binary, USAGE_COMMAND, max(0.0, deadline - time.monotonic())
        )
    except _AgyTimeout:
        raise RuntimeError(
            f"`agy -p /usage` did not finish in {AGY_TIMEOUT} s."
        ) from None
    except OSError as exc:
        raise RuntimeError(f"Could not run agy: {exc}") from None
    if signed_out:
        raise RuntimeError(_SIGNED_OUT_MESSAGE)

    try:
        result = json.loads(stdout)
    except ValueError:
        result = None
    if code != 0:
        # agy can write a JSON error and exit non-zero; never use that output.
        detail = ""
        if isinstance(result, dict):
            detail = str(result.get("error") or result.get("response") or "")
        # Check all of the text before it is shortened for the popup.
        if _signed_out_text(f"{detail}\n{stderr}"):
            raise RuntimeError(_SIGNED_OUT_MESSAGE)
        detail = _short(detail or stderr or stdout)
        raise RuntimeError(
            f"`agy -p /usage` failed with exit code {code}"
            + (f": {detail}" if detail else "")
            + "."
        )
    if result is None:
        detail = _short(stderr or stdout) or "empty output"
        raise RuntimeError(f"`agy -p /usage` did not return JSON ({detail}).")
    if not isinstance(result, dict):
        raise RuntimeError("`agy -p /usage` returned a non-object payload.")
    return result


def _usage_data(result: dict) -> dict:
    """Check the CLI result and return ``command.data``.

    The checks make sure that the output came from the ``/usage`` slash
    command and that no model ran. If a future CLI sent ``/usage`` to the
    model as a prompt, the result would have no ``usage`` command, at least
    one turn, and token use.
    """
    status = result.get("status")
    if status != "SUCCESS":
        detail = str(result.get("error") or result.get("response") or "")
        if _signed_out_text(detail):
            raise RuntimeError(_SIGNED_OUT_MESSAGE)
        detail = _short(detail)
        raise RuntimeError(
            f"`agy -p /usage` failed with status {status!r}"
            + (f": {detail}" if detail else "")
            + "."
        )
    command = result.get("command")
    if not isinstance(command, dict) or command.get("name") != "usage":
        raise RuntimeError(
            "`agy -p /usage` did not run the /usage command. "
            "The installed agy version may not support it."
        )
    turns = result.get("num_turns")
    if type(turns) is not int or turns != 0:
        raise RuntimeError(
            f"`agy -p /usage` reported {turns!r} model turns, not 0; "
            "the output was not used."
        )
    usage = result.get("usage")
    if usage is not None and not isinstance(usage, dict):
        raise RuntimeError("`agy -p /usage` returned a malformed usage field.")
    if isinstance(usage, dict) and any(
        isinstance(count, (int, float)) and not isinstance(count, bool) and count != 0
        for count in usage.values()
    ):
        raise RuntimeError(
            "`agy -p /usage` reported token use; the output was not used."
        )
    data = command.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("`agy -p /usage` returned no quota data.")
    return data


# ==================== Normalization ====================


# Group names and bucket IDs use spaces, hyphens, or underscores as separators.
_ARGON_TOKEN = re.compile(r"(?<![a-z0-9])argon(?![a-z0-9])", re.IGNORECASE | re.ASCII)


def _is_argon_quota(*identifiers: str) -> bool:
    return any(_ARGON_TOKEN.search(identifier) for identifier in identifiers)


_QUOTA_POOL_ALIASES = {
    "gemini": "Gemini",
    "gemini models": "Gemini",
    "c/c": "C/C",
    "claude and gpt": "C/C",
    "claude and gpt models": "C/C",
}


def _known_quota_pool(name: str) -> str | None:
    return _QUOTA_POOL_ALIASES.get(" ".join(name.casefold().split()))


def _short_group_name(display_name: str) -> str:
    """Use the canonical pool name or the first word of the group title."""
    if pool := _known_quota_pool(display_name):
        return pool
    return display_name.strip().split()[0] if display_name.strip() else "Quota"


def _unknown_pool_name(display_name: str) -> str:
    """Stable pool name of an unknown group: its full normalized title.

    The name must depend on the group's own title alone.  A per-refresh
    decision (first word when nothing collides, full title when it does)
    lets a group inherit another group's saved card as soon as the CLI list
    changes, so unknown groups always use the whole title.
    """
    return " ".join(str(display_name or "").split()) or "Quota"


def _group_pool_prefixes(groups: list[dict]) -> list[str]:
    """Stable pool name per source group, unique among unknown groups.

    A known alias always names its pool.  An UNKNOWN group uses its first word
    when that word is itself a canonical pool name (``Gemini Research`` joins
    the ``Gemini`` pool, the long-standing rule), and its full normalized
    title otherwise.  The name is a function of the group's own title: it
    never depends on which other groups the CLI reports this refresh, so a
    group cannot inherit another group's card when the list changes.

    Two groups with the SAME title are indistinguishable by name; they get a
    deterministic ``#n`` suffix, skipping names that other groups literally
    carry (``Premium``, ``Premium``, ``Premium#1`` must not generate a second
    ``Premium#1``).
    """
    names: list[str] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        name = str(group.get("name") or "")
        if _is_argon_quota(name):
            continue
        names.append(name)

    # Candidate pool name per group, and whether it may be given a counter.
    # A known alias always keeps its canonical name, even when two groups map
    # to it (those groups share one pool by design).
    candidates: list[tuple[str, bool]] = []
    for name in names:
        alias = _known_quota_pool(name)
        if alias is not None:
            candidates.append((alias, False))
            continue
        base = _short_group_name(name)
        if _known_quota_pool(base) is not None:
            # The first word IS a canonical pool name: the group joins that
            # pool, a rule that also depends only on its own title.
            candidates.append((base, False))
            continue
        candidates.append((_unknown_pool_name(name), True))

    # A literal name that appears once is reserved: generating `Premium#1` for
    # two identical titles must not duplicate a third group literally named
    # `Premium#1` (the renderers key cards by the raw pool name, so a
    # duplicate would be indistinguishable).
    reserved = {
        name for name, count in Counter(name for name, _ in candidates).items()
        if count == 1
    }
    allocated: set[str] = set()
    seen: Counter[str] = Counter()
    prefixes: list[str] = []
    for name, dedupe in candidates:
        if not dedupe:
            prefixes.append(name)
            continue
        occurrences = sum(1 for other, may_number in candidates
                          if may_number and other == name)
        if occurrences == 1:
            prefixes.append(name)
            continue
        number = seen[name] + 1
        candidate = f"{name}#{number}"
        while candidate in reserved or candidate in allocated:
            number += 1
            candidate = f"{name}#{number}"
        seen[name] = number
        allocated.add(candidate)
        prefixes.append(candidate)
    return prefixes


def _window_label(bucket: dict) -> str:
    window = str(bucket.get("window") or "")
    bucket_id = str(bucket.get("bucket_id") or "")
    if window == "5h" or bucket_id.endswith("-5h") or "five hour" in window.lower():
        return "5h"
    if window == "weekly" or bucket_id.endswith("-weekly"):
        return "7d"
    return window.replace("_", " ").title() if window else "Window"


def _reset_at(raw: object) -> str:
    """Reset time, or ``""`` when the CLI sends none or the Unix epoch."""
    text = str(raw or "").strip()
    if not text or text.startswith(_EPOCH_RESET_PREFIX):
        return ""
    return text


def _parse_usage(data: dict, *, summary: bool = False) -> list[dict]:
    """Normalize the same quota groups from CLI JSON or a Cloud Code summary."""
    name_key = "displayName" if summary else "name"
    id_key = "bucketId" if summary else "id"
    fraction_key = "remainingFraction" if summary else "remaining_fraction"
    reset_key = "resetTime" if summary else "reset_time"
    groups: list[dict] = []
    raw_groups = data.get("groups")
    if not isinstance(raw_groups, list):
        return groups
    for raw_group in raw_groups:
        if not isinstance(raw_group, dict):
            continue
        name = str(raw_group.get(name_key) or "Quota")
        if _is_argon_quota(name):
            continue
        buckets: list[dict] = []
        raw_buckets = raw_group.get("buckets")
        if isinstance(raw_buckets, list):
            for raw_bucket in raw_buckets:
                if not isinstance(raw_bucket, dict):
                    continue
                bucket_id = str(raw_bucket.get(id_key) or "")
                display_name = str(raw_bucket.get(name_key) or "")
                window = str(raw_bucket.get("window") or "")
                if _is_argon_quota(bucket_id, display_name, window):
                    continue
                fraction = raw_bucket.get(fraction_key)
                # A bool is not a fraction, and NaN would pass the clamp
                # below as 1.0 (a full gauge for bad data).
                if fraction is None or isinstance(fraction, bool):
                    continue
                number = finite_float(fraction)
                if number is None:
                    continue
                remaining = max(0.0, min(1.0, number))
                buckets.append(
                    {
                        "bucket_id": bucket_id,
                        "display_name": display_name,
                        "window": window,
                        "reset_at": _reset_at(raw_bucket.get(reset_key)),
                        "usage_percent": round((1.0 - remaining) * 100.0, 2),
                    }
                )
        groups.append({"name": name, "buckets": buckets})
    return groups


_GROUP_ORDER = {"Gemini": 0, "C/C": 1}
_WINDOW_ORDER = {"5h": 0, "7d": 1}


def gemini_usage_windows(usage: dict) -> list[tuple[str, dict]]:
    """Return supported windows as ``(label, window)`` rows for renderers.

    Sort 5h windows before 7d windows. Within each window, put Gemini
    first, C/C second, and any other pools after them. Each window has
    a constraint group and a flag that marks weekly windows as blocking.
    Known pool aliases share one group. Each unknown source group has
    its own index as its constraint group. Every row also carries the
    canonical pool name in ``pool``, so renderers can split one provider
    into per-pool cards.
    """
    groups = usage.get("groups") if isinstance(usage, dict) else None
    if not isinstance(groups, list):
        return []
    prefixes = _group_pool_prefixes(groups)
    sortable: list[tuple[tuple[int, int, int, int], str, dict]] = []
    prefix_idx = 0
    for group_idx, group in enumerate(groups):
        if not isinstance(group, dict):
            continue
        # The cache can contain quota groups written by older versions.
        name = str(group.get("name") or "")
        if _is_argon_quota(name):
            continue
        pool = _known_quota_pool(name)
        # `prefixes` has one entry per non-argon group, in this order.
        prefix = prefixes[prefix_idx]
        prefix_idx += 1
        group_rank = _GROUP_ORDER.get(prefix, len(_GROUP_ORDER))
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            continue
        for bucket_idx, bucket in enumerate(buckets):
            if not isinstance(bucket, dict) or "usage_percent" not in bucket:
                continue
            if _is_argon_quota(
                str(bucket.get("bucket_id") or ""),
                str(bucket.get("display_name") or ""),
                str(bucket.get("window") or ""),
            ):
                continue
            win = _window_label(bucket)
            win_rank = _WINDOW_ORDER.get(win, len(_WINDOW_ORDER))
            sortable.append(
                (
                    (win_rank, group_rank, group_idx, bucket_idx),
                    f"{prefix} {win}",
                    {
                        **bucket,
                        "constraint_group": pool if pool is not None else group_idx,
                        "is_blocking_period": win == "7d",
                        "pool": prefix,
                    },
                )
            )
    sortable.sort(key=lambda item: item[0])
    return [(label, bucket) for _, label, bucket in sortable]


# ==================== Saved OAuth accounts ====================

_TOKEN_URL = "https://oauth2.googleapis.com/token"
_QUOTA_HOSTS = (
    "https://daily-cloudcode-pa.googleapis.com",
    "https://cloudcode-pa.googleapis.com",
)
_QUOTA_METHOD = "/v1internal:retrieveUserQuotaSummary"
_MODELS_METHOD = "/v1internal:fetchAvailableModels"
_CODE_ASSIST_METHOD = "/v1internal:loadCodeAssist"
REQUEST_TIMEOUT = 15.0
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
# Client identity and user agent expected by the CLI's Cloud Code endpoints.
_AGY_UA_FALLBACK_VERSION = "1.4.5"
_AGY_UA_CLIENT = "1004422050"
_AGY_UA_TIMEOUT = 8
_VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.]+)?")
_ARCH_ALIASES = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}
_CLIENT_ID_SUFFIX = b".apps.googleusercontent.com"
_CLIENT_ID_RE = re.compile(rb"[0-9]{10,}-[0-9a-zA-Z_]{32}\.apps\.googleusercontent\.com")
_CLIENT_SECRET_PREFIX = b"GOCSPX-"
_CLIENT_SECRET_RE = re.compile(rb"GOCSPX-[0-9a-zA-Z_-]{28}")
ACCOUNT_FETCH_DEADLINE = 24.0
# A refresh only starts when the full 15-second exchange and its write margin
# fit before the account deadline. The outer provider deadline keeps a margin
# for a short grace wait for exchanges already running.
DEADLINE_OUTER_MARGIN = 4.0
REFRESH_GRACE_SECONDS = 2.0
MAX_CONCURRENT_ACCOUNT_FETCHES = 4
_ACCOUNT_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_ACCOUNT_FETCHES)
_ACCOUNT_FETCHES: dict[str, Future] = {}
_ACCOUNT_LOCK = threading.Lock()


class _RefreshTracker:
    """Count active token exchanges so timeout results wait for persistence."""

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


_REFRESH_TRACKER = _RefreshTracker()


class _AccountError(gemini_accounts.GeminiAccountError):
    """A controlled error that is safe to cache and show on the card."""


class _ForbiddenError(_AccountError):
    """The account has no license for this endpoint."""


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    # curl converts fractions of a millisecond to zero (no timeout).
    if remaining < 0.001:
        raise TimeoutError
    return remaining


def _post(
    url: str, deadline: float, service: str = "Gemini", *,
    read_deadline: float | None = None, **kwargs,
) -> dict:
    response = requests.post(
        url, timeout=min(REQUEST_TIMEOUT, _remaining(deadline)),
        allow_redirects=False, stream=True, impersonate="chrome", **kwargs,
    )
    check_deadline = deadline if read_deadline is None else read_deadline
    try:
        status = response.status_code
        _remaining(check_deadline)
        if status == 401 and url != _TOKEN_URL:
            raise PermissionError
        if status == 403 and url != _TOKEN_URL:
            raise _ForbiddenError(common.http_error_message(status, service))
        if status != 200:
            if url == _TOKEN_URL and status in (400, 401, 403):
                raise _AccountError("Google rejected the refresh token or OAuth client.")
            raise _AccountError(common.http_error_message(status, service))
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_content(chunk_size=65536):
            _remaining(check_deadline)
            if not isinstance(chunk, (bytes, bytearray)):
                raise _AccountError("Invalid response from Google.")
            total += len(chunk)
            if total > _MAX_RESPONSE_BYTES:
                raise _AccountError("Google response exceeded the size limit.")
            chunks.append(bytes(chunk))
        _remaining(check_deadline)
        body = b"".join(chunks)
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            close()
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        raise _AccountError("Invalid response from Google.") from None
    if not isinstance(payload, dict) or "error" in payload:
        raise _AccountError("Invalid response from Google.")
    return payload


@functools.lru_cache(maxsize=1)
def _agy_version() -> str:
    """Version reported by ``agy --version`` (offline, cached)."""
    binary = _agy_binary()
    if not binary:
        return _AGY_UA_FALLBACK_VERSION
    try:
        proc = subprocess.run(
            [binary, "--version"], capture_output=True, text=True,
            timeout=_AGY_UA_TIMEOUT, check=False,
        )
        match = _VERSION_RE.search(proc.stdout or "")
        if match:
            return match.group(0)
    except (OSError, subprocess.SubprocessError):
        pass
    return _AGY_UA_FALLBACK_VERSION


def _agy_user_agent() -> str:
    """The client identity the Cloud Code quota endpoints accept."""
    os_type = {"darwin": "darwin", "win32": "windows"}.get(sys.platform, sys.platform)
    machine = platform.machine().lower()
    arch = _ARCH_ALIASES.get(machine, machine or "amd64")
    return (
        f"antigravity/cli/{_agy_version()} (aidev_client; os_type={os_type}; "
        f"arch={arch}; cl={_AGY_UA_CLIENT}; auth_method=consumer)"
    )


def _quota_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "User-Agent": _agy_user_agent()}


def _extract_agy_credentials_from_bytes(data: bytes) -> list[tuple[str, str]]:
    """Extract candidate OAuth client pairs embedded in the agy binary."""
    ids: list[str] = []
    pos = 0
    while (idx := data.find(_CLIENT_ID_SUFFIX, pos)) != -1:
        window = data[max(0, idx - 64):idx + len(_CLIENT_ID_SUFFIX)]
        for match in _CLIENT_ID_RE.finditer(window):
            cid = match.group(0).decode("ascii")
            if cid not in ids:
                ids.append(cid)
        pos = idx + len(_CLIENT_ID_SUFFIX)
    secrets: list[str] = []
    pos = 0
    while (idx := data.find(_CLIENT_SECRET_PREFIX, pos)) != -1:
        match = _CLIENT_SECRET_RE.match(data, idx, idx + 35)
        if match:
            secret = match.group(0).decode("ascii")
            if secret not in secrets:
                secrets.append(secret)
        pos = idx + len(_CLIENT_SECRET_PREFIX)
    if not ids or not secrets:
        return []
    ordered_ids = [cid for cid in ids if len(cid) == 73] + [cid for cid in ids if len(cid) != 73]
    candidates: list[tuple[str, str]] = []
    for pair in list(zip(ordered_ids, secrets)) + [
        (cid, secret) for cid in ordered_ids for secret in secrets
    ]:
        if pair not in candidates:
            candidates.append(pair)
    return candidates


@functools.lru_cache(maxsize=1)
def _agy_binary_credentials() -> list[tuple[str, str]]:
    """Read OAuth client credentials embedded in the installed agy binary."""
    binary = _agy_binary()
    if not binary:
        return []
    try:
        return _extract_agy_credentials_from_bytes(Path(binary).read_bytes())
    except OSError:
        return []


def _client_credential_candidates(client: dict) -> list[tuple[str, str]]:
    """Configured credentials, or the agy binary fallback when both are absent."""
    client_id = str(client.get("client_id") or "")
    client_secret = str(client.get("client_secret") or "")
    if client_id and client_secret:
        return [(client_id, client_secret)]
    if not client_id and not client_secret:
        from_binary = _agy_binary_credentials()
        if from_binary:
            return list(from_binary)
    missing = [
        key for key, value in (
            ("GEMINI_CLIENT_ID", client_id), ("GEMINI_CLIENT_SECRET", client_secret)
        ) if not value
    ]
    raise _AccountError(
        "Set GEMINI_CLIENT_ID and GEMINI_CLIENT_SECRET in gemini.conf to refresh tokens. "
        f"Missing: {', '.join(missing)}."
    )


def _credentials_digest(key: str, client: dict) -> str:
    """Bind cache and in-flight work to the token and configured client."""
    return hashlib.sha256("\0".join([
        key, str(client.get("client_id") or ""), str(client.get("client_secret") or "")
    ]).encode()).hexdigest()


def _refresh_access_token(
    refresh_token: str, client: dict, deadline: float, secrets: list[str], token_info: dict
) -> tuple[str, str | None]:
    candidates = _client_credential_candidates(client)
    last_error: Exception | None = None
    for client_id, client_secret in candidates:
        secrets.extend([client_id, client_secret])
        started = time.monotonic()
        exchange_timeout = min(REQUEST_TIMEOUT, _remaining(deadline))
        # A response that arrives just after the account deadline can still
        # contain a rotated token. Reserve guards the normal case; this extra
        # read window and the provider grace wait finish a slow exchange that
        # already started, without accepting an unbounded response.
        read_deadline = started + exchange_timeout + 1.0
        try:
            payload = _post(_TOKEN_URL, deadline, read_deadline=read_deadline, json={
                "client_id": client_id, "client_secret": client_secret,
                "refresh_token": refresh_token, "grant_type": "refresh_token",
            })
        except TimeoutError:
            raise
        except _AccountError as error:
            last_error = error
            continue
        except Exception:
            last_error = _AccountError("Google token request failed.")
            continue
        access = payload.get("access_token")
        if not isinstance(access, str) or not access or not access.isprintable():
            raise _AccountError("Google returned no usable access token.")
        rotated = payload.get("refresh_token")
        if rotated in (None, ""):
            rotated = None
        elif not isinstance(rotated, str) or not rotated.strip() or not rotated.isprintable():
            raise _AccountError("Google returned an invalid refresh token.")
        else:
            rotated = rotated.strip()
        lifetime = finite_float(payload.get("expires_in"))
        token_info["expires_in"] = lifetime if lifetime and lifetime > 0 else 3600.0
        return access, rotated
    if isinstance(last_error, _AccountError):
        raise last_error
    raise _AccountError("Google token request failed.")


def _cached_access_token(path: Path, digest: str) -> str | None:
    if path.is_symlink() or not common._tighten_cache_mode(path):
        return None
    try:
        cached = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(cached, dict) and cached.get("digest") == digest:
            token = cached.get("access_token")
            expires = finite_float(cached.get("expires_at"))
            if isinstance(token, str) and token and expires and expires > time.time() + 60:
                return token
    except (ValueError, OSError):
        pass
    return None


def _write_token_cache(path: Path, digest: str, token: str, lifetime: float) -> None:
    if lifetime <= 60 or path.is_symlink():
        return
    data = {"access_token": token, "expires_at": time.time() + lifetime, "digest": digest}
    try:
        atomic_write_text(path, json.dumps(data), 0o600)
    except OSError:
        # The token is still usable for the current request.
        pass


def _cache_account_id(account: dict) -> str:
    workspace = account.get("workspace_id")
    if isinstance(workspace, str) and workspace:
        return workspace
    return gemini_accounts.account_id(account)


def _access_token(
    account: dict, client: dict, deadline: float, *, refresh: bool, secrets: list[str]
) -> str:
    while True:
        if time.monotonic() >= deadline - 0.001:
            raise TimeoutError
        stable_id = _cache_account_id(account)
        path = common.CACHE_DIR / f"gemini-token-{stable_id}.json"
        digest = _credentials_digest(account["key"], client)
        if not refresh:
            cached = _cached_access_token(path, digest)
            if cached:
                return cached

        def exchange(token: str) -> tuple[str, str | None]:
            token_info: dict = {}
            access, rotated = _refresh_access_token(token, client, deadline, secrets, token_info)
            # Cache by the new token's digest before the locked CAS write, so
            # another waiter can use it once the saved token rotates.
            new_key = rotated or token
            new_path = common.CACHE_DIR / f"gemini-token-{stable_id}.json"
            lifetime = finite_float(token_info.get("expires_in")) or 0.0
            _write_token_cache(new_path, _credentials_digest(new_key, client), access, lifetime)
            return access, rotated

        _REFRESH_TRACKER.begin()
        try:
            result = gemini_accounts.refresh_saved_account(
                account, exchange, CONFIG_PATH, deadline=deadline
            )
        finally:
            _REFRESH_TRACKER.end()
        if result is None:
            raise _AccountError("Gemini account was removed or replaced while refreshing.")
        account.update({key: result[key] for key in ("key", "id", "index", "title") if key in result})
        secrets.append(account["key"])
        access = result.get("access_token")
        if not isinstance(access, str) or not access:
            # Another caller is exchanging this token or already rotated it.
            # Poll the short-lived marker/cache only inside the account deadline.
            remaining = deadline - time.monotonic()
            if remaining < 0.001:
                raise TimeoutError
            time.sleep(min(0.05, remaining - 0.001))
            refresh = False
            continue
        secrets.append(access)
        return access


def _read_project_id() -> str:
    try:
        return PROJECT_ID_PATH.read_text(encoding="utf-8").strip() or " "
    except OSError:
        return " "


def _fetch_code_assist(access_token: str, deadline: float) -> dict:
    body = {"metadata": {
        "ideType": "IDE_UNSPECIFIED", "platform": "PLATFORM_UNSPECIFIED", "pluginType": "GEMINI",
    }}
    for host in _QUOTA_HOSTS:
        try:
            payload = _post(host + _CODE_ASSIST_METHOD, deadline,
                            headers=_quota_headers(access_token), json=body)
        except TimeoutError:
            raise
        except Exception:
            continue
        project = payload.get("cloudaicompanionProject")
        if isinstance(project, str) and project.strip():
            return {"project": project}
    return {}


def _fetch_quota_summary(access_token: str, project: str, deadline: float) -> dict:
    last_error: Exception | None = None
    for host in _QUOTA_HOSTS:
        try:
            return _post(host + _QUOTA_METHOD, deadline,
                         headers=_quota_headers(access_token), json={"project": project})
        except TimeoutError:
            raise
        except (PermissionError, _ForbiddenError):
            raise
        except Exception as error:
            last_error = error
    if isinstance(last_error, _AccountError):
        raise last_error
    raise _AccountError("Gemini quota request failed on both hosts.")


def _fetch_model_fractions(access_token: str, project: str, deadline: float) -> dict | None:
    for host in _QUOTA_HOSTS:
        try:
            payload = _post(host + _MODELS_METHOD, deadline,
                            headers=_quota_headers(access_token), json={"project": project})
        except TimeoutError:
            raise
        except Exception:
            continue
        models = payload.get("models")
        if isinstance(models, dict) and models:
            return models
    return None


def _worst_gemini_bucket(models: dict) -> dict | None:
    worst: dict | None = None
    for model_id, entry in models.items():
        model_name = str(model_id)
        if "gemini" not in model_name.lower() or _is_argon_quota(model_name):
            continue
        if not isinstance(entry, dict):
            continue
        quota = entry.get("quotaInfo")
        if not isinstance(quota, dict):
            continue
        raw = quota.get("remainingFraction")
        if raw is None or isinstance(raw, bool):
            continue
        fraction = finite_float(raw)
        if fraction is None:
            continue
        fraction = max(0.0, min(1.0, fraction))
        if worst is None or fraction < worst["fraction"]:
            worst = {"fraction": fraction, "reset_at": str(quota.get("resetTime") or "")}
    if worst is None:
        return None
    return {
        "bucket_id": "gemini-5h", "display_name": "Five Hour Limit Remaining",
        "window": "5h", "reset_at": worst["reset_at"],
        "usage_percent": round((1.0 - worst["fraction"]) * 100.0, 2),
    }


def _ensure_gemini_pool(
    groups: list, access_token: str, project: str, fetch_model_fractions=None,
    *, deadline: float | None = None,
) -> list:
    if deadline is None:
        deadline = time.monotonic() + REQUEST_TIMEOUT
    if fetch_model_fractions is None:
        fetch_model_fractions = lambda token, proj: _fetch_model_fractions(token, proj, deadline)

    def is_gemini_group(group: object) -> bool:
        return isinstance(group, dict) and _known_quota_pool(str(group.get("name") or "")) == "Gemini"

    for group in groups:
        if not is_gemini_group(group):
            continue
        for bucket in group.get("buckets") or []:
            if isinstance(bucket, dict) and _window_label(bucket) == "5h":
                return groups
    models = fetch_model_fractions(access_token, project)
    if not models:
        return groups
    bucket = _worst_gemini_bucket(models)
    if bucket is None:
        return groups
    for group in groups:
        if is_gemini_group(group):
            group.setdefault("buckets", []).append(bucket)
            return groups
    groups.append({"name": "Gemini Models", "buckets": [bucket]})
    return groups


def _account_groups(account: dict, client: dict, deadline: float) -> list[dict]:
    secrets = [account["key"]]
    if client.get("client_id"):
        secrets.append(str(client["client_id"]))
    if client.get("client_secret"):
        secrets.append(str(client["client_secret"]))
    for refresh in (False, True):
        token = _access_token(account, client, deadline, refresh=refresh, secrets=secrets)
        assist = _fetch_code_assist(token, deadline)
        project = str(assist.get("project") or "") or _read_project_id()
        try:
            summary = _fetch_quota_summary(token, project, deadline)
        except PermissionError:
            continue  # Retry a rejected access token once with a fresh token.
        groups = _parse_usage(summary, summary=True)
        groups = _ensure_gemini_pool(groups, token, project, deadline=deadline)
        if not any(group["buckets"] for group in groups):
            raise _AccountError("Google returned no usable quota buckets.")
        return common.redact_known_secret_json(groups, *secrets, token)
    raise _AccountError("Google rejected the access token.")


def _start_account(account: dict, client: dict, deadline: float) -> Future:
    """Share in-flight requests across watch cycles and bound active requests."""
    digest = hashlib.sha256((
        _credentials_digest(account["key"], client) + "\0"
        + str(account.get("workspace_id") or "")
    ).encode()).hexdigest()

    def run():
        result = {"_error": {"message": "Gemini request failed."}}
        try:
            if not _ACCOUNT_SLOTS.acquire(timeout=_remaining(deadline)):
                raise TimeoutError
            try:
                _remaining(deadline)
                result = {"groups": _account_groups(account, client, deadline)}
            finally:
                _ACCOUNT_SLOTS.release()
        except (TimeoutError, gemini_accounts.GeminiRefreshDeferred):
            result = {"_error": {"message": "Gemini account timed out."}}
        except gemini_accounts.GeminiAccountError as error:
            result = {"_error": {"message": str(error)}}
        except BaseException:
            # Transport exceptions can contain request headers and form data.
            pass
        finally:
            with _ACCOUNT_LOCK:
                future.set_result(result)
                if _ACCOUNT_FETCHES.get(digest) is future:
                    del _ACCOUNT_FETCHES[digest]

    with _ACCOUNT_LOCK:
        if digest in _ACCOUNT_FETCHES:
            return _ACCOUNT_FETCHES[digest]
        future = Future()
        _ACCOUNT_FETCHES[digest] = future
        try:
            threading.Thread(target=run, daemon=True).start()
        except RuntimeError:
            future.set_result({"_error": {"message": "Could not start Gemini request."}})
            del _ACCOUNT_FETCHES[digest]
        return future


def _clean_token_cache(allowed: set[str]) -> None:
    """Remove access tokens of accounts that are no longer configured."""
    try:
        for path in common.CACHE_DIR.glob("gemini-token-*.json"):
            if path.name.removeprefix("gemini-token-").removesuffix(".json") not in allowed:
                path.unlink(missing_ok=True)
    except OSError:
        pass


def _saved_usages(accounts: list[dict], values: dict) -> list[dict]:
    client = {"client_id": str(values.get("GEMINI_CLIENT_ID") or ""),
              "client_secret": str(values.get("GEMINI_CLIENT_SECRET") or "")}
    ids = gemini_accounts.workspace_ids(accounts)
    token_material = [
        hashlib.sha256(str(account["key"]).encode()).hexdigest() for account in accounts
    ]
    client_digest = hashlib.sha256("\0".join([
        *ids, *token_material, client["client_id"], client["client_secret"],
    ]).encode()).hexdigest()
    budget = ACCOUNT_FETCH_DEADLINE
    outer = common.ACTIVE_PROVIDER_TIMEOUT
    outer_seconds = (
        float(outer) if isinstance(outer, (int, float))
        and not isinstance(outer, bool) and outer > 0 else None
    )
    if outer_seconds is not None:
        # Leave room for a full token exchange in the normal outer budget,
        # while small budgets keep the stricter half-budget rule.
        budget = min(budget, max(outer_seconds / 2, outer_seconds - DEADLINE_OUTER_MARGIN))
    deadline = time.monotonic() + budget
    grace = REFRESH_GRACE_SECONDS
    if outer_seconds is not None:
        grace = min(grace, outer_seconds * 0.2)
    # Keep one quota cache event for all cards. Titles are applied after the
    # cache read so renames are visible immediately, including on errors.

    def fetch():
        snapshots = []
        for account, workspace in zip(accounts, ids):
            snapshot = dict(account)
            snapshot["workspace_id"] = workspace
            snapshots.append(snapshot)
        futures = [_start_account(snapshot, client, deadline) for snapshot in snapshots]
        wait(futures, timeout=max(0, deadline - time.monotonic()))
        # Do not return timeout cards while a started exchange is still
        # finishing. Reserve normally keeps it before the deadline; this short
        # wait covers the response write and stays inside the outer deadline.
        _REFRESH_TRACKER.wait(grace)
        return {
            workspace: future.result() if future.done() else {"_error": {"message": "Gemini account timed out."}}
            for workspace, future in zip(ids, futures)
        }

    def ttl_for(data):
        if not isinstance(data, dict) or set(data) != {"_accounts", "_client"}:
            return 0
        if data["_client"] != client_digest:
            return 0
        entries = data["_accounts"]
        if not isinstance(entries, dict) or entries.keys() != set(ids):
            return 0
        if not all(isinstance(item, dict) for item in entries.values()):
            return 0
        return 15 if any("_error" in item for item in entries.values()) else CACHE_TTL

    data = get_cached_or_fetch(
        "gemini-accounts",
        lambda: {"_client": client_digest, "_accounts": fetch()},
        ttl=CACHE_TTL, ttl_for=ttl_for, wait_timeout=min(4.0, budget / 2),
    )
    entries = data["_accounts"]
    # Removed accounts must not leave their access tokens in the cache.
    _clean_token_cache(set(ids))
    return [
        {**entries[workspace], "identity": {
            "account": True, "account_title": title, "plan": title, "source": "oauth",
            "workspace_id": workspace, "key_fingerprint": workspace,
        }}
        for account, title, workspace in zip(accounts, gemini_accounts.account_titles(accounts), ids)
    ]


# ==================== Fetching ====================


def _fetch_gemini_usage_uncached() -> dict:
    groups = _parse_usage(_usage_data(_run_agy_usage()))
    # A result with no usable bucket would be cached as a card with no gauges.
    if not any(group["buckets"] for group in groups):
        raise RuntimeError("`agy -p /usage` returned no usable quota buckets.")
    return {"groups": groups}


def get_gemini_usage(browsers: list[str] | None = None) -> dict | list[dict]:
    # Read client credentials and accounts from one snapshot. A missing file
    # keeps the agy fallback. An unreadable file is an error and must not wipe
    # saved account cards or their token caches.
    try:
        values = read_conf(CONFIG_PATH)
    except FileNotFoundError:
        values = {}
    except (OSError, UnicodeDecodeError):
        raise RuntimeError(
            "gemini.conf could not be read; check its permissions or encoding."
        ) from None
    accounts = gemini_accounts.accounts_from_values(values)
    if accounts:
        return _saved_usages(accounts, values)
    _clean_token_cache(set())

    usage = get_cached_or_fetch("gemini", _fetch_gemini_usage_uncached, ttl=CACHE_TTL)
    # The labels are read on every call, so an edit of gemini.conf shows at
    # once and is never hidden by the cached quota.
    return {**usage, "identity": _identity(load_gemini_config())}


# ==================== Standalone CLI ====================


def print_cli(usage: dict | list[dict]) -> None:
    if isinstance(usage, list):
        for item in usage:
            print_cli(item)
        return
    identity = usage.get("identity") if isinstance(usage, dict) else None
    if isinstance(identity, dict):
        if identity.get("plan"):
            print(f"Plan              : {identity['plan']}")
        if identity.get("email"):
            print(f"User              : {identity['email']}")

    if "_error" in usage:
        print(usage["_error"]["message"], file=sys.stderr)
        return
    for label, w in gemini_usage_windows(usage):
        used = float(w["usage_percent"])
        remaining = max(0.0, 100.0 - used)
        reset = format_eta(w["reset_at"]) if w.get("reset_at") else "—"
        print(f"{label:<20} : {round(remaining):>3}% remaining  (Reset in {reset})")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Print Gemini (Antigravity) quota to terminal."
    )
    parser.add_argument(
        "--json", action="store_true", help="Print the raw normalized payload."
    )
    args = parser.parse_args()

    try:
        usage = get_gemini_usage()
    except Exception as e:
        print(f"[!] {e}", file=sys.stderr)
        sys.exit(1)

    if args.json:
        print(json.dumps(usage, indent=1, ensure_ascii=False))
    else:
        print_cli(usage)


if __name__ == "__main__":
    main()
