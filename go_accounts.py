"""OpenCode Go account credentials shared by the CLI and the GNOME settings server.

The provider reads one or more API keys from ``~/.config/agent-quota/go.conf``.
Each account is a ``GO_API_KEY_<n>`` line plus an optional ``GO_TITLE_<n>``.
Numbered lines that are not part of the saved list are removed on save, so
removing an account never leaves its key behind.  With no saved keys the single
key in opencode's auth.json is used (that fallback lives in providers/go.py,
which owns auth.json).

Every read-modify-write runs under the same cross-process lock as the other
credential writers (``toml_edit.edit_secret_file``), so the CLI and the settings
server cannot overwrite each other's account list.

This module only touches the credential file and therefore has no network or
curl_cffi dependency: the GNOME settings server bundles it too.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from toml_edit import (
    check_secret_value,
    edit_secret_file,
    read_secret_lines,
    upsert_secret_value,
)


GO_CONFIG_PATH = Path("~/.config/agent-quota/go.conf").expanduser()
# Canonical indexes are 1, 2, ...; the legacy unnumbered key is account 1.
ACCOUNT_KEY_RE = re.compile(r"^GO_API_KEY(?:_([1-9]\d*))?$")
ACCOUNT_TITLE_RE = re.compile(r"^GO_TITLE(?:_([1-9]\d*))?$")
# Anything that looks like an account line, including stale spellings such as
# `_0` or `_01`, so a save can remove them.  GO_ACCOUNT_COUNT is the retired
# bound from an earlier draft and is cleared the same way.
ANY_ACCOUNT_KEY_RE = re.compile(r"^(?:GO_(?:API_KEY|TITLE)(?:_\d+)?|GO_ACCOUNT_COUNT)$")
MAX_ACCOUNTS = 10
MAX_TITLE_LENGTH = 40


def parse_conf(text: str) -> dict[str, str]:
    """`KEY=value` pairs from credential-file text, last assignment winning."""
    values: dict[str, str] = {}
    for line in text.split("\n"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


def read_conf(path: Path) -> dict[str, str]:
    """`KEY=value` pairs from a credential file.

    A missing file is an empty mapping.  Any other read failure is raised: a
    caller must never rewrite a file it could not read.
    """
    try:
        lines = read_secret_lines(path)
    except FileNotFoundError:
        return {}
    return parse_conf("\n".join(lines))


def accounts_from_values(values: dict[str, str]) -> list[dict]:
    """Saved accounts from parsed lines, in index order."""
    entries: dict[int, dict] = {}
    for key, value in values.items():
        match = ACCOUNT_KEY_RE.match(key)
        if match:
            if value:
                entries.setdefault(int(match.group(1) or 1), {})["key"] = value
            continue
        match = ACCOUNT_TITLE_RE.match(key)
        if match and value:
            entries.setdefault(int(match.group(1) or 1), {})["title"] = value

    accounts: list[dict] = []
    for index in sorted(entries):
        entry = entries[index]
        if not entry.get("key"):
            continue
        accounts.append(
            {"key": entry["key"], "title": entry.get("title", ""), "index": index}
        )
    return accounts


def load_saved_accounts(config_path: Path | None = None) -> list[dict]:
    """Accounts saved in go.conf, in index order.

    Each item is ``{"key", "title", "index"}``; an empty title means "use the
    default".  Returns an empty list when the file is missing or holds no key.
    """
    return accounts_from_values(read_conf(config_path or GO_CONFIG_PATH))


def public_accounts(accounts: list[dict]) -> list[dict]:
    """The account list as the settings page sees it: titles only, never keys."""
    return [
        {"index": account["index"], "title": title}
        for account, title in zip(accounts, account_titles(accounts))
    ]


def layout_accounts(accounts: list[dict]) -> list[dict]:
    """The public account list plus each account's ``workspaceId``.

    ``workspaceId`` is the ``workspace_id`` that providers/go.py reports for
    the account, so the settings page builds the same ``go:<suffix>`` layout
    card ids as the popup.  Keys are never included.
    """
    titles = account_titles(accounts)
    return [
        {"index": account["index"], "title": title, "workspaceId": workspace_id}
        for account, title, workspace_id in zip(
            accounts, titles, workspace_ids(accounts)
        )
    ]


def account_titles(accounts: list[dict]) -> list[str]:
    """Display title per account: the saved title, else the first free `Go N`."""
    taken = {
        str(account.get("title") or "").strip()
        for account in accounts
        if str(account.get("title") or "").strip()
    }
    titles: list[str] = []
    for account in accounts:
        title = str(account.get("title") or "").strip()
        if not title:
            number = 1
            while True:
                candidate = "Go" if number == 1 else f"Go {number}"
                if candidate not in taken:
                    break
                number += 1
            title = candidate
        taken.add(title)
        titles.append(title)
    return titles


def workspace_ids(accounts: list[dict]) -> list[str]:
    """Stable layout ids; the single auth.json account keeps the bare key.

    Each saved account is identified by the fingerprint of its API key, not by
    its title, so renaming an account keeps its saved layout card, gauge
    columns, gauge order and hidden state.  A key that appears twice in a
    hand-edited file still gets distinct ids.  Replacing the key changes the
    id: it is a different credential, and the fingerprint is the only stable
    identity that never includes the key itself.
    """
    if len(accounts) == 1 and accounts[0].get("source") == "auth.json":
        return [""]
    seen: set[str] = set()
    ids: list[str] = []
    for account in accounts:
        fingerprint = key_fingerprint(str(account.get("key") or ""))
        candidate = fingerprint
        counter = 2
        while candidate in seen:
            candidate = f"{fingerprint}#{counter}"
            counter += 1
        seen.add(candidate)
        ids.append(candidate)
    return ids


def key_fingerprint(key: str) -> str:
    """Short non-reversible key fingerprint.

    ``workspace_ids`` uses it as the stable layout id of a saved account, and
    the Go cache uses it to notice a replaced key, without ever storing the
    key itself.
    """
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def check_title(title: object) -> str:
    """One display title: trimmed, printable, without line breaks."""
    if not isinstance(title, str):
        raise ValueError("account title must be a string")
    title = title.strip()
    if len(title) > MAX_TITLE_LENGTH:
        raise ValueError(f"account title is longer than {MAX_TITLE_LENGTH} characters")
    if not title.isprintable():
        raise ValueError("account title must be printable text")
    # The same line-break rules as a credential value (U+2028 and friends).
    check_secret_value(title)
    return title


def _checked_accounts(accounts: list[dict], limit: int = MAX_ACCOUNTS) -> list[dict]:
    """Validated copy: non-empty unique keys, valid and unique titles."""
    if len(accounts) > limit:
        raise ValueError(f"at most {limit} accounts")
    checked: list[dict] = []
    key_owner: dict[str, str] = {}
    for position, account in enumerate(accounts, 1):
        if not isinstance(account, dict):
            raise ValueError("each account must be an object")
        label = f"account {account['index']}" if account.get("index") else "new account"
        key = account.get("key")
        if not isinstance(key, str) or not key.strip():
            raise ValueError(f"{label}: each account needs an API key")
        key = key.strip()
        try:
            check_secret_value(key)
        except ValueError as error:
            raise ValueError(f"{label}: {error}") from error
        owner = key_owner.get(key)
        if owner is not None:
            if owner.startswith("account "):
                raise ValueError(
                    f"{label}: this API key is already saved as {owner}"
                )
            raise ValueError(f"{label}: the same API key is listed twice")
        key_owner[key] = label
        try:
            title = check_title(account.get("title", ""))
        except ValueError as error:
            raise ValueError(f"{label}: {error}") from error
        checked.append({"key": key, "title": title, "index": position})
    titles = account_titles(checked)
    if len(set(titles)) != len(titles):
        raise ValueError("account titles must be unique")
    return checked


def merge_entries(existing: list[dict], entries: list[dict]) -> list[dict]:
    """Apply page edits to the saved list.

    An entry with ``index`` keeps that saved account's key and replaces its
    title; an entry with ``key`` adds a new account.  Accounts not listed are
    dropped.
    """
    by_index = {account["index"]: account for account in existing}
    merged: list[dict] = []
    seen_indexes: set[int] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("each account must be an object")
        if "index" in entry and "key" in entry:
            raise ValueError("an account entry takes either index or key, not both")
        try:
            title = check_title(entry.get("title", ""))
        except ValueError as error:
            label = (
                f"account {entry['index']}" if "index" in entry else "new account"
            )
            raise ValueError(f"{label}: {error}") from error
        if "index" in entry:
            index = entry["index"]
            if isinstance(index, bool) or not isinstance(index, int) or index not in by_index:
                raise ValueError(f"unknown account index: {index!r}")
            if index in seen_indexes:
                raise ValueError(f"duplicate account index: {index}")
            seen_indexes.add(index)
            merged.append({"key": by_index[index]["key"], "title": title, "index": index})
            continue
        key = entry.get("key")
        if not isinstance(key, str) or not key.strip():
            raise ValueError("a new account needs an API key")
        merged.append({"key": key.strip(), "title": title})
    return merged


def _remove_assignments(text: str, keys: set[str]) -> str:
    """Drop every `KEY=value` line whose key is in `keys`, keeping everything else."""
    kept: list[str] = []
    for line in text.split("\n"):
        stripped = line.strip()
        if "=" in stripped and not stripped.startswith("#"):
            if stripped.partition("=")[0].strip() in keys:
                continue
        kept.append(line)
    return "\n".join(kept)


def _render_conf(text: str, values: dict[str, str], accounts: list[dict]) -> str:
    """go.conf text holding exactly `accounts`, removing every other account line."""
    updates: dict[str, str] = {}
    for position, account in enumerate(accounts, 1):
        updates[f"GO_API_KEY_{position}"] = account["key"]
        # An empty title needs no line; an existing one becomes stale below.
        if account["title"]:
            updates[f"GO_TITLE_{position}"] = account["title"]
    stale = {
        key
        for key in values
        if ANY_ACCOUNT_KEY_RE.match(key) and key not in updates
    }
    if stale:
        text = _remove_assignments(text, stale)
    for key, value in updates.items():
        check_secret_value(value)
        text = upsert_secret_value(text, key, value)
    return text


def _check_expected(text: str, expected: object) -> None:
    if expected is None:
        return
    if expected != public_accounts(accounts_from_values(parse_conf(text))):
        raise ValueError(
            "OpenCode Go accounts changed since the page loaded; reload and retry"
        )


def save_go_accounts(
    accounts: list[dict], config_path: Path | None = None, *, expected: object = None
) -> None:
    """Replace the saved list in one locked, atomic update.

    Validates everything first, including the titles' line-break rules, so a
    rejected title never leaves earlier keys written.  Entries no longer used
    are removed, including the legacy unnumbered and stale spellings.
    """
    path = config_path or GO_CONFIG_PATH

    def edit(text: str) -> str:
        _check_expected(text, expected)
        values = parse_conf(text)
        # An existing list may exceed the UI limit; only growing is refused.
        checked = _checked_accounts(
            accounts, limit=max(MAX_ACCOUNTS, len(accounts_from_values(values)))
        )
        return _render_conf(text, values, checked)

    edit_secret_file(path, edit)


def update_go_accounts(
    entries: object, expected: object, config_path: Path | None = None
) -> list[dict]:
    """Merge page edits into go.conf under one lock and return the saved list
    (see ``layout_accounts``).

    ``expected`` is the list the page rendered (index and title) and is
    required: this is a replace-all edit, so an unguarded call could drop
    accounts the caller never saw.
    """
    path = config_path or GO_CONFIG_PATH
    if not isinstance(entries, list):
        raise ValueError("accounts must be a list")
    if not isinstance(expected, list):
        raise ValueError("expected must be the account list the page rendered")

    result: list[dict] = []

    def edit(text: str) -> str:
        _check_expected(text, expected)
        values = parse_conf(text)
        existing = accounts_from_values(values)
        merged = merge_entries(existing, entries)
        checked = _checked_accounts(merged, limit=max(MAX_ACCOUNTS, len(existing)))
        result[:] = layout_accounts(checked)
        return _render_conf(text, values, checked)

    edit_secret_file(path, edit)
    return result
