"""Saved Gemini refresh tokens shared by the CLI and GNOME settings.

Each account also stores the immutable ``GEMINI_ID_<n>`` card id. The refresh
path writes a rotated refresh token and this id in one targeted, locked edit,
so rotation keeps the layout card while other account lines stay unchanged.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

from go_accounts import (
    _remove_assignments,
    check_title,
    key_fingerprint,
    parse_conf,
    read_conf,
)
from toml_edit import check_secret_value, edit_secret_file, upsert_secret_value


GEMINI_CONFIG_PATH = Path("~/.config/agent-quota/gemini.conf").expanduser()
MAX_ACCOUNTS = 10
ACCOUNT_KEY_RE = re.compile(r"^GEMINI_REFRESH_TOKEN(?:_([1-9]\d*))?$")
ACCOUNT_TITLE_RE = re.compile(r"^GEMINI_TITLE(?:_([1-9]\d*))?$")
STABLE_ID_RE = re.compile(r"^GEMINI_ID(?:_([1-9]\d*))?$")
ACCOUNT_ID_PATTERN = re.compile(r"^[A-Za-z0-9._+-]{1,64}$")
# Also remove stale spellings such as _0 and _01 on save.
ANY_ACCOUNT_KEY_RE = re.compile(r"GEMINI_(?:REFRESH_TOKEN|TITLE|ID)(?:_\d+)?")
REFRESH_RESERVE_SECONDS = 0.05


class GeminiAccountError(Exception):
    """A controlled credential-file error that is safe to show and cache."""


class GeminiRefreshDeferred(GeminiAccountError):
    """The refresh was not started because its deadline was too near."""


def accounts_from_values(values: dict[str, str]) -> list[dict]:
    """Read tokens, titles and stable ids in numeric order."""
    entries: dict[int, dict] = {}
    for name, value in values.items():
        for pattern, field in (
            (ACCOUNT_KEY_RE, "key"), (ACCOUNT_TITLE_RE, "title"), (STABLE_ID_RE, "id")
        ):
            match = pattern.fullmatch(name)
            if match and value:
                index = int(match.group(1) or 1)
                entries.setdefault(index, {})[field] = value
    accounts = []
    for index in sorted(entries):
        entry = entries[index]
        if not entry.get("key"):
            continue
        accounts.append({
            "key": entry["key"], "title": entry.get("title", ""),
            "id": entry.get("id", ""), "index": index,
        })
    return accounts


def load_saved_accounts(config_path: Path | None = None) -> list[dict]:
    """Load saved accounts, leaving implicit titles empty."""
    return accounts_from_values(read_conf(config_path or GEMINI_CONFIG_PATH))


def account_titles(accounts: list[dict]) -> list[str]:
    """Reserve explicit titles before assigning Gemini, Gemini 2, and so on."""
    titles = [str(account.get("title") or "").strip() for account in accounts]
    taken = set(titles)
    number = 1
    for position, title in enumerate(titles):
        if title:
            continue
        while True:
            candidate = "Gemini" if number == 1 else f"Gemini {number}"
            number += 1
            if candidate not in taken:
                titles[position] = candidate
                break
    return titles


def workspace_ids(accounts: list[dict]) -> list[str]:
    """Stable card identities across renames and refresh-token rotation."""
    seen: set[str] = set()
    ids = []
    for account in accounts:
        base = str(account.get("id") or "").strip() or key_fingerprint(account["key"])
        candidate = base
        counter = 2
        while candidate in seen:
            candidate = f"{base}#{counter}"
            counter += 1
        seen.add(candidate)
        ids.append(candidate)
    return ids


def check_stable_id(value: object) -> str:
    """One immutable card id: a safe layout suffix and never a title."""
    if not isinstance(value, str):
        raise ValueError("the account id must be a string")
    stable_id = value.strip()
    if not stable_id or not ACCOUNT_ID_PATTERN.fullmatch(stable_id):
        raise ValueError("the account id must use letters, digits and ._+- only, up to 64")
    return stable_id


def layout_accounts(accounts: list[dict]) -> list[dict]:
    """Return the public snapshot for layout and settings edits."""
    return [
        {"index": account["index"], "title": title, "workspaceId": workspace_id}
        for account, title, workspace_id in zip(
            accounts, account_titles(accounts), workspace_ids(accounts)
        )
    ]


def _checked_accounts(accounts: list[dict], limit: int) -> list[dict]:
    """Validate all credentials before writing and assign consecutive indexes."""
    if len(accounts) > limit:
        raise ValueError(f"at most {limit} accounts")
    checked = []
    owners: dict[str, str] = {}
    id_owners: dict[str, str] = {}
    for position, account in enumerate(accounts, 1):
        if not isinstance(account, dict):
            raise ValueError("each account must be an object")
        # Only use a validated number in errors. An invalid index may contain a token.
        index = account.get("index")
        if "index" in account and (type(index) is not int or index < 1):
            raise ValueError("invalid account index")
        label = f"account {index}" if index else "new account"
        key = account.get("key")
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"{label}: each account needs a refresh token")
        key = key.strip()
        try:
            check_secret_value(key)
            title = check_title(account.get("title", ""))
            stable_id = check_stable_id(account.get("id")) if account.get("id") else key_fingerprint(key)
        except ValueError as error:
            raise ValueError(f"{label}: {error}") from error
        if key in owners:
            owner = owners[key]
            if owner != "new account":
                raise ValueError(f"{label}: this refresh token is already saved as {owner}")
            raise ValueError(f"{label}: the same refresh token is listed twice")
        owners[key] = label
        if stable_id in id_owners:
            raise ValueError(f"{label}: this account id is already used by {id_owners[stable_id]}")
        id_owners[stable_id] = label
        checked.append({"key": key, "title": title, "id": stable_id, "index": position})
    if len(set(account_titles(checked))) != len(checked):
        raise ValueError("account titles must be unique")
    return checked


def merge_entries(existing: list[dict], entries: list[dict]) -> list[dict]:
    """Resolve retained tokens by index and omit accounts missing from the edit."""
    by_index = {account["index"]: account for account in existing}
    merged = []
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("each account must be an object")
        if "index" not in entry:
            merged.append(entry)
            continue
        if "key" in entry:
            raise ValueError("an account entry takes either index or key, not both")
        index = entry["index"]
        if type(index) is not int or index not in by_index:
            raise ValueError("unknown account index")
        if index in seen:
            raise ValueError("duplicate account index")
        seen.add(index)
        merged.append({**by_index[index], "title": entry.get("title", "")})
    return merged


def _render_conf(text: str, values: dict[str, str], accounts: list[dict]) -> str:
    """Replace account assignments and preserve plan, user and other settings."""
    updates = {}
    for account in accounts:
        index = account["index"]
        updates[f"GEMINI_REFRESH_TOKEN_{index}"] = account["key"]
        if account.get("id"):
            updates[f"GEMINI_ID_{index}"] = account["id"]
        if account["title"]:
            updates[f"GEMINI_TITLE_{index}"] = account["title"]
    stale = {name for name in values if ANY_ACCOUNT_KEY_RE.fullmatch(name) and name not in updates}
    if stale:
        text = _remove_assignments(text, stale)
    for name, value in updates.items():
        text = upsert_secret_value(text, name, value)
    return text


def _check_expected(existing: list[dict], expected: object) -> None:
    """Check fingerprints too, since a replacement can retain its index and title."""
    if not isinstance(expected, list) or not all(isinstance(item, dict) for item in expected):
        raise ValueError("expected must be the account list the page rendered")
    snapshot = [
        {name: item.get(name) for name in ("index", "title", "workspaceId")}
        for item in expected
    ]
    if snapshot != layout_accounts(existing):
        raise ValueError("Gemini accounts changed since the page loaded. Reload and retry")


def _write_accounts(
    entries: list[dict], expected: object, path: Path, *, merge: bool
) -> list[dict]:
    result = []

    def edit(text: str) -> str:
        values = parse_conf(text)
        existing = accounts_from_values(values)
        if merge or expected is not None:
            _check_expected(existing, expected)
        accounts = merge_entries(existing, entries) if merge else entries
        # Allow edits to oversized lists without allowing them to grow.
        checked = _checked_accounts(accounts, max(MAX_ACCOUNTS, len(existing)))
        result[:] = layout_accounts(checked)
        return _render_conf(text, values, checked)

    edit_secret_file(path, edit)
    return result


def _line_key(values: dict[str, str], pattern: re.Pattern, index: int) -> str | None:
    for name in values:
        match = pattern.fullmatch(name)
        if match and int(match.group(1) or 1) == index:
            return name
    return None


def _render_refreshed_conf(
    text: str, values: dict[str, str], index: int,
    refresh_token: str, stable_id: str,
) -> str:
    """Rewrite only one account's refresh token and stable id lines."""
    key_name = _line_key(values, ACCOUNT_KEY_RE, index)
    if key_name is None:
        raise GeminiAccountError("the Gemini account could not be located in gemini.conf")
    id_name = _line_key(values, STABLE_ID_RE, index) or f"GEMINI_ID_{index}"
    try:
        check_secret_value(refresh_token)
        check_stable_id(stable_id)
    except ValueError:
        raise GeminiAccountError("the refreshed Gemini credentials could not be saved") from None
    text = upsert_secret_value(text, key_name, refresh_token)
    return upsert_secret_value(text, id_name, stable_id)


def _find_saved_account(saved: list[dict], snapshot: dict) -> dict | None:
    key = str(snapshot.get("key") or "")
    for account in saved:
        if account["key"] == key:
            return account
    snapshot_id = str(snapshot.get("id") or "").strip() or key_fingerprint(key)
    for account, workspace_id in zip(saved, workspace_ids(saved)):
        if workspace_id == snapshot_id:
            return account
    return None


def refresh_saved_account(
    account: dict, exchange, config_path: Path | None = None,
    *, deadline: float | None = None,
) -> dict | None:
    """Exchange one refresh token under the credential lock and save rotation.

    ``exchange(refresh_token)`` returns ``(access_token, new_refresh_token)``.
    Only the target account's refresh token and stable id lines change. The
    card id is frozen before the exchange and kept across rotation. When a
    concurrent edit already changed the credentials, the saved row is
    returned without an ``access_token`` so the caller can retry it.
    """
    path = config_path or GEMINI_CONFIG_PATH
    result: dict = {"account": None}

    def edit(text: str) -> str:
        values = parse_conf(text)
        saved = accounts_from_values(values)
        target = _find_saved_account(saved, account)
        if target is None:
            return text
        if target["key"] != str(account.get("key") or ""):
            result["account"] = dict(target)
            return text
        stable_id = str(target.get("id") or "").strip() or key_fingerprint(target["key"])
        # Validate the target lines before the exchange can consume the token.
        _render_refreshed_conf(text, values, target["index"], target["key"], stable_id)
        if deadline is not None and deadline - time.monotonic() < REFRESH_RESERVE_SECONDS:
            raise GeminiRefreshDeferred("Gemini account refresh timed out before update.")
        access_token, refresh_token = exchange(target["key"])
        if not isinstance(access_token, str) or not access_token:
            raise GeminiAccountError("Google returned no usable access token.")
        new_key = refresh_token or target["key"]
        if not isinstance(new_key, str):
            raise GeminiAccountError("Google returned an invalid refresh token.")
        new_text = _render_refreshed_conf(text, values, target["index"], new_key, stable_id)
        result["account"] = {
            **target, "key": new_key, "id": stable_id, "access_token": access_token,
        }
        return new_text

    try:
        edit_secret_file(path, edit)
    except (GeminiAccountError, TimeoutError):
        raise
    except Exception:
        raise GeminiAccountError(
            "the Gemini credential file could not be updated after the refresh"
        ) from None
    return result["account"]


def save_gemini_accounts(
    accounts: list[dict], config_path: Path | None = None, *, expected: object = None
) -> None:
    """Replace all saved accounts atomically, optionally checking a snapshot."""
    _write_accounts(accounts, expected, config_path or GEMINI_CONFIG_PATH, merge=False)


def update_gemini_accounts(
    entries: object, expected: object, config_path: Path | None = None
) -> list[dict]:
    """Apply settings edits under the shared lock and return the new public list."""
    if not isinstance(entries, list):
        raise ValueError("accounts must be a list")
    return _write_accounts(entries, expected, config_path or GEMINI_CONFIG_PATH, merge=True)
