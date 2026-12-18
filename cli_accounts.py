"""Per-account CLI config directories shared by the Claude and Codex providers.

Each account is one directory owned by agent-quota:

* ``~/.config/agent-quota/claude-homes/<id>/`` (used as ``CLAUDE_CONFIG_DIR``)
* ``~/.config/agent-quota/codex-homes/<id>/`` (used as ``CODEX_HOME``)

The official CLI signs in inside that directory.  Credentials stay in the
directory's native files (``.credentials.json`` or ``auth.json``); this module
only keeps each account's immutable id, display title and migration state in a
private ``account.json`` beside them.

This module uses only the standard library plus the dependency-free helpers in
``go_accounts``/``toml_edit`` so the GNOME settings server can bundle it.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import time
from collections.abc import Callable
from pathlib import Path

from go_accounts import check_title, key_fingerprint, parse_conf, read_conf
from toml_edit import atomic_write_text, file_lock


MAX_ACCOUNTS = 10
# Layout card suffixes accept this grammar (see layout-model.js); directory
# names must additionally stay one safe path component.  ``#`` is reserved for
# account_ids collision suffixes, so it is not accepted here.
ACCOUNT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+=\-]{0,63}$")
METADATA_NAME = "account.json"
MIGRATION_NAME = ".migration.json"
LOCK_NAME = ".accounts.lock"


def valid_account_id(value: object) -> bool:
    if not isinstance(value, str):
        return False
    if value in {".", ".."}:
        return False
    return bool(ACCOUNT_ID_PATTERN.fullmatch(value))


def validate_owned_home(homes_dir: Path, home: Path) -> None:
    """Refuse symlinked homes or paths that escape the homes root."""
    root = Path(homes_dir)
    target = Path(home)
    if root.is_symlink():
        raise ValueError("homes directory is a symbolic link")
    if target.is_symlink():
        raise ValueError("account directory is a symbolic link")
    try:
        resolved_root = root.resolve()
        resolved = target.resolve()
    except OSError:
        raise ValueError("account directory could not be resolved") from None
    if resolved.parent != resolved_root or resolved.name != target.name:
        raise ValueError("account directory is not inside the owned homes directory")
    if target.exists() and not target.is_dir():
        raise ValueError("account path is not a directory")


def owned_home_path(homes_dir: Path, account_id: str) -> Path:
    if not valid_account_id(account_id):
        raise ValueError("invalid account id")
    root = Path(homes_dir)
    if root.is_symlink():
        raise ValueError("homes directory is a symbolic link")
    home = root / account_id
    validate_owned_home(root, home)
    return home


def new_account_id(taken: set[str] | None = None) -> str:
    """A random immutable account id that is not a title or a credential."""
    taken = taken or set()
    while True:
        candidate = secrets.token_hex(8)
        if candidate not in taken:
            return candidate


def _write_private_text(path: Path, text: str) -> None:
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("refusing to write through a symbolic link")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    atomic_write_text(path, text, 0o600)


def read_metadata(home: Path) -> dict:
    if Path(home).is_symlink():
        return {}
    path = Path(home) / METADATA_NAME
    if path.is_symlink():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def write_metadata(home: Path, metadata: dict, *, root: Path | None = None) -> None:
    target_home = Path(home)
    if target_home.is_symlink():
        raise ValueError("account directory is a symbolic link")
    if root is not None:
        validate_owned_home(Path(root), target_home)
    path = target_home / METADATA_NAME
    if path.is_symlink():
        raise ValueError("account metadata is a symbolic link")
    _write_private_text(
        path,
        json.dumps(metadata, indent=2, sort_keys=True) + "\n",
    )


def ensure_homes_dir(homes_dir: Path) -> None:
    homes_dir = Path(homes_dir)
    if homes_dir.is_symlink():
        raise ValueError("homes directory is a symbolic link")
    if homes_dir.exists() and not homes_dir.is_dir():
        raise ValueError("homes path is not a directory")
    homes_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(homes_dir, 0o700)
    except OSError:
        pass


def home_path(homes_dir: Path, account_id: str) -> Path:
    if not valid_account_id(account_id):
        raise ValueError("invalid account id")
    return homes_dir / account_id


def load_accounts(homes_dir: Path) -> list[dict]:
    """Read the account directories, in saved order, without reading credentials."""
    if not homes_dir.is_dir() or homes_dir.is_symlink():
        return []
    entries: list[tuple[tuple[int, int, str], dict]] = []
    for child in homes_dir.iterdir():
        try:
            if child.is_symlink() or not child.is_dir() or child.name.startswith("."):
                continue
            if child.resolve().parent != homes_dir.resolve() or child.resolve().name != child.name:
                continue
        except OSError:
            continue
        if not valid_account_id(child.name):
            continue
        meta = read_metadata(child)
        order = meta.get("order")
        if isinstance(order, bool) or not isinstance(order, int):
            order = None
        sort_key = (0, order, child.name) if order is not None else (1, 0, child.name)
        entries.append(
            (
                sort_key,
                {
                    "id": child.name,
                    "home": str(child),
                    "path": str(child),
                    "title": str(meta.get("title") or ""),
                    "order": order,
                    "legacy": meta.get("legacy") if isinstance(meta.get("legacy"), dict) else {},
                    "card_id": str(meta.get("card_id") or ""),
                },
            )
        )
    entries.sort(key=lambda item: item[0])
    accounts: list[dict] = []
    for index, (_key, account) in enumerate(entries, 1):
        account["index"] = index
        accounts.append(account)
    return accounts


def account_titles(accounts: list[dict], provider_title: str) -> list[str]:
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
                candidate = provider_title if number == 1 else f"{provider_title} {number}"
                if candidate not in taken:
                    break
                number += 1
            title = candidate
        taken.add(title)
        titles.append(title)
    return titles


def account_ids(accounts: list[dict]) -> list[str]:
    """Immutable per-account card ids; migrated accounts keep their old card id."""
    return [str(account.get("card_id") or account.get("id") or "") for account in accounts]


def layout_accounts(accounts: list[dict], provider_title: str) -> list[dict]:
    titles = account_titles(accounts, provider_title)
    return [
        {"index": account["index"], "title": title, "workspaceId": account_id}
        for account, title, account_id in zip(accounts, titles, account_ids(accounts))
    ]


def remember_ambient_refresh_fingerprint(
    homes_dir: Path, read_refresh_token: Callable[[], str]
) -> None:
    """Record a safe fingerprint of the ambient refresh token on owned accounts.

    The callback keeps provider-specific credential readers in their account
    modules. This shared helper writes only the one-way fingerprint to private
    account metadata and never stores the refresh token itself.
    """
    try:
        refresh_token = read_refresh_token()
    except (OSError, ValueError):
        return
    if not isinstance(refresh_token, str) or not refresh_token:
        return
    fingerprint = key_fingerprint(refresh_token)
    homes = Path(homes_dir)
    try:
        with file_lock(homes / LOCK_NAME):
            for account in load_accounts(homes):
                home = Path(account["home"])
                metadata = read_metadata(home)
                values = metadata.get("ambient_refresh_fingerprints")
                fingerprints = (
                    [value for value in values if isinstance(value, str)]
                    if isinstance(values, list)
                    else []
                )
                if fingerprint in fingerprints:
                    continue
                metadata["ambient_refresh_fingerprints"] = fingerprints + [fingerprint]
                write_metadata(home, metadata, root=homes)
    except (OSError, ValueError):
        # Failure to record the fingerprint must not block normal account edits.
        return


def _next_order(accounts: list[dict]) -> int:
    orders = [
        account["order"]
        for account in accounts
        if isinstance(account.get("order"), int) and not isinstance(account.get("order"), bool)
    ]
    return (max(orders) + 1) if orders else 1


def _check_expected(current: list[dict], expected: object, provider_title: str) -> None:
    if expected is None:
        return
    if not isinstance(expected, list):
        raise ValueError("expected must be the account list the page rendered")
    have = layout_accounts(current, provider_title)
    if not isinstance(expected, list) or len(expected) != len(have):
        raise ValueError("accounts changed since the page loaded; reload and retry")
    for want, current_entry in zip(expected, have):
        if not isinstance(want, dict):
            raise ValueError("accounts changed since the page loaded; reload and retry")
        if want.get("index") != current_entry["index"] or want.get("title") != current_entry["title"]:
            raise ValueError("accounts changed since the page loaded; reload and retry")
        if "workspaceId" in want and want.get("workspaceId") != current_entry["workspaceId"]:
            raise ValueError("accounts changed since the page loaded; reload and retry")


def _read_legacy_entries(
    legacy_path: Path,
    provider: str,
    legacy_parser,
) -> list[dict]:
    if not legacy_path.exists():
        return []
    try:
        values = read_conf(legacy_path)
    except (OSError, UnicodeDecodeError):
        return []
    try:
        raw = legacy_parser(values)
    except Exception:
        return []
    entries: list[dict] = []
    seen: set[str] = set()
    for position, account in enumerate(raw, 1):
        card_id = str(account.get("id") or "").strip()
        if not card_id:
            if provider == "claude":
                secret = str(account.get("key") or "")
                card_id = key_fingerprint(secret) if secret else ""
            else:
                secret = str(account.get("refresh_token") or "") or str(account.get("key") or "")
                card_id = key_fingerprint(secret) if secret else ""
        if not card_id:
            continue
        candidate = card_id
        counter = 2
        while candidate in seen:
            candidate = f"{card_id}#{counter}"
            counter += 1
        seen.add(candidate)
        title = str(account.get("title") or "").strip()
        entries.append({"card_id": candidate, "title": title, "index": position})
    return entries


def _migration_dir_id(card_id: str) -> str:
    if valid_account_id(card_id):
        return card_id
    return key_fingerprint(card_id)


def migrate_legacy_accounts(
    homes_dir: Path,
    legacy_path: Path,
    provider: str,
    legacy_parser,
) -> None:
    """Turn legacy claude.conf/codex.conf accounts into migration directories.

    The old pasted credentials are never copied into the new directories and
    the old conf files are left readable for this release.  Each legacy account
    gets a directory named from its stable old card id, with ``reauth_required``
    metadata, so its layout card keeps the same id while the user signs in with
    the official CLI in that directory.
    """
    if not legacy_path.exists() and not homes_dir.exists():
        return
    entries = _read_legacy_entries(legacy_path, provider, legacy_parser)
    if not entries:
        return
    ensure_homes_dir(homes_dir)
    marker_path = homes_dir / MIGRATION_NAME
    with file_lock(homes_dir / LOCK_NAME):
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            marker = {}
        if not isinstance(marker, dict):
            marker = {}
        migrated = marker.get("migrated")
        if not isinstance(migrated, dict):
            migrated = {}
        changed = False
        for entry in entries:
            card_id = entry["card_id"]
            if card_id in migrated:
                continue
            dir_id = _migration_dir_id(card_id)
            taken = {item.name for item in homes_dir.iterdir() if item.is_dir()}
            if dir_id in taken and not valid_account_id(card_id):
                counter = 2
                base = dir_id
                while dir_id in taken:
                    dir_id = f"{base}-{counter}"
                    counter += 1
            home = homes_dir / dir_id
            try:
                if home.is_symlink():
                    continue
                validate_owned_home(homes_dir, home)
            except ValueError:
                continue
            home.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                os.chmod(home, 0o700)
            except OSError:
                pass
            meta = read_metadata(home)
            if not meta:
                meta = {
                    "id": dir_id,
                    "title": entry["title"],
                    "order": entry["index"],
                }
            meta.setdefault("id", dir_id)
            meta["card_id"] = card_id
            meta["legacy"] = {
                "conf": str(legacy_path),
                "card_id": card_id,
                "index": entry["index"],
                "reauth_required": True,
            }
            if not meta.get("title") and entry["title"]:
                meta["title"] = entry["title"]
            write_metadata(home, meta, root=homes_dir)
            migrated[card_id] = dir_id
            changed = True
        if changed:
            marker["migrated"] = migrated
            _write_private_text(
                marker_path, json.dumps(marker, indent=2, sort_keys=True) + "\n"
            )


def check_title_value(title: object) -> str:
    try:
        return check_title(title if title is not None else "")
    except ValueError as error:
        raise ValueError(str(error)) from error


def update_accounts(
    homes_dir: Path,
    provider_title: str,
    entries: object,
    expected: object,
    *,
    legacy_path: Path | None = None,
    legacy_parser=None,
    provider: str = "",
    create_missing: bool = True,
    before_remove: Callable[[dict], None] | None = None,
) -> list[dict]:
    """Apply a page edit to the per-account directories under one lock.

    Existing entries are matched by ``index`` and keep their directory and id.
    A new entry (no ``index``) creates a fresh account directory so the
    settings page can start the CLI sign-in there.  Entries not listed have
    their directories removed.  Pasted credentials are rejected.
    """
    if not isinstance(entries, list):
        raise ValueError("accounts must be a list")
    if not isinstance(expected, list):
        raise ValueError("expected must be the account list the page rendered")
    if legacy_path is not None and legacy_parser is not None:
        migrate_legacy_accounts(homes_dir, legacy_path, provider, legacy_parser)
    ensure_homes_dir(homes_dir)
    result: list[dict] = []
    with file_lock(homes_dir / LOCK_NAME):
        current = load_accounts(homes_dir)
        _check_expected(current, expected, provider_title)
        by_index = {account["index"]: account for account in current}
        used_indexes: set[int] = set()
        merged: list[dict] = []
        seen_titles: set[str] = set()
        for position, entry in enumerate(entries, 1):
            if not isinstance(entry, dict):
                raise ValueError("each account must be an object")
            label = f"account {entry['index']}" if entry.get("index") else "new account"
            try:
                title = check_title(entry.get("title", ""))
            except ValueError as error:
                raise ValueError(f"{label}: {error}") from error
            if "index" in entry:
                index = entry["index"]
                if isinstance(index, bool) or not isinstance(index, int) or index not in by_index:
                    raise ValueError(f"unknown account index: {index!r}")
                if index in used_indexes:
                    raise ValueError(f"duplicate account index: {index}")
                if "key" in entry or "token" in entry:
                    raise ValueError(
                        f"{label}: pasted credentials are not supported; sign in with the CLI"
                    )
                used_indexes.add(index)
                merged.append(
                    {
                        "existing": by_index[index],
                        "title": title,
                        "index": index,
                    }
                )
            else:
                if "key" in entry or "token" in entry:
                    raise ValueError(
                        "pasted credentials are not supported; sign in with the CLI"
                    )
                for forbidden in ("key", "refresh_token", "access_token", "session_key"):
                    if forbidden in entry:
                        raise ValueError(
                            "pasted credentials are not supported; sign in with the CLI"
                        )
                wanted_id = entry.get("id", entry.get("workspaceId", ""))
                if wanted_id not in (None, ""):
                    if not valid_account_id(wanted_id):
                        raise ValueError("invalid account id")
                    if any(account["id"] == wanted_id for account in current) or any(
                        item.get("new_id") == wanted_id for item in merged
                    ):
                        raise ValueError("this account id is already used")
                    new_id = wanted_id
                else:
                    existing_ids = {account["id"] for account in current} | {
                        item.get("new_id", "") for item in merged
                    }
                    new_id = new_account_id(existing_ids)
                merged.append({"new_id": new_id, "title": title})
            if title:
                if title in seen_titles:
                    raise ValueError("account titles must be unique")
                seen_titles.add(title)
        # Validate default titles uniqueness and cap before touching disk.
        if len(merged) > MAX_ACCOUNTS and len(merged) > len(current):
            raise ValueError(f"at most {MAX_ACCOUNTS} accounts")
        prospective = [
            {
                "title": item.get("title") or (item.get("existing") or {}).get("title") or "",
                "index": position,
            }
            for position, item in enumerate(merged, 1)
        ]
        suggested = account_titles(prospective, provider_title)
        if len(set(suggested)) != len(suggested):
            raise ValueError("account titles must be unique")
        seen_ids: set[str] = set()
        for item in merged:
            account_id = (
                item["existing"]["id"] if "existing" in item else item["new_id"]
            )
            if account_id in seen_ids:
                raise ValueError("account ids must be unique")
            seen_ids.add(account_id)

        # Ask every removed account to stop before changing any title or
        # deleting any directory. If one process cannot stop, the rendered
        # account list remains valid for a retry.
        keep_ids = {
            item["existing"]["id"] if "existing" in item else item["new_id"]
            for item in merged
        }
        removals: list[tuple[dict, Path]] = []
        for account in current:
            if account["id"] in keep_ids:
                continue
            home = Path(account["home"])
            try:
                resolved_root = homes_dir.resolve()
                resolved_home = home.resolve()
                resolved_home.relative_to(resolved_root)
            except (OSError, ValueError):
                continue
            if resolved_home != resolved_root:
                removals.append((account, home))
        if before_remove is not None:
            for account, _home in removals:
                before_remove(account)

        # Validation and process cancellation are complete; now update
        # directories and metadata.
        next_order = _next_order(current)
        for position, item in enumerate(merged, 1):
            if "existing" in item:
                account = item["existing"]
                home = Path(account["home"])
                validate_owned_home(homes_dir, home)
                meta = read_metadata(home) or {
                    "id": account["id"],
                    "order": account.get("order"),
                }
                meta.setdefault("id", account["id"])
                if meta.get("order") is None:
                    meta["order"] = next_order
                    next_order += 1
                meta["title"] = item["title"]
                write_metadata(home, meta, root=homes_dir)
            else:
                account_id = item["new_id"]
                home = owned_home_path(homes_dir, account_id)
                home.mkdir(parents=True, exist_ok=True, mode=0o700)
                try:
                    os.chmod(home, 0o700)
                except OSError:
                    pass
                validate_owned_home(homes_dir, home)
                write_metadata(
                    home,
                    {
                        "id": account_id,
                        "title": item["title"],
                        "order": next_order,
                        "created": int(time.time()),
                    },
                    root=homes_dir,
                )
                next_order += 1
        for _account, home in removals:
            shutil.rmtree(home, ignore_errors=True)
        result[:] = layout_accounts(load_accounts(homes_dir), provider_title)
        return result


def save_accounts(
    homes_dir: Path,
    provider_title: str,
    accounts: list[dict],
    *,
    legacy_path: Path | None = None,
    legacy_parser=None,
    provider: str = "",
    expected: object = None,
) -> None:
    """Replace the saved account list in one locked update.

    Entries carrying a pasted ``key`` are refused; migrate or delete them and
    start the CLI sign-in instead.  Existing accounts are matched by ``index``
    (or ``workspaceId``/``id``) so their directories survive.
    """
    if legacy_path is not None and legacy_parser is not None:
        migrate_legacy_accounts(homes_dir, legacy_path, provider, legacy_parser)
    ensure_homes_dir(homes_dir)
    if not isinstance(accounts, list):
        raise ValueError("accounts must be a list")
    with file_lock(homes_dir / LOCK_NAME):
        current = load_accounts(homes_dir)
        _check_expected(current, expected, provider_title)
        by_index = {account["index"]: account for account in current}
        by_id = {account["id"]: account for account in current}
        seen_refs: set[str] = set()
        titles_seen: set[str] = set()
        planned: list[tuple[dict | None, str, dict]] = []
        for position, entry in enumerate(accounts, 1):
            if not isinstance(entry, dict):
                raise ValueError("each account must be an object")
            label = f"account {entry.get('index') or position}"
            if any(key in entry for key in ("key", "token", "session_key", "access_token", "refresh_token")):
                raise ValueError(
                    f"{label}: pasted credentials are not supported; sign in with the CLI"
                )
            try:
                title = check_title(entry.get("title", ""))
            except ValueError as error:
                raise ValueError(f"{label}: {error}") from error
            existing = None
            if "index" in entry:
                index = entry["index"]
                if isinstance(index, bool) or not isinstance(index, int) or index not in by_index:
                    raise ValueError(f"unknown account index: {index!r}")
                existing = by_index[index]
            elif entry.get("id") or entry.get("workspaceId"):
                wanted = str(entry.get("id") or entry.get("workspaceId"))
                existing = by_id.get(wanted)
                if existing is None and not valid_account_id(wanted):
                    raise ValueError(f"{label}: invalid account id")
            if existing is not None:
                ref = existing["id"]
                if ref in seen_refs:
                    raise ValueError(f"{label}: account is listed twice")
                seen_refs.add(ref)
                planned.append((existing, title, {}))
            else:
                wanted = entry.get("id", entry.get("workspaceId", ""))
                new_id = str(wanted) if wanted else new_account_id(
                    {account["id"] for account in current}
                    | {str(item[2].get("id") or "") for item in planned}
                )
                if not valid_account_id(new_id):
                    raise ValueError(f"{label}: invalid account id")
                if new_id in seen_refs:
                    raise ValueError(f"{label}: account is listed twice")
                seen_refs.add(new_id)
                planned.append((None, title, {"id": new_id}))
            if title:
                if title in titles_seen:
                    raise ValueError("account titles must be unique")
                titles_seen.add(title)
        if len(planned) > MAX_ACCOUNTS and len(planned) > len(current):
            raise ValueError(f"at most {MAX_ACCOUNTS} accounts")
        prospective = [
            {"title": title or (existing or {}).get("title", ""), "index": position}
            for position, (existing, title, _extra) in enumerate(planned, 1)
        ]
        suggested = account_titles(prospective, provider_title)
        if len(set(suggested)) != len(suggested):
            raise ValueError("account titles must be unique")
        keep_ids = {existing["id"] for existing, _title, _extra in planned if existing} | {
            extra["id"] for existing, _title, extra in planned if not existing
        }
        next_order = _next_order(current)
        for existing, title, extra in planned:
            if existing is not None:
                home = Path(existing["home"])
                validate_owned_home(homes_dir, home)
                meta = read_metadata(home) or {"id": existing["id"]}
                meta.setdefault("id", existing["id"])
                if meta.get("order") is None:
                    meta["order"] = next_order
                    next_order += 1
                meta["title"] = title
                write_metadata(home, meta, root=homes_dir)
            else:
                account_id = extra["id"]
                home = owned_home_path(homes_dir, account_id)
                home.mkdir(parents=True, exist_ok=True, mode=0o700)
                try:
                    os.chmod(home, 0o700)
                except OSError:
                    pass
                validate_owned_home(homes_dir, home)
                write_metadata(
                    home,
                    {
                        "id": account_id,
                        "title": title,
                        "order": next_order,
                        "created": int(time.time()),
                    },
                    root=homes_dir,
                )
                next_order += 1
        for account in current:
            if account["id"] not in keep_ids:
                home = Path(account["home"])
                try:
                    resolved_home = home.resolve()
                    resolved_home.relative_to(homes_dir.resolve())
                except (OSError, ValueError):
                    continue
                if resolved_home != homes_dir.resolve():
                    shutil.rmtree(home, ignore_errors=True)


def path_is_within(path: Path, root: Path) -> bool:
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except (OSError, ValueError):
        return False
