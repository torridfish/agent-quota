"""Claude CLI config directories shared by the CLI and the GNOME settings server.

Each Claude account is one directory under
``~/.config/agent-quota/claude-homes/<id>/``.  The official CLI signs in with
``CLAUDE_CONFIG_DIR`` pointing at that directory and keeps the OAuth credential
in ``<dir>/.credentials.json``.  No pasted session keys or browser cookies are
stored here.

Legacy ``claude.conf`` files from releases before per-directory accounts stay
readable for migration: each saved entry becomes an empty directory named from
its old card id with ``reauth_required`` metadata, so the user's layout card
keeps its id while they re-authenticate with the CLI.  The old pasted keys are
never copied into the new directories.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path

import cli_accounts
from cli_accounts import (
    MAX_ACCOUNTS,
    account_ids as _account_ids,
    account_titles as _account_titles,
    layout_accounts as _layout_accounts,
)
from go_accounts import check_title, key_fingerprint


CLAUDE_CONFIG_PATH = Path("~/.config/agent-quota/claude.conf").expanduser()
CLAUDE_HOMES_DIR = Path("~/.config/agent-quota/claude-homes").expanduser()
# The user's own Claude CLI account.  It is read-only: credentials are never
# refreshed or written here.
AMBIENT_CLAUDE_DIR = Path("~/.claude").expanduser()
_DEFAULT_CLAUDE_CONFIG_PATH = CLAUDE_CONFIG_PATH
_DEFAULT_CLAUDE_HOMES_DIR = CLAUDE_HOMES_DIR
_DEFAULT_AMBIENT_CLAUDE_DIR = AMBIENT_CLAUDE_DIR


def config_path_default() -> Path:
    path = Path(CLAUDE_CONFIG_PATH)
    if path == _DEFAULT_CLAUDE_CONFIG_PATH:
        return Path.home() / ".config" / "agent-quota" / "claude.conf"
    return path


def homes_dir_default() -> Path:
    path = Path(CLAUDE_HOMES_DIR)
    if path == _DEFAULT_CLAUDE_HOMES_DIR:
        return Path.home() / ".config" / "agent-quota" / "claude-homes"
    return path


def ambient_dir_default() -> Path:
    path = Path(AMBIENT_CLAUDE_DIR)
    if path == _DEFAULT_AMBIENT_CLAUDE_DIR:
        return Path.home() / ".claude"
    return path

# Legacy claude.conf spellings, kept only for one-release migration parsing.
ACCOUNT_KEY_RE = re.compile(r"^CLAUDE_SESSION_KEY(?:_([1-9]\d*))?$")
ACCOUNT_TITLE_RE = re.compile(r"^CLAUDE_TITLE(?:_([1-9]\d*))?$")


def accounts_from_values(values: dict[str, str]) -> list[dict]:
    """Legacy claude.conf accounts, in index order (used for migration only)."""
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


def _resolve_paths(
    homes_dir: Path | None, legacy_conf: Path | None
) -> tuple[Path, Path]:
    if homes_dir is not None and str(homes_dir).endswith(".conf"):
        legacy_conf = Path(homes_dir)
        homes_dir = legacy_conf.parent / "claude-homes"
    if homes_dir is None:
        if legacy_conf is not None and str(legacy_conf).endswith(".conf"):
            homes_dir = Path(legacy_conf).parent / "claude-homes"
        else:
            homes_dir = homes_dir_default()
    homes_dir = Path(homes_dir)
    if legacy_conf is None:
        legacy_conf = homes_dir.parent / "claude.conf"
    return homes_dir, Path(legacy_conf)


def load_saved_accounts(
    homes_dir: Path | None = None, *, legacy_conf: Path | None = None
) -> list[dict]:
    """Accounts saved in claude-homes, migrating legacy claude.conf once."""
    homes_dir, legacy_conf = _resolve_paths(homes_dir, legacy_conf)
    cli_accounts.migrate_legacy_accounts(
        homes_dir, legacy_conf, "claude", accounts_from_values
    )
    return cli_accounts.load_accounts(homes_dir)


def account_titles(accounts: list[dict]) -> list[str]:
    """Display title per account: saved title, else first free ``Claude N``."""
    return _account_titles(accounts, "Claude")


def workspace_ids(accounts: list[dict]) -> list[str]:
    """Immutable layout card ids from each account directory.

    A single ambient user CLI account (``~/.claude``, read-only) keeps the
    historical bare workspace id so its existing layout card stays valid.
    """
    ids: list[str] = []
    seen: set[str] = set()
    for account in accounts:
        candidate = str(account.get("card_id") or account.get("id") or "")
        if not candidate and account.get("key"):
            candidate = key_fingerprint(str(account["key"]))
        if candidate and candidate in seen:
            counter = 2
            while f"{candidate}#{counter}" in seen:
                counter += 1
            candidate = f"{candidate}#{counter}"
        if candidate:
            seen.add(candidate)
        ids.append(candidate)
    return ids


def account_ids(accounts: list[dict]) -> list[str]:
    return workspace_ids(accounts)


def layout_accounts(accounts: list[dict]) -> list[dict]:
    """The public account list; keys and credentials are never included."""
    titles = account_titles(accounts)
    ids = workspace_ids(accounts)
    return [
        {"index": index, "title": title, "workspaceId": workspace_id}
        for index, (title, workspace_id) in enumerate(zip(titles, ids), 1)
    ]


def update_claude_accounts(
    entries: object,
    expected: object,
    config_path: Path | None = None,
    *,
    homes_dir: Path | None = None,
) -> list[dict]:
    """Merge page edits into claude-homes under one lock and return the layout list."""
    if not isinstance(entries, list):
        raise ValueError("accounts must be a list")
    if not isinstance(expected, list):
        raise ValueError("expected must be the account list the page rendered")
    homes, legacy_conf = _resolve_paths(homes_dir, config_path)
    result = cli_accounts.update_accounts(
        homes,
        "Claude",
        entries,
        expected,
        legacy_path=legacy_conf,
        legacy_parser=accounts_from_values,
        provider="claude",
    )
    return result


def save_claude_accounts(
    accounts: list[dict],
    config_path: Path | None = None,
    *,
    expected: object = None,
    homes_dir: Path | None = None,
) -> None:
    """Replace the saved account directories in one locked update."""
    homes, legacy_conf = _resolve_paths(homes_dir, config_path)
    cli_accounts.save_accounts(
        homes,
        "Claude",
        accounts,
        legacy_path=legacy_conf,
        legacy_parser=accounts_from_values,
        provider="claude",
        expected=expected,
    )


def create_claude_account(
    title: str = "",
    *,
    homes_dir: Path | None = None,
    account_id: str | None = None,
    legacy_conf: Path | None = None,
) -> dict:
    """Create one empty Claude CLI directory for a new sign-in."""
    homes, legacy = _resolve_paths(homes_dir, legacy_conf)
    cli_accounts.migrate_legacy_accounts(
        homes, legacy, "claude", accounts_from_values
    )
    cli_accounts.ensure_homes_dir(homes)
    with cli_accounts.file_lock(homes / cli_accounts.LOCK_NAME):
        current = cli_accounts.load_accounts(homes)
        if len(current) >= MAX_ACCOUNTS:
            raise ValueError(f"at most {MAX_ACCOUNTS} accounts")
        checked_title = check_title(title)
        if checked_title and checked_title in account_titles(current):
            raise ValueError("account titles must be unique")
        if account_id:
            if not cli_accounts.valid_account_id(account_id):
                raise ValueError("invalid account id")
            if any(account["id"] == account_id for account in current):
                raise ValueError("this account id is already used")
            new_id = account_id
        else:
            new_id = cli_accounts.new_account_id({account["id"] for account in current})
        home = cli_accounts.owned_home_path(homes, new_id)
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
        cli_accounts.validate_owned_home(homes, home)
        cli_accounts.write_metadata(
            home,
            {
                "id": new_id,
                "title": checked_title,
                "order": cli_accounts._next_order(current),
                "created": int(time.time()),
            },
            root=homes,
        )
    return {
        "id": new_id,
        "home": str(home),
        "path": str(home),
        "title": checked_title,
    }


def _safe_credentials_path(home: Path | str) -> Path:
    home_path = Path(home)
    if not str(home_path) or str(home_path) == ".":
        raise ValueError("Claude account has no config directory")
    if home_path.is_symlink():
        raise ValueError("Claude account directory is a symbolic link")
    ambient = ambient_dir_default()
    try:
        resolved_home = home_path.resolve()
        ambient_resolved = ambient.resolve()
    except OSError:
        raise ValueError("Claude account directory could not be resolved") from None
    path = home_path / ".credentials.json"
    if path.is_symlink():
        raise ValueError("Claude credential file is a symbolic link")
    try:
        resolved_path = path.resolve()
    except OSError:
        raise ValueError("Claude credential file could not be resolved") from None
    if resolved_path.parent != resolved_home or resolved_path.name != ".credentials.json":
        raise ValueError("Claude credential file escapes its account directory")
    if resolved_home != ambient_resolved:
        ambient_cred = ambient / ".credentials.json"
        try:
            ambient_resolved_cred = ambient_cred.resolve()
        except OSError:
            ambient_resolved_cred = ambient_cred
        if resolved_path == ambient_resolved_cred:
            raise ValueError("Claude credential file points to the user's own sign-in")
        if ambient_resolved in resolved_home.parents:
            raise ValueError("Claude account directory is inside the user's own sign-in")
        if ambient_cred.exists() and path.exists():
            try:
                if os.path.samefile(path, ambient_cred):
                    raise ValueError("Claude credential file is the user's own sign-in")
            except OSError:
                pass
    return path


def read_credentials(home: Path | str) -> dict:
    """Read ``<home>/.credentials.json`` without writing anything.

    Returns the parsed ``claudeAiOauth`` mapping plus the credential-file
    digest used for cache identity.  Raises ValueError with controlled text
    when the file is missing or malformed; no credential material is placed in
    the error.
    """
    path = _safe_credentials_path(home)
    try:
        raw_bytes = path.read_bytes()
    except FileNotFoundError:
        raise ValueError("Claude CLI is not signed in for this directory") from None
    except OSError:
        raise ValueError("Claude credential file could not be read") from None
    digest = hashlib.sha256(raw_bytes).hexdigest()[:16]
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ValueError("Claude credential file is invalid JSON") from None
    oauth = data.get("claudeAiOauth") if isinstance(data, dict) else None
    if not isinstance(oauth, dict):
        raise ValueError("Claude credential file has no Claude OAuth sign-in")
    result = dict(oauth)
    result["_digest"] = digest
    return result
