"""Saved Gemini refresh tokens shared by the CLI and GNOME settings."""

from __future__ import annotations

import re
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
ACCOUNT_KEY_RE = re.compile(r"GEMINI_REFRESH_TOKEN(?:_([1-9]\d*))?")
# Also remove stale spellings such as _0 and _01 on save.
ANY_ACCOUNT_KEY_RE = re.compile(r"GEMINI_(?:REFRESH_TOKEN|TITLE)(?:_\d+)?")


def accounts_from_values(values: dict[str, str]) -> list[dict]:
    """Read tokens in numeric order, treating legacy unnumbered keys as slot 1."""
    accounts: dict[int, dict] = {}
    for name, token in values.items():
        match = ACCOUNT_KEY_RE.fullmatch(name)
        if match and token:
            index = int(match.group(1) or 1)
            title = values.get(f"GEMINI_TITLE_{index}", "")
            if index == 1 and not title:
                title = values.get("GEMINI_TITLE", "")
            accounts[index] = {"key": token, "title": title, "index": index}
    return [accounts[index] for index in sorted(accounts)]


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
    """Keep identities stable across renames and disambiguate repeated tokens."""
    counts: dict[str, int] = {}
    ids = []
    for account in accounts:
        fingerprint = key_fingerprint(account["key"])
        count = counts.get(fingerprint, 0) + 1
        counts[fingerprint] = count
        ids.append(fingerprint if count == 1 else f"{fingerprint}#{count}")
    return ids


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
        except ValueError as error:
            raise ValueError(f"{label}: {error}") from error
        if key in owners:
            owner = owners[key]
            if owner != "new account":
                raise ValueError(f"{label}: this refresh token is already saved as {owner}")
            raise ValueError(f"{label}: the same refresh token is listed twice")
        owners[key] = label
        checked.append({"key": key, "title": title, "index": position})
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
