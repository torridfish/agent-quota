"""ChatGPT Codex account credentials shared by the CLI and the GNOME settings server.

The provider reads one or more access tokens from
``~/.config/agent-quota/codex.conf``.  Each account is a
``CODEX_ACCESS_TOKEN_<n>`` line (the ChatGPT access token, for example from
``~/.codex/auth.json``) plus an optional ``CODEX_REFRESH_TOKEN_<n>``, an
optional ``CODEX_ACCOUNT_ID_<n>`` (the ``ChatGPT-Account-Id`` header value),
an optional ``CODEX_TITLE_<n>`` and an immutable ``CODEX_ID_<n>`` card
identifier.  Numbered lines that are not part of the saved list are removed
on save, so removing an account never leaves its tokens behind.  With no
saved tokens the browser-cookie sign-in is used (that fallback lives in
providers/codex.py, which owns the cookie flow).

``CODEX_ID_<n>`` is written on the next save for an account that does not
have one yet.  It keeps the card identity across a refresh-token rotation,
which the OAuth exchange performs automatically: before that, the id was the
fingerprint of the refresh token, so a rotated token would have moved the
card.  An id is never derived from a title.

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
import time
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


class CodexAccountError(Exception):
    """A controlled account-file error that is safe to show to the user.

    The provider only echoes this type (and its own controlled errors) into a
    card error or the cache; anything else becomes a generic message.  Never
    build one of these from an arbitrary exception's text.
    """


class CodexRefreshDeferred(CodexAccountError):
    """The refresh was not started because the caller's deadline was too near."""
# Canonical indexes are 1, 2, ...; an unnumbered hand-written line is account 1
# (the same rule as go.conf, so a single-account file never loses its token).
ACCESS_TOKEN_RE = re.compile(r"^CODEX_ACCESS_TOKEN(?:_([1-9]\d*))?$")
REFRESH_TOKEN_RE = re.compile(r"^CODEX_REFRESH_TOKEN(?:_([1-9]\d*))?$")
ACCOUNT_ID_RE = re.compile(r"^CODEX_ACCOUNT_ID(?:_([1-9]\d*))?$")
ACCOUNT_TITLE_RE = re.compile(r"^CODEX_TITLE(?:_([1-9]\d*))?$")
STABLE_ID_RE = re.compile(r"^CODEX_ID(?:_([1-9]\d*))?$")
# Anything that looks like an account line, including stale spellings such as
# `_0` or `_01`, so a save can remove them.
ANY_ACCOUNT_KEY_RE = re.compile(
    r"^CODEX_(?:ACCESS_TOKEN|REFRESH_TOKEN|ACCOUNT_ID|TITLE|ID)(?:_\d+)?$"
)
# A persisted card id must survive the layout-id grammar in layout-model.js /
# settings_server.py, so it never needs sanitising when it becomes
# `codex:<id>`.  `#` is reserved for the collision suffix account_ids adds for
# a hand-edited duplicate.
ACCOUNT_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:@+=-]{1,64}$")
MAX_ACCOUNTS = 10
MAX_TITLE_LENGTH = 40
# A refresh must be able to finish before the caller's deadline: the OAuth
# exchange allows 15 s and the atomic write needs a little room.  The provider
# passes its absolute deadline; a refresh that cannot fit is deferred before
# the single-use token is spent.
REFRESH_RESERVE_SECONDS = 16.0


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
            (STABLE_ID_RE, "id"),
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
                "id": entry.get("id", ""),
                "index": index,
            }
        )
    return accounts


def load_saved_accounts(config_path: Path | None = None) -> list[dict]:
    """Accounts saved in codex.conf, in index order.

    Each item is ``{"key", "refresh_token", "account_id", "title", "id",
    "index"}``; an empty title means "use the default", an empty id means the
    account has not been saved since ids were introduced.  Returns an empty
    list when the file is missing or holds no access token.
    """
    return accounts_from_values(read_conf(config_path or CODEX_CONFIG_PATH))


def public_accounts(accounts: list[dict]) -> list[dict]:
    """The account list as the settings page sees it: never tokens.

    ``workspaceId`` is the immutable card id, so a settings tab can detect
    that an account with the same index and title was replaced under it (see
    ``_check_expected``).
    """
    return [
        {"index": account["index"], "title": title, "workspaceId": stable_id}
        for account, title, stable_id in zip(
            accounts, account_titles(accounts), account_ids(accounts)
        )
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

    A saved ``CODEX_ID_<n>`` wins: the OAuth refresh rotates the refresh token,
    and the card must not move because of it.  An account saved before ids
    existed falls back to the fingerprint of its refresh token (or, when none
    is saved, of its access token); the next save writes that fingerprint as
    the permanent id.  Titles are never part of an id, so renaming an account
    keeps its saved layout card, gauge columns, gauge order, hidden entries
    and top-bar pins.  A duplicate id or token in a hand-edited file still
    gets distinct ids, and no id ever includes the token itself.
    """
    seen: set[str] = set()
    ids: list[str] = []
    for account in accounts:
        fingerprint = str(account.get("id") or "").strip() or key_fingerprint(
            _account_secret(account)
        )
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


def check_stable_id(value: object) -> str:
    """One immutable card id: layout-suffix-safe, never derived from a title."""
    if not isinstance(value, str):
        raise ValueError("the account id must be a string")
    stable_id = value.strip()
    if not stable_id:
        raise ValueError("the account id must not be empty")
    if not ACCOUNT_ID_PATTERN.match(stable_id):
        raise ValueError(
            "the account id may use letters, digits and ._@+=- only, up to 64"
        )
    return stable_id


def _checked_accounts(accounts: list[dict], limit: int = MAX_ACCOUNTS) -> list[dict]:
    """Validated copy: tokens, immutable ids and unique titles.

    An account without a saved id gets the fingerprint of its secret now, so
    the file freezes the card identity before any later token rotation.  Two
    accounts may not share an access token, a non-empty refresh token or an
    id; sharing a refresh token would let two accounts consume each other's
    single-use token on refresh.
    """
    if len(accounts) > limit:
        raise ValueError(f"at most {limit} accounts")
    checked: list[dict] = []
    token_owner: dict[str, str] = {}
    refresh_owner: dict[str, str] = {}
    id_owner: dict[str, str] = {}
    for position, account in enumerate(accounts, 1):
        if not isinstance(account, dict):
            raise ValueError("each account must be an object")
        label = f"account {account['index']}" if account.get("index") else "new account"
        try:
            access = check_access_token(account.get("key"))
            refresh = _optional_token(account.get("refresh_token"), "the refresh token")
            account_id = _optional_token(account.get("account_id"), "the account id")
            title = check_title(account.get("title", ""))
            saved_id = account.get("id")
            stable_id = (
                check_stable_id(saved_id)
                if saved_id not in (None, "")
                else key_fingerprint(refresh or access)
            )
        except ValueError as error:
            raise ValueError(f"{label}: {error}") from error
        owner = token_owner.get(access)
        if owner is not None:
            if owner.startswith("account "):
                raise ValueError(f"{label}: this access token is already saved as {owner}")
            raise ValueError(f"{label}: the same access token is listed twice")
        token_owner[access] = label
        if refresh:
            owner = refresh_owner.get(refresh)
            if owner is not None:
                if owner.startswith("account "):
                    raise ValueError(f"{label}: this refresh token is already saved as {owner}")
                raise ValueError(f"{label}: the same refresh token is listed twice")
            refresh_owner[refresh] = label
        owner = id_owner.get(stable_id)
        if owner is not None:
            raise ValueError(f"{label}: this account id is already used by {owner}")
        id_owner[stable_id] = label
        checked.append(
            {
                "key": access,
                "refresh_token": refresh,
                "account_id": account_id,
                "title": title,
                "id": stable_id,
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
                    "id": by_index[index].get("id", ""),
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
        # The id freezes the card identity before a token rotation can change
        # every other account line.  A hand-written row that no save has
        # normalized yet has no id; the refresh keeps it that way rather than
        # inventing one for an account the user may still be editing.
        if account.get("id"):
            updates[f"CODEX_ID_{position}"] = account["id"]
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
    """Refuse a page edit whose rendered list no longer matches the file.

    ``expected`` entries carry ``index``, ``title`` and (when the page sent
    it) ``workspaceId``.  The id catches an account that the CLI replaced
    while keeping the same index and title; entries without an id still work,
    so a caller written before ids existed is only as strict as before.
    """
    if expected is None:
        return
    current = public_accounts(accounts_from_values(parse_conf(text)))
    if isinstance(expected, list) and len(expected) == len(current):
        for want, have in zip(expected, current):
            if not isinstance(want, dict):
                break
            if want.get("index") != have["index"]:
                break
            if want.get("title") != have["title"]:
                break
            if "workspaceId" in want and want["workspaceId"] != have["workspaceId"]:
                break
        else:
            return
    raise ValueError(
        "Codex accounts changed since the page loaded; reload and retry"
    )


def _effective_id(account: dict) -> str:
    """The immutable id this account would render with, before deduplication."""
    return str(account.get("id") or "").strip() or key_fingerprint(
        _account_secret(account)
    )


def _find_saved_account(
    saved: list[dict], account: dict, ambiguous_ids: set[str] | None = None
) -> dict | None:
    """The saved entry that belongs to `account`.

    Matching order matters for hand-edited files where two accounts share a
    raw ``CODEX_ID``: a plain "first id match" would hand account 1 to
    account 2's refresh.  The account is therefore identified by, in order:

    1. the exact credential pair (survives renumbering, and finds the entry a
       concurrent process just rotated),
    2. the effective id together with the account's saved index (tells two
       duplicate ids apart by position),
    3. the effective id alone, but only when it is unique in the file.

    A duplicate id that cannot be resolved by index is ambiguous: returning
    ``None`` makes the caller refuse the refresh instead of touching another
    account's credentials.
    """
    for item in saved:
        if _same_tokens(item, account):
            return item
    wanted_id = _effective_id(account)
    if ambiguous_ids and wanted_id in ambiguous_ids:
        # The snapshot's id was shared by several accounts.  Once the original
        # pair no longer matches, ownership cannot be established: a removal
        # may have made the id unique, but the survivor is not necessarily
        # this account.  Refuse instead of substituting its credentials.
        return None
    index = account.get("index")
    if isinstance(index, int) and not isinstance(index, bool):
        for item in saved:
            if item.get("index") == index and _effective_id(item) == wanted_id:
                return item
    matches = [item for item in saved if _effective_id(item) == wanted_id]
    if len(matches) == 1:
        return matches[0]
    return None


def ambiguous_account_ids(accounts: list[dict]) -> set[str]:
    """Effective ids shared by more than one account in this snapshot.

    An id that is duplicated here cannot identify an account on its own: a
    later removal can make it unique in the file, and the surviving account
    may be a different one.  The refresh path uses this set to refuse
    credential substitution for such ids.
    """
    counts: dict[str, int] = {}
    for account in accounts:
        raw = _effective_id(account)
        counts[raw] = counts.get(raw, 0) + 1
    return {raw for raw, count in counts.items() if count > 1}


def credential_snapshot(accounts: list[dict]) -> list[tuple[str, str, str]]:
    """The credential triple of every account, in order.

    Internal to the Python process: the settings API and error messages never
    include it.  ``save_codex_accounts`` compares it under the file lock so an
    interactive save cannot overwrite a rotation that landed while the user
    was typing.
    """
    return [
        (
            str(account.get("key") or ""),
            str(account.get("refresh_token") or ""),
            str(account.get("account_id") or ""),
        )
        for account in accounts
    ]


def _same_tokens(saved: dict, account: dict) -> bool:
    return (
        saved["key"] == account.get("key")
        and saved["refresh_token"] == account.get("refresh_token", "")
    )


def _field_key(
    values: dict[str, str], pattern: re.Pattern[str], index: int, *, require_value: bool = True
) -> str | None:
    """The key spelling that supplies one field of an account at `index`.

    The loader (`accounts_from_values`) overwrites the field for every
    matching truthy assignment while it walks `parse_conf`'s order, so the
    LAST matching spelling is the effective one.  Returning that same key
    keeps the loader and the targeted writer in agreement when the
    unnumbered and numbered forms coexist (hand-written files may use either,
    and sparse indexes are allowed).

    With ``require_value=False`` the last matching key is returned even when
    its value is empty; the id renderer uses that only when no effective
    (nonempty) spelling exists, so an empty leftover line is updated in
    place instead of being shadowed by a new one.
    """
    effective: str | None = None
    for key, value in values.items():
        match = pattern.match(key)
        if not match or int(match.group(1) or 1) != index:
            continue
        if require_value and not value:
            continue
        effective = key
    return effective


def _refresh_keys(values: dict[str, str], index: int) -> tuple[str, str]:
    """The access-token and refresh-token lines of one saved account."""
    access_key = _field_key(values, ACCESS_TOKEN_RE, index)
    refresh_key = _field_key(values, REFRESH_TOKEN_RE, index)
    if access_key is None or refresh_key is None:
        raise CodexAccountError(
            "the Codex account could not be located in codex.conf"
        )
    return access_key, refresh_key


def _render_refreshed_conf(
    text: str,
    values: dict[str, str],
    index: int,
    access_token: str,
    refresh_token: str,
    stable_id: str,
) -> str:
    """Rewrite ONLY the target account's token and id lines.

    Automatic refresh must not renumber other accounts or remove sparse or
    unnumbered entries a hand-written file may hold; that is reserved for an
    explicit account save (see ``_render_conf``).  Everything else is left
    byte-for-byte as it was.
    """
    access_key, refresh_key = _refresh_keys(values, index)
    id_key = _field_key(values, STABLE_ID_RE, index) or _field_key(
        values, STABLE_ID_RE, index, require_value=False
    )
    updates = {
        access_key: access_token,
        refresh_key: refresh_token,
        id_key or f"CODEX_ID_{index}": stable_id,
    }
    for key, value in updates.items():
        try:
            check_secret_value(value)
        except ValueError:
            # The value may be a token returned by the exchange; never repeat
            # it in the error text.
            raise CodexAccountError(
                "the refreshed Codex credentials could not be saved"
            ) from None
        text = upsert_secret_value(text, key, value)
    return text


def refresh_saved_account(
    account: dict,
    exchange,
    config_path: Path | None = None,
    *,
    deadline: float | None = None,
    ambiguous_ids: set[str] | None = None,
) -> dict | None:
    """Refresh one saved account under the credential-file lock, then persist it.

    ``exchange(refresh_token)`` performs the network exchange and returns the
    new ``(access_token, refresh_token_or_None)``.  It runs while the
    credential-file lock is held, so two processes (CLI and GNOME) can never
    exchange the same single-use refresh token at the same time.

    A refresh is a targeted update: only the target account's access token,
    refresh token and immutable id lines change, at the account's existing
    index.  Every other row is preserved as it is; whole-list renumbering and
    stale-line removal stay in explicit saves.  The lines to rewrite are
    located BEFORE the exchange, and an exchange that cannot finish before
    `deadline` (absolute, from time.monotonic) is not started at all, so a
    single-use refresh token is never spent on a write that cannot happen.

    The lock is taken before the file is read.  When another process already
    replaced the tokens, its saved values are returned without an exchange.
    The new tokens are written only when the saved tokens still equal the
    snapshot that asked for the refresh (compare-and-swap), so a concurrent
    rename, removal or re-paste is never overwritten.  Returns the saved
    account after the call, or ``None`` when it is no longer saved.
    """
    path = config_path or CODEX_CONFIG_PATH
    result: dict[str, dict | None] = {"account": None}

    def edit(text: str) -> str:
        values = parse_conf(text)
        saved = accounts_from_values(values)
        # A duplicate can APPEAR in the file while the fetch is in flight
        # (another writer adds or renumbers an account with the same id), so
        # the guard is the union of the snapshot's ambiguities and the ones
        # the current file holds, not just the snapshot's.
        live_ambiguous = ambiguous_account_ids(saved)
        ambiguous = set(ambiguous_ids or ()) | live_ambiguous
        target = _find_saved_account(saved, account, ambiguous)
        if target is None:
            return text
        if not _same_tokens(target, account):
            # Another writer already refreshed or replaced these credentials.
            result["account"] = target
            return text
        if not target["refresh_token"]:
            result["account"] = target
            return text
        # Locate the lines now, before anything is spent, and dry-run the
        # targeted rewrite with the current values.  This validates the
        # effective id line and every target field the renderer will write
        # (for example a hand-written CODEX_ID value a token cannot contain)
        # while the single-use refresh token is still usable.
        _refresh_keys(values, target["index"])
        stable_id = str(target.get("id") or "") or key_fingerprint(
            _account_secret(target)
        )
        _render_refreshed_conf(
            text,
            values,
            target["index"],
            target["key"],
            target["refresh_token"],
            stable_id,
        )
        if deadline is not None and deadline - time.monotonic() < REFRESH_RESERVE_SECONDS:
            raise CodexRefreshDeferred(
                "Codex account refresh was deferred because the fetch "
                "deadline was reached"
            )
        access_token, refresh_token = exchange(target["refresh_token"])
        updated = dict(target, key=access_token, id=stable_id)
        if refresh_token:
            updated["refresh_token"] = refresh_token
        new_text = _render_refreshed_conf(
            text,
            values,
            target["index"],
            access_token,
            updated["refresh_token"],
            stable_id,
        )
        result["account"] = updated
        return new_text

    try:
        edit_secret_file(path, edit)
    except CodexAccountError:
        raise
    except (ValueError, OSError):
        # A credential writer, line-rule or exchange-callback error of an
        # unexpected type may carry request data; the message is fixed and
        # never derived from the exception.
        raise CodexAccountError(
            "the Codex credential file could not be updated after the refresh"
        ) from None
    return result["account"]


def save_codex_accounts(
    accounts: list[dict],
    config_path: Path | None = None,
    *,
    expected: object = None,
    expected_credentials: object = None,
) -> None:
    """Replace the saved list in one locked, atomic update.

    Validates everything first, including the titles' line-break rules, so a
    rejected title never leaves earlier tokens written.  Entries no longer
    used are removed, including stale spellings.
    """
    path = config_path or CODEX_CONFIG_PATH

    def edit(text: str) -> str:
        values = parse_conf(text)
        current = accounts_from_values(values)
        if expected_credentials is not None:
            if not isinstance(expected_credentials, (list, tuple)):
                raise ValueError("expected_credentials must be a list")
            if credential_snapshot(current) != list(expected_credentials):
                # Checked under the same lock as the write: a rotation that
                # landed while the caller waited must not be overwritten with
                # the credentials the caller read earlier.
                raise ValueError(
                    "Codex credentials changed while setup was open; "
                    "re-run setup"
                )
        _check_expected(text, expected)
        # An existing list may exceed the UI limit; only growing is refused.
        checked = _checked_accounts(
            accounts, limit=max(MAX_ACCOUNTS, len(current))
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
