"""ChatGPT Codex account credentials shared by the CLI and the GNOME settings server.

The provider reads one or more access tokens from
``~/.config/agent-quota/codex.conf``.  Each account is a
``CODEX_ACCESS_TOKEN_<n>`` line (the ChatGPT access token, for example from
``~/.codex/auth.json``) plus an optional ``CODEX_REFRESH_TOKEN_<n>``, an
optional ``CODEX_ACCOUNT_ID_<n>`` (the ``ChatGPT-Account-Id`` header value)
and an optional ``CODEX_TITLE_<n>``.  Numbered lines that are not part of the
saved list are removed on save, so removing an account never leaves its
tokens behind.  With no saved tokens the browser-cookie sign-in is used (that
fallback lives in providers/codex.py, which owns the cookie flow).

The Codex CLI can hold only one sign-in at a time (``~/.codex/auth.json`` is
replaced by every ``codex login``), so a second account cannot be read from
there; pasting each account's tokens here is the accepted pattern.

Every read-modify-write runs under the same cross-process lock as the other
credential writers (``toml_edit.edit_secret_file``), so the CLI and the
settings server cannot overwrite each other's account list.

This module only touches the credential file and therefore has no network or
curl_cffi dependency: the GNOME settings server bundles it too.
"""

from __future__ import annotations

import re
from pathlib import Path

from go_accounts import (  # noqa: F401  (re-exported helpers)
    check_title,
    key_fingerprint,
    parse_conf,
    read_conf,
)
from toml_edit import (
    check_secret_value,
    edit_secret_file,
    upsert_secret_value,
)


CODEX_CONFIG_PATH = Path("~/.config/agent-quota/codex.conf").expanduser()
# Canonical indexes are 1, 2, ...; an unnumbered hand-written line is account 1
# (the same rule as go.conf, so a single-account file never loses its token).
ACCESS_TOKEN_RE = re.compile(r"^CODEX_ACCESS_TOKEN(?:_([1-9]\d*))?$")
REFRESH_TOKEN_RE = re.compile(r"^CODEX_REFRESH_TOKEN(?:_([1-9]\d*))?$")
ACCOUNT_ID_RE = re.compile(r"^CODEX_ACCOUNT_ID(?:_([1-9]\d*))?$")
ACCOUNT_TITLE_RE = re.compile(r"^CODEX_TITLE(?:_([1-9]\d*))?$")
# Anything that looks like an account line, including stale spellings such as
# `_0` or `_01`, so a save can remove them.
ANY_ACCOUNT_KEY_RE = re.compile(
    r"^CODEX_(?:ACCESS_TOKEN|REFRESH_TOKEN|ACCOUNT_ID|TITLE)(?:_\d+)?$"
)
MAX_ACCOUNTS = 10
MAX_TITLE_LENGTH = 40


def accounts_from_values(values: dict[str, str]) -> list[dict]:
    """Saved accounts from parsed lines, in index order.

    Each item is ``{"key", "refresh_token", "account_id", "title", "index"}``;
    an empty title means "use the default".  ``refresh_token`` and
    ``account_id`` are ``""`` when their lines are missing or empty.
    """
    entries: dict[int, dict] = {}
    for key, value in values.items():
        for pattern, field in (
            (ACCESS_TOKEN_RE, "key"),
            (REFRESH_TOKEN_RE, "refresh_token"),
            (ACCOUNT_ID_RE, "account_id"),
            (ACCOUNT_TITLE_RE, "title"),
        ):
            match = pattern.match(key)
            if match and value:
                entries.setdefault(int(match.group(1) or 1), {})[field] = value
                break

    accounts: list[dict] = []
    for index in sorted(entries):
        entry = entries[index]
        if not entry.get("key"):
            continue
        accounts.append(
            {
                "key": entry["key"],
                "refresh_token": entry.get("refresh_token", ""),
                "account_id": entry.get("account_id", ""),
                "title": entry.get("title", ""),
                "index": index,
            }
        )
    return accounts


def load_saved_accounts(config_path: Path | None = None) -> list[dict]:
    """Accounts saved in codex.conf, in index order.

    Each item is ``{"key", "refresh_token", "account_id", "title", "index"}``;
    an empty title means "use the default".  Returns an empty list when the
    file is missing or holds no access token.
    """
    return accounts_from_values(read_conf(config_path or CODEX_CONFIG_PATH))


def public_accounts(accounts: list[dict]) -> list[dict]:
    """The account list as the settings page sees it: titles only, never tokens."""
    return [
        {"index": account["index"], "title": title}
        for account, title in zip(accounts, account_titles(accounts))
    ]


def account_titles(accounts: list[dict]) -> list[str]:
    """Display title per account: the saved title, else the first free `Codex N`."""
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
                candidate = "Codex" if number == 1 else f"Codex {number}"
                if candidate not in taken:
                    break
                number += 1
            title = candidate
        taken.add(title)
        titles.append(title)
    return titles


def _account_secret(account: dict) -> str:
    """The credential whose fingerprint identifies the account.

    The refresh token wins when one is saved: refreshing the access token
    must not move the account's cards, and a new paste of a fresh access
    token keeps the same card while the refresh token stays.  Without a
    refresh token the access token is the only identity available, so
    replacing it is replacing the credential.
    """
    return str(account.get("refresh_token") or "") or str(account.get("key") or "")


def account_ids(accounts: list[dict]) -> list[str]:
    """Stable layout ids, one per saved account.

    Each account is identified by the fingerprint of its refresh token (or,
    when none is saved, of its access token), not by its title, so renaming
    an account keeps its saved layout card, gauge columns, gauge order,
    hidden entries and top-bar pins.  A token that appears twice in a
    hand-edited file still gets distinct ids.  Replacing both tokens changes
    the id: it is a different credential, and the fingerprint is the only
    stable identity that never includes the token itself.
    """
    seen: set[str] = set()
    ids: list[str] = []
    for account in accounts:
        fingerprint = key_fingerprint(_account_secret(account))
        candidate = fingerprint
        counter = 2
        while candidate in seen:
            candidate = f"{fingerprint}#{counter}"
            counter += 1
        seen.add(candidate)
        ids.append(candidate)
    return ids


def layout_accounts(accounts: list[dict]) -> list[dict]:
    """The public account list plus each account's ``workspaceId``.

    ``workspaceId`` is the stable ``account_ids`` value, so the settings page
    builds the same ``codex:<suffix>`` layout card ids as the popup.  Tokens
    are never included.
    """
    titles = account_titles(accounts)
    return [
        {"index": account["index"], "title": title, "workspaceId": workspace_id}
        for account, title, workspace_id in zip(accounts, titles, account_ids(accounts))
    ]


def check_access_token(value: object) -> str:
    """One access token: a non-empty printable string without line breaks."""
    if not isinstance(value, str):
        raise ValueError("the access token must be a string")
    token = value.strip()
    if not token:
        raise ValueError("each account needs an access token")
    check_secret_value(token)
    return token


def _optional_token(value: object, label: str) -> str:
    """One optional secret line: empty or printable without line breaks."""
    if value in (None, ""):
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    token = value.strip()
    if not token:
        return ""
    check_secret_value(token)
    return token


def _checked_accounts(accounts: list[dict], limit: int = MAX_ACCOUNTS) -> list[dict]:
    """Validated copy: non-empty access tokens, valid and unique titles."""
    if len(accounts) > limit:
        raise ValueError(f"at most {limit} accounts")
    checked: list[dict] = []
    token_owner: dict[str, str] = {}
    for position, account in enumerate(accounts, 1):
        if not isinstance(account, dict):
            raise ValueError("each account must be an object")
        label = f"account {account['index']}" if account.get("index") else "new account"
        try:
            access = check_access_token(account.get("key"))
            refresh = _optional_token(account.get("refresh_token"), "the refresh token")
            account_id = _optional_token(account.get("account_id"), "the account id")
            title = check_title(account.get("title", ""))
        except ValueError as error:
            raise ValueError(f"{label}: {error}") from error
        owner = token_owner.get(access)
        if owner is not None:
            if owner.startswith("account "):
                raise ValueError(f"{label}: this access token is already saved as {owner}")
            raise ValueError(f"{label}: the same access token is listed twice")
        token_owner[access] = label
        checked.append(
            {
                "key": access,
                "refresh_token": refresh,
                "account_id": account_id,
                "title": title,
                "index": position,
            }
        )
    titles = account_titles(checked)
    if len(set(titles)) != len(titles):
        raise ValueError("account titles must be unique")
    return checked


def merge_entries(existing: list[dict], entries: list[dict]) -> list[dict]:
    """Apply page edits to the saved list.

    An entry with ``index`` keeps that saved account's tokens and replaces its
    title; an entry with ``key`` adds a new account, with its optional
    ``refresh_token`` and ``account_id``.  Accounts not listed are dropped.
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
            label = f"account {entry['index']}" if "index" in entry else "new account"
            raise ValueError(f"{label}: {error}") from error
        if "index" in entry:
            index = entry["index"]
            if isinstance(index, bool) or not isinstance(index, int) or index not in by_index:
                raise ValueError(f"unknown account index: {index!r}")
            if index in seen_indexes:
                raise ValueError(f"duplicate account index: {index}")
            seen_indexes.add(index)
            merged.append(
                {
                    "key": by_index[index]["key"],
                    "refresh_token": by_index[index].get("refresh_token", ""),
                    "account_id": by_index[index].get("account_id", ""),
                    "title": title,
                    "index": index,
                }
            )
            continue
        merged.append(
            {
                "key": entry.get("key"),
                "refresh_token": entry.get("refresh_token", ""),
                "account_id": entry.get("account_id", ""),
                "title": title,
            }
        )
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
    """codex.conf text holding exactly `accounts`, removing every other account line."""
    updates: dict[str, str] = {}
    for position, account in enumerate(accounts, 1):
        updates[f"CODEX_ACCESS_TOKEN_{position}"] = account["key"]
        # An optional line is written only when set; an existing one becomes
        # stale below and is removed, so clearing it in the page clears it
        # from the file.
        if account.get("refresh_token"):
            updates[f"CODEX_REFRESH_TOKEN_{position}"] = account["refresh_token"]
        if account.get("account_id"):
            updates[f"CODEX_ACCOUNT_ID_{position}"] = account["account_id"]
        if account["title"]:
            updates[f"CODEX_TITLE_{position}"] = account["title"]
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
            "Codex accounts changed since the page loaded; reload and retry"
        )


def save_codex_accounts(
    accounts: list[dict], config_path: Path | None = None, *, expected: object = None
) -> None:
    """Replace the saved list in one locked, atomic update.

    Validates everything first, including the titles' line-break rules, so a
    rejected title never leaves earlier tokens written.  Entries no longer
    used are removed, including stale spellings.
    """
    path = config_path or CODEX_CONFIG_PATH

    def edit(text: str) -> str:
        _check_expected(text, expected)
        values = parse_conf(text)
        # An existing list may exceed the UI limit; only growing is refused.
        checked = _checked_accounts(
            accounts, limit=max(MAX_ACCOUNTS, len(accounts_from_values(values)))
        )
        return _render_conf(text, values, checked)

    edit_secret_file(path, edit)


def update_codex_accounts(
    entries: object, expected: object, config_path: Path | None = None
) -> list[dict]:
    """Merge page edits into codex.conf under one lock and return the saved
    list (see ``layout_accounts``).

    ``expected`` is the list the page rendered (index and title) and is
    required: this is a replace-all edit, so an unguarded call could drop
    accounts the caller never saw.
    """
    path = config_path or CODEX_CONFIG_PATH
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
