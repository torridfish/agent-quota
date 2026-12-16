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
import math
import os
import re
import secrets
import time
from pathlib import Path

import cli_accounts
import toml_edit
from cli_accounts import (
    MAX_ACCOUNTS,
    account_ids as _account_ids,
    account_titles as _account_titles,
    layout_accounts as _layout_accounts,
)
from go_accounts import check_title, key_fingerprint
from toml_edit import atomic_write_text, file_lock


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


def _within_owned_homes(path: Path | str) -> bool:
    try:
        candidate = Path(path).expanduser()
        homes = homes_dir_default()
        resolved = candidate.resolve()
        root = homes.resolve()
        if resolved == root or root in resolved.parents:
            return True
    except (OSError, RuntimeError):
        pass
    try:
        candidate_abs = Path(os.path.abspath(str(Path(path).expanduser())))
        homes_abs = Path(os.path.abspath(str(homes_dir_default())))
        return candidate_abs == homes_abs or homes_abs in candidate_abs.parents
    except OSError:
        return False


def ambient_dir_default() -> Path:
    override = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if override:
        candidate = Path(override).expanduser()
        if not _within_owned_homes(candidate):
            return candidate
    path = Path(AMBIENT_CLAUDE_DIR)
    if path == _DEFAULT_AMBIENT_CLAUDE_DIR:
        return Path.home() / ".claude"
    return path

REFRESH_RESERVE_SECONDS = 16.0
REFRESH_GUARD_SECONDS = 30.0


class ClaudeAccountError(Exception):
    """A controlled, user-facing Claude credential error."""


class ClaudeRefreshDeferred(ClaudeAccountError):
    """The refresh was not started because the deadline was too near or busy."""


class ClaudeRefreshTransient(ClaudeAccountError):
    """The OAuth exchange failed transiently."""


class ClaudeRefreshRejected(ClaudeAccountError):
    """The OAuth exchange definitively rejected the refresh token."""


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
    accounts = cli_accounts.load_accounts(homes_dir)
    remember_ambient_refresh_fingerprint(homes_dir)
    return accounts


def account_titles(accounts: list[dict]) -> list[str]:
    """Display title per account: saved title, else first free ``Claude N``."""
    return _account_titles(accounts, "Claude")


def workspace_ids(accounts: list[dict]) -> list[str]:
    """Immutable layout card ids from each account directory.

    A single ambient user CLI account (``~/.claude``, read-only) maps to the
    empty workspace id, which is the historical bare provider card id.
    """
    if len(accounts) == 1 and (
        accounts[0].get("ambient") or accounts[0].get("source") == "cli"
    ):
        return [""]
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
    before_remove=None,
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
        before_remove=before_remove,
    )
    clean_account_caches(homes)
    remember_ambient_refresh_fingerprint(homes)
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
    clean_account_caches(homes)
    remember_ambient_refresh_fingerprint(homes)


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
    remember_ambient_refresh_fingerprint(homes)
    return {
        "id": new_id,
        "home": str(home),
        "path": str(home),
        "title": checked_title,
    }


def _requests_ambient_path(home_path: Path) -> bool:
    # Owned homes must never take the ambient fast path, even if an
    # environment override or symlink alias points at one of them.
    if _within_owned_homes(home_path):
        return False
    ambient = ambient_dir_default()
    try:
        ambient_abs = Path(os.path.abspath(str(ambient)))
        home_abs = Path(os.path.abspath(str(home_path)))
    except OSError:
        return False
    if home_abs == ambient_abs:
        return True
    try:
        resolved_home = home_path.resolve()
        resolved_ambient = ambient.resolve()
    except OSError:
        return False
    if resolved_home != resolved_ambient or home_path.is_symlink():
        return False
    if _within_owned_homes(home_path):
        return False
    return True


def _profile_account_uuid(home: Path | str, *, ambient: bool = False) -> str:
    home_path = Path(home)
    candidates = [home_path / ".claude.json"]
    if ambient and not os.environ.get("CLAUDE_CONFIG_DIR", "").strip():
        candidates.insert(0, Path.home() / ".claude.json")
    elif ambient:
        candidates.append(Path.home() / ".claude.json")
    for profile_path in candidates:
        if profile_path.is_symlink():
            continue
        try:
            payload = json.loads(profile_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        account = payload.get("oauthAccount") if isinstance(payload, dict) else None
        identity = account.get("accountUuid") if isinstance(account, dict) else None
        if isinstance(identity, str) and identity.strip():
            return identity.strip()
    return ""


def remember_ambient_refresh_fingerprint(homes_dir: Path | None = None) -> None:
    """Remember the current ambient refresh-token fingerprint on owned accounts."""
    homes = Path(homes_dir) if homes_dir is not None else homes_dir_default()
    try:
        ambient = read_credentials(ambient_dir_default())
    except ValueError:
        return
    refresh = str(ambient.get("refreshToken") or "")
    if not refresh:
        return
    fingerprint = key_fingerprint(refresh)
    try:
        with cli_accounts.file_lock(homes / cli_accounts.LOCK_NAME):
            for account in cli_accounts.load_accounts(homes):
                home = Path(account["home"])
                metadata = cli_accounts.read_metadata(home)
                values = metadata.get("ambient_refresh_fingerprints")
                fingerprints = [
                    value for value in values
                    if isinstance(value, str)
                ] if isinstance(values, list) else []
                if fingerprint in fingerprints:
                    continue
                fingerprints = fingerprints + [fingerprint]
                metadata["ambient_refresh_fingerprints"] = fingerprints
                cli_accounts.write_metadata(home, metadata, root=homes)
    except (OSError, ValueError):
        # Failure to record the fingerprint must not block normal account edits.
        return


def _safe_credentials_path(home: Path | str) -> Path:
    home_path = Path(home)
    if not str(home_path) or str(home_path) == ".":
        raise ValueError("Claude account has no config directory")
    if _requests_ambient_path(home_path):
        try:
            return (home_path / ".credentials.json").resolve()
        except (OSError, RuntimeError):
            raise ValueError(
                "Claude credential file could not be resolved"
            ) from None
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


def account_cache_name(account: dict, title: str, workspace_id: str) -> str:
    material = json.dumps(
        [
            "claude",
            str(workspace_id or ""),
            str(title or ""),
            str(account.get("home") or account.get("path") or ""),
        ],
        separators=(",", ":"),
    ).encode("utf-8")
    return "claude-home-" + hashlib.sha256(material).hexdigest()[:24]


def ambient_cache_name() -> str:
    """Cache name used by the ambient-only Claude card."""
    ambient = ambient_dir_default()
    account = {
        "id": "cli",
        "card_id": "cli",
        "title": "",
        "home": str(ambient),
        "path": str(ambient),
        "source": "cli",
        "ambient": True,
    }
    return account_cache_name(
        account, account_titles([account])[0], workspace_ids([account])[0]
    )


def clean_account_caches(homes_dir: Path | None = None) -> None:
    """Delete Claude account cache files that no saved account owns."""
    try:
        import common
    except Exception:
        return
    homes = Path(homes_dir) if homes_dir is not None else homes_dir_default()
    accounts = cli_accounts.load_accounts(homes)
    titles = account_titles(accounts)
    ids = workspace_ids(accounts)
    keep = {
        account_cache_name(account, title, workspace_id)
        for account, title, workspace_id in zip(accounts, titles, ids)
    }
    keep.add(ambient_cache_name())
    cache_dir = Path(common.CACHE_DIR)
    try:
        for pattern in ("claude-home-*.json", "claude-home-*.updating"):
            for path in cache_dir.glob(pattern):
                name = path.name
                if name.endswith(".updating"):
                    stem = name[: -len(".updating")]
                else:
                    stem = path.stem
                if stem not in keep:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
    except OSError:
        pass


def is_ambient_home(home: Path | str) -> bool:
    if _within_owned_homes(home):
        return False
    try:
        return Path(home).resolve() == ambient_dir_default().resolve()
    except OSError:
        return str(home) == str(ambient_dir_default())


def _identity_snapshot(home: Path, account: dict) -> tuple[str, str] | None:
    try:
        _safe_credentials_path(home)
    except ValueError:
        return None
    meta = cli_accounts.read_metadata(home)
    if not meta:
        return None
    stored_id = str(meta.get("id") or "").strip()
    if not stored_id:
        return None
    stored_card = str(meta.get("card_id") or "").strip()
    claimed_id = str(account.get("id") or "").strip()
    if claimed_id and claimed_id != stored_id:
        return None
    claimed_card = str(account.get("card_id") or "").strip()
    if claimed_card and claimed_card != stored_card:
        return None
    return stored_id, stored_card


def _reservations_dir() -> Path:
    directory = toml_edit.lock_dir().parent / "refresh-reservations"
    if directory.is_symlink():
        raise ClaudeAccountError("the Claude refresh reservation directory is a symbolic link")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    return directory


def _reservation_path(refresh_token: str) -> Path:
    return _reservations_dir() / f"claude-{key_fingerprint(refresh_token)}.json"


def _pid_alive(pid: object) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _reservation_active(path: Path) -> bool:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    try:
        started = float(data.get("started", 0))
    except (TypeError, ValueError):
        return False
    if time.time() - started > REFRESH_GUARD_SECONDS:
        return False
    return _pid_alive(data.get("pid"))


def _acquire_reservation(refresh_token: str) -> tuple[Path, str]:
    path = _reservation_path(refresh_token)
    owner = secrets.token_hex(8)
    with file_lock(path):
        if path.is_symlink():
            raise ClaudeAccountError("the Claude refresh reservation is a symbolic link")
        if path.exists():
            if _reservation_active(path):
                raise ClaudeRefreshDeferred(
                    "Claude token refresh is already in progress for this token"
                )
            try:
                path.unlink()
            except OSError:
                raise ClaudeAccountError(
                    "the Claude refresh reservation could not be cleared"
                ) from None
        try:
            atomic_write_text(
                path,
                json.dumps(
                    {"pid": os.getpid(), "started": time.time(), "owner": owner},
                    sort_keys=True,
                )
                + "\n",
                0o600,
            )
        except OSError:
            raise ClaudeAccountError(
                "the Claude refresh reservation could not be saved"
            ) from None
    return path, owner


def _release_reservation(path: Path, owner: str) -> None:
    try:
        with file_lock(path):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeDecodeError):
                return
            if isinstance(data, dict) and data.get("owner") == owner:
                path.unlink(missing_ok=True)
    except Exception:
        pass


def refresh_saved_account(
    account: dict, exchange, *, deadline: float | None = None
) -> dict | None:
    """Refresh one owned Claude directory's OAuth credential safely.

    ``exchange(refresh_token)`` returns ``(access_token, refresh_token_or_blank,
    expires_in_seconds)``.  The exchange runs after a shared refresh-token
    reservation is acquired and while the credentials file lock is held, so
    two owner directories cannot spend one refresh token concurrently.  The
    rotated credential is written only when the immutable account metadata and
    the credential file bytes still match the snapshot that started it.
    """
    home = Path(account.get("home") or account.get("path") or "")
    try:
        path = _safe_credentials_path(home)
    except ValueError as error:
        raise ClaudeAccountError(str(error)) from None
    if account.get("read_only") or account.get("ambient") or is_ambient_home(home):
        raise ClaudeAccountError(
            "the user's own Claude sign-in is read-only; sign in again with the CLI"
        )
    expected_identity = _identity_snapshot(home, account)
    if expected_identity is None:
        return None
    result: dict = {"account": None}
    try:
        with file_lock(path):
            try:
                raw_bytes = path.read_bytes()
            except FileNotFoundError:
                return None
            except OSError:
                raise ClaudeAccountError(
                    "the Claude credential file could not be read for refresh"
                ) from None
            try:
                data = json.loads(raw_bytes.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise ClaudeAccountError(
                    "the Claude credential file is invalid JSON"
                ) from None
            if not isinstance(data, dict):
                raise ClaudeAccountError("the Claude credential file is invalid")
            current = read_credentials(home)
            requested_access = str(
                account.get("access_token") or account.get("accessToken") or ""
            )
            requested_refresh = str(
                account.get("refresh_token") or account.get("refreshToken") or ""
            )
            current_access = str(current.get("accessToken") or "")
            current_refresh = str(current.get("refreshToken") or "")
            if requested_refresh and current_refresh != requested_refresh:
                result["account"] = current
                return current
            if requested_access and current_access != requested_access and not requested_refresh:
                result["account"] = current
                return current
            if not current_refresh:
                raise ClaudeAccountError(
                    "Claude credential has no refresh token; sign in again with the CLI"
                )
            try:
                ambient_credential = read_credentials(ambient_dir_default())
            except ValueError:
                ambient_refresh = ""
            else:
                ambient_refresh = str(ambient_credential.get("refreshToken") or "")
            metadata = cli_accounts.read_metadata(home)
            known_ambient_fingerprints = metadata.get("ambient_refresh_fingerprints")
            if not isinstance(known_ambient_fingerprints, list):
                known_ambient_fingerprints = []
            ambient_uuid = _profile_account_uuid(ambient_dir_default(), ambient=True)
            owned_uuid = _profile_account_uuid(home)
            shared_ambient_identity = bool(ambient_uuid and owned_uuid and ambient_uuid == owned_uuid)
            if (
                (ambient_refresh and current_refresh == ambient_refresh)
                or key_fingerprint(current_refresh) in known_ambient_fingerprints
                or shared_ambient_identity
            ):
                raise ClaudeAccountError(
                    "Claude refresh token matches the ambient CLI sign-in; "
                    "sign in separately in this directory"
                )
            if deadline is not None and deadline - time.monotonic() < REFRESH_RESERVE_SECONDS:
                raise ClaudeRefreshDeferred(
                    "Claude account refresh was deferred because the fetch deadline was reached"
                )
            reservation_path, reservation_owner = _acquire_reservation(current_refresh)
            try:
                try:
                    exchanged = exchange(current_refresh)
                    if isinstance(exchanged, (tuple, list)) and len(exchanged) == 2:
                        new_access, new_refresh = exchanged
                        expires_in = 28800.0
                    else:
                        new_access, new_refresh, expires_in = exchanged
                except ClaudeAccountError:
                    raise
                except Exception:
                    raise ClaudeAccountError("Claude token refresh failed") from None
                if not isinstance(new_access, str) or not new_access.strip():
                    raise ClaudeAccountError(
                        "Claude token refresh returned no access token"
                    )
                new_access = new_access.strip()
                new_refresh_value = (
                    new_refresh.strip()
                    if isinstance(new_refresh, str) and new_refresh.strip()
                    else current_refresh
                )
                try:
                    lifetime = float(expires_in)
                    valid_lifetime = (
                        not isinstance(expires_in, bool)
                        and math.isfinite(lifetime)
                        and lifetime > 0
                    )
                except (TypeError, ValueError, OverflowError):
                    valid_lifetime = False
                    lifetime = 0.0
                # The refresh token may be single use. Once the server returns
                # rotated credentials, preserve them even if optional lifetime
                # metadata is malformed.
                if not valid_lifetime:
                    lifetime = 28800.0
                if _identity_snapshot(Path(home), account) != expected_identity:
                    return None
                try:
                    if path.read_bytes() != raw_bytes:
                        try:
                            latest = read_credentials(home)
                        except ValueError:
                            latest = current
                        result["account"] = latest
                        return latest
                except OSError:
                    return None
                oauth = data.get("claudeAiOauth")
                if not isinstance(oauth, dict):
                    raise ClaudeAccountError(
                        "the Claude credential file has no Claude OAuth sign-in"
                    )
                oauth = dict(oauth)
                oauth["accessToken"] = new_access
                oauth["refreshToken"] = new_refresh_value
                oauth["expiresAt"] = int(
                    time.time() * 1000 + lifetime * 1000
                )
                data["claudeAiOauth"] = oauth
                try:
                    atomic_write_text(
                        path,
                        json.dumps(data, indent=2) + "\n",
                        0o600,
                    )
                except OSError:
                    raise ClaudeAccountError(
                        "the Claude credential file could not be written after the refresh"
                    ) from None
                updated = read_credentials(home)
                result["account"] = updated
            finally:
                _release_reservation(reservation_path, reservation_owner)
    except ClaudeAccountError:
        raise
    except (OSError, ValueError):
        raise ClaudeAccountError(
            "the Claude credential file could not be updated after the refresh"
        ) from None
    return result["account"]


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
