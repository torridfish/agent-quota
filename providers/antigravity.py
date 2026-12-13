"""Gemini (Antigravity) usage fetcher.

Gets the quota from the official Antigravity CLI::

    agy -p /usage --output-format json

The command runs the ``/usage`` slash command in headless print mode. It does
not start a model turn (``num_turns`` is 0), so it does not use quota. The
Antigravity terms permit headless use of the unmodified CLI. This module does
not read the CLI's OAuth token and does not call Google endpoints directly.

The JSON result carries the quota pools in ``command.data.groups``, for
example ``Gemini Models`` and ``Claude and GPT models``. Each group can have a
``5h`` and a ``weekly`` bucket.

The CLI does not report the plan or the account email. The user can write
them in ``~/.config/agent-quota/gemini.conf``, the same way as the OpenCode Go
card titles::

    GEMINI_PLAN=Pro
    GEMINI_USER=you@example.com

Both keys are optional. A key that is not set is not shown.
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
from pathlib import Path

from common import format_eta, get_cached_or_fetch
from toml_edit import read_secret_lines


# ==================== Configuration ====================

# Plan and user labels that the user writes; see load_gemini_config.
CONFIG_PATH = Path("~/.config/agent-quota/gemini.conf").expanduser()
CONFIG_KEYS = ("GEMINI_PLAN", "GEMINI_USER")

CACHE_TTL = 120
# One run takes approximately 3 s. The limit stays below the 30 s provider
# deadline in agent_quota.py, so the child is stopped before that deadline.
AGY_TIMEOUT = 25
USAGE_COMMAND = ("-p", "/usage", "--output-format", "json")
# Exits 0 when signed in and 1 when not. It never starts a browser login.
STATUS_COMMAND = ("login", "--status")
STATUS_TIMEOUT = 10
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
_SIGNED_OUT_MESSAGE = "agy is not signed in. Run `agy login` to sign in."


# ==================== User labels ====================


def load_gemini_config(config_path: Path | None = None) -> dict:
    """Read the plan and user labels from ``gemini.conf``.

    The file is optional. A missing, blank, unreadable or unknown entry
    leaves the key ``None``. Old keys in the file, such as the OAuth client
    credentials that earlier versions read, are ignored.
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
        if candidate.is_file():
            return str(candidate)
    return None


def _short(text: str) -> str:
    text = " ".join(str(text or "").split())
    if len(text) > _MAX_ERROR_CHARS:
        return text[: _MAX_ERROR_CHARS - 1] + "…"
    return text


def _login_status(binary: str) -> bool | None:
    """Return True if agy is signed in, False if not, None if unknown.

    ``agy login --status`` only reads the stored sign-in. Running it first
    means that a signed-out agy never gets the usage command, which would
    open a browser login on every refresh. An agy without this subcommand,
    or any other failure, gives None, and the usage command runs as before.
    """
    try:
        proc = subprocess.run(
            [binary, *STATUS_COMMAND],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            cwd=Path.home(),
            timeout=STATUS_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode == 0:
        return True
    output = f"{proc.stdout}\n{proc.stderr}".casefold()
    if proc.returncode == 1 and "not signed in" in output:
        return False
    return None


def _stop(proc: subprocess.Popen) -> None:
    """Stop agy and any child that it started."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, AttributeError):
        try:
            proc.kill()
        except OSError:
            pass


def _run_agy(binary: str) -> tuple[int, str, str, bool]:
    """Run the usage command and return ``(code, stdout, stderr, signed_out)``.

    stderr is read while agy runs. If agy asks for a login, it is stopped at
    once, because it would otherwise wait 60 s for a browser login.
    """
    with subprocess.Popen(
        [binary, *USAGE_COMMAND],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=Path.home(),
        start_new_session=True,
    ) as proc:
        return _watch_agy(proc)


def _watch_agy(proc: subprocess.Popen) -> tuple[int, str, str, bool]:
    stdout_parts: list[str] = []
    stderr_lines: list[str] = []
    signed_out = threading.Event()

    def read_stdout() -> None:
        stdout_parts.append(proc.stdout.read())

    def read_stderr() -> None:
        for line in proc.stderr:
            stderr_lines.append(line)
            if _AUTH_PROMPT in line.casefold():
                signed_out.set()
                _stop(proc)

    readers = [
        threading.Thread(target=read_stdout, daemon=True),
        threading.Thread(target=read_stderr, daemon=True),
    ]
    for reader in readers:
        reader.start()
    try:
        code = proc.wait(timeout=AGY_TIMEOUT)
    except subprocess.TimeoutExpired:
        _stop(proc)
        proc.wait()
        raise RuntimeError(f"`agy -p /usage` did not finish in {AGY_TIMEOUT} s.") from None
    finally:
        for reader in readers:
            reader.join(timeout=2)
    return code, "".join(stdout_parts), "".join(stderr_lines), signed_out.is_set()


def _run_agy_usage() -> dict:
    """Run ``agy -p /usage --output-format json`` and return the parsed result."""
    binary = _agy_binary()
    if not binary:
        raise RuntimeError(
            "Antigravity CLI (agy) not found. Install it and run `agy` once to sign in."
        )
    if _login_status(binary) is False:
        raise RuntimeError(_SIGNED_OUT_MESSAGE)
    try:
        code, stdout, stderr, signed_out = _run_agy(binary)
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
        detail = _short(detail or stderr or stdout)
        if "authentication" in detail.casefold():
            raise RuntimeError(_SIGNED_OUT_MESSAGE)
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
        detail = _short(result.get("error") or result.get("response") or "")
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


def _parse_usage(data: dict) -> list[dict]:
    """Extract per-group normalized buckets from ``command.data``."""
    groups: list[dict] = []
    raw_groups = data.get("groups")
    if not isinstance(raw_groups, list):
        return groups
    for raw_group in raw_groups:
        if not isinstance(raw_group, dict):
            continue
        name = str(raw_group.get("name") or "Quota")
        if _is_argon_quota(name):
            continue
        buckets: list[dict] = []
        raw_buckets = raw_group.get("buckets")
        if isinstance(raw_buckets, list):
            for raw_bucket in raw_buckets:
                if not isinstance(raw_bucket, dict):
                    continue
                bucket_id = str(raw_bucket.get("id") or "")
                display_name = str(raw_bucket.get("name") or "")
                window = str(raw_bucket.get("window") or "")
                if _is_argon_quota(bucket_id, display_name, window):
                    continue
                fraction = raw_bucket.get("remaining_fraction")
                if fraction is None:
                    continue
                try:
                    remaining = max(0.0, min(1.0, float(fraction)))
                except (TypeError, ValueError):
                    continue
                buckets.append(
                    {
                        "bucket_id": bucket_id,
                        "display_name": display_name,
                        "window": window,
                        "reset_at": _reset_at(raw_bucket.get("reset_time")),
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
    its own index as its constraint group.
    """
    groups = usage.get("groups") if isinstance(usage, dict) else None
    if not isinstance(groups, list):
        return []
    sortable: list[tuple[tuple[int, int, int, int], str, dict]] = []
    for group_idx, group in enumerate(groups):
        if not isinstance(group, dict):
            continue
        # The cache can contain quota groups written by older versions.
        name = str(group.get("name") or "")
        if _is_argon_quota(name):
            continue
        pool = _known_quota_pool(name)
        prefix = pool or _short_group_name(name)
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
                    },
                )
            )
    sortable.sort(key=lambda item: item[0])
    return [(label, bucket) for _, label, bucket in sortable]


# ==================== Fetching ====================


def _fetch_gemini_usage_uncached() -> dict:
    groups = _parse_usage(_usage_data(_run_agy_usage()))
    # A result with no usable bucket would be cached as a card with no gauges.
    if not any(group["buckets"] for group in groups):
        raise RuntimeError("`agy -p /usage` returned no usable quota buckets.")
    return {"groups": groups}


def get_gemini_usage(browsers: list[str] | None = None) -> dict:
    # ``browsers`` is accepted for call-site compatibility; this provider
    # uses the agy CLI and never browser cookies.
    usage = get_cached_or_fetch("gemini", _fetch_gemini_usage_uncached, ttl=CACHE_TTL)
    # The labels are read on every call, so an edit of gemini.conf shows at
    # once and is never hidden by the cached quota.
    return {**usage, "identity": _identity(load_gemini_config())}


# ==================== Standalone CLI ====================


def print_cli(usage: dict) -> None:
    identity = usage.get("identity") if isinstance(usage, dict) else None
    if isinstance(identity, dict):
        if identity.get("plan"):
            print(f"Plan              : {identity['plan']}")
        if identity.get("email"):
            print(f"User              : {identity['email']}")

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
