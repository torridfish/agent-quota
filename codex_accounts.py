"""Codex CLI config directories shared by the CLI and the GNOME settings server.

Each account is one directory under
``~/.config/agent-quota/codex-homes/<id>/`` used as ``CODEX_HOME``.  The
official ``codex login`` writes ``<dir>/auth.json`` there.  This module reads
that file without copying credentials elsewhere, keeps only an immutable id,
title and migration state in ``account.json``, and safely refreshes OAuth
tokens for owned directories under the shared credential-file lock.

Legacy ``codex.conf`` accounts stay readable for one release: on first run each
becomes an empty directory named from its old card id with ``reauth_required``
metadata.  Pasted tokens are never copied or accepted.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cli_accounts
import toml_edit
from cli_accounts import MAX_ACCOUNTS, account_ids as _account_ids, account_titles as _account_titles
from go_accounts import check_title, key_fingerprint
from toml_edit import atomic_write_text, file_lock, lock_dir


CODEX_CONFIG_PATH = Path("~/.config/agent-quota/codex.conf").expanduser()
CODEX_HOMES_DIR = Path("~/.config/agent-quota/codex-homes").expanduser()
# The user's own Codex CLI account.  It is read-only: credentials are never
# refreshed or written here.
AMBIENT_CODEX_DIR = Path("~/.codex").expanduser()
_DEFAULT_CODEX_CONFIG_PATH = CODEX_CONFIG_PATH
_DEFAULT_CODEX_HOMES_DIR = CODEX_HOMES_DIR
_DEFAULT_AMBIENT_CODEX_DIR = AMBIENT_CODEX_DIR


def config_path_default() -> Path:
    path = Path(CODEX_CONFIG_PATH)
    if path == _DEFAULT_CODEX_CONFIG_PATH:
        return Path.home() / ".config" / "agent-quota" / "codex.conf"
    return path


def homes_dir_default() -> Path:
    path = Path(CODEX_HOMES_DIR)
    if path == _DEFAULT_CODEX_HOMES_DIR:
        return Path.home() / ".config" / "agent-quota" / "codex-homes"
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
    override = os.environ.get("CODEX_HOME", "").strip()
    if override:
        candidate = Path(override).expanduser()
        if not _within_owned_homes(candidate):
            return candidate
    path = Path(AMBIENT_CODEX_DIR)
    if path == _DEFAULT_AMBIENT_CODEX_DIR:
        return Path.home() / ".codex"
    return path

OAUTH_TOKEN_URL = os.environ.get(
    "CODEX_REFRESH_TOKEN_URL_OVERRIDE", "https://auth.openai.com/oauth/token"
)
OAUTH_CLIENT_ID = os.environ.get(
    "CODEX_APP_SERVER_LOGIN_CLIENT_ID", "app_EMoamEEZ73f0CkXaXp7hrann"
)
# A refresh must finish before the caller's deadline: the OAuth exchange allows
# 15 s and the atomic write needs a little room.  The provider passes its
# absolute deadline; a refresh that cannot fit is deferred before the
# single-use refresh token is spent.
REFRESH_RESERVE_SECONDS = 16.0
# An abandoned cross-directory refresh reservation can be taken over after this
# age; an exchange can take up to 15 s plus a write margin.
REFRESH_GUARD_SECONDS = 30.0

# Legacy codex.conf spellings, kept only for one-release migration parsing.
ACCESS_TOKEN_RE = re.compile(r"^CODEX_ACCESS_TOKEN(?:_([1-9]\d*))?$")
REFRESH_TOKEN_RE = re.compile(r"^CODEX_REFRESH_TOKEN(?:_([1-9]\d*))?$")
ACCOUNT_ID_RE = re.compile(r"^CODEX_ACCOUNT_ID(?:_([1-9]\d*))?$")
ACCOUNT_TITLE_RE = re.compile(r"^CODEX_TITLE(?:_([1-9]\d*))?$")
STABLE_ID_RE = re.compile(r"^CODEX_ID(?:_([1-9]\d*))?$")
ACCOUNT_ID_PATTERN = cli_accounts.ACCOUNT_ID_PATTERN


class CodexAccountError(Exception):
    """A controlled, user-facing error safe to cache, print and log."""


class CodexRefreshDeferred(CodexAccountError):
    """The refresh was not started because the caller's deadline was too near."""


class CodexRefreshTransient(CodexAccountError):
    """The OAuth exchange failed transiently (408/429/5xx/transport)."""


class CodexRefreshRejected(CodexAccountError):
    """The OAuth exchange definitively rejected the refresh token."""


def accounts_from_values(values: dict[str, str]) -> list[dict]:
    """Legacy codex.conf accounts, in index order (used for migration only)."""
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


def _resolve_paths(
    homes_dir: Path | None, legacy_conf: Path | None
) -> tuple[Path, Path]:
    if homes_dir is not None and str(homes_dir).endswith(".conf"):
        legacy_conf = Path(homes_dir)
        homes_dir = legacy_conf.parent / "codex-homes"
    if homes_dir is None:
        if legacy_conf is not None and str(legacy_conf).endswith(".conf"):
            homes_dir = Path(legacy_conf).parent / "codex-homes"
        else:
            homes_dir = homes_dir_default()
    homes_dir = Path(homes_dir)
    if legacy_conf is None:
        legacy_conf = homes_dir.parent / "codex.conf"
    return homes_dir, Path(legacy_conf)


def load_saved_accounts(
    homes_dir: Path | None = None, *, legacy_conf: Path | None = None
) -> list[dict]:
    """Accounts saved in codex-homes, migrating legacy codex.conf once."""
    homes_dir, legacy_conf = _resolve_paths(homes_dir, legacy_conf)
    cli_accounts.migrate_legacy_accounts(
        homes_dir, legacy_conf, "codex", accounts_from_values
    )
    accounts = cli_accounts.load_accounts(homes_dir)
    remember_ambient_refresh_fingerprint(homes_dir)
    return accounts


def account_titles(accounts: list[dict]) -> list[str]:
    return _account_titles(accounts, "Codex")


def account_ids(accounts: list[dict]) -> list[str]:
    if len(accounts) == 1 and (
        accounts[0].get("ambient") or accounts[0].get("source") == "cli"
    ):
        return [""]
    ids: list[str] = []
    seen: set[str] = set()
    for account in accounts:
        candidate = str(account.get("card_id") or account.get("id") or "")
        if not candidate and (account.get("refresh_token") or account.get("key")):
            candidate = key_fingerprint(
                str(account.get("refresh_token") or account.get("key"))
            )
        if candidate and candidate in seen:
            counter = 2
            while f"{candidate}#{counter}" in seen:
                counter += 1
            candidate = f"{candidate}#{counter}"
        if candidate:
            seen.add(candidate)
        ids.append(candidate)
    return ids


def layout_accounts(accounts: list[dict]) -> list[dict]:
    titles = account_titles(accounts)
    return [
        {"index": index, "title": title, "workspaceId": workspace_id}
        for index, (title, workspace_id) in enumerate(zip(titles, account_ids(accounts)), 1)
    ]


def public_accounts(accounts: list[dict]) -> list[dict]:
    return layout_accounts(accounts)


def update_codex_accounts(
    entries: object,
    expected: object,
    config_path: Path | None = None,
    *,
    homes_dir: Path | None = None,
    before_remove=None,
) -> list[dict]:
    if not isinstance(entries, list):
        raise ValueError("accounts must be a list")
    if not isinstance(expected, list):
        raise ValueError("expected must be the account list the page rendered")
    homes, legacy_conf = _resolve_paths(homes_dir, config_path)
    result = cli_accounts.update_accounts(
        homes,
        "Codex",
        entries,
        expected,
        legacy_path=legacy_conf,
        legacy_parser=accounts_from_values,
        provider="codex",
        before_remove=before_remove,
    )
    clean_account_caches(homes)
    remember_ambient_refresh_fingerprint(homes)
    return result


def save_codex_accounts(
    accounts: list[dict],
    config_path: Path | None = None,
    *,
    expected: object = None,
    expected_credentials: object = None,
    homes_dir: Path | None = None,
) -> None:
    """Replace saved account directories in one locked update.

    ``expected_credentials`` is accepted for caller compatibility; directories
    hold credentials managed by the CLI and are never overwritten here.
    """
    homes, legacy_conf = _resolve_paths(homes_dir, config_path)
    cli_accounts.save_accounts(
        homes,
        "Codex",
        accounts,
        legacy_path=legacy_conf,
        legacy_parser=accounts_from_values,
        provider="codex",
        expected=expected,
    )
    clean_account_caches(homes)
    remember_ambient_refresh_fingerprint(homes)


def create_codex_account(
    title: str = "",
    *,
    homes_dir: Path | None = None,
    account_id: str | None = None,
    legacy_conf: Path | None = None,
) -> dict:
    homes, legacy = _resolve_paths(homes_dir, legacy_conf)
    cli_accounts.migrate_legacy_accounts(
        homes, legacy, "codex", accounts_from_values
    )
    cli_accounts.ensure_homes_dir(homes)
    with file_lock(homes / cli_accounts.LOCK_NAME):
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
    return {"id": new_id, "home": str(home), "path": str(home), "title": checked_title}


def _jwt_payload(token: str) -> dict:
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return {}
        segment = parts[1]
        segment += "=" * (-len(segment) % 4)
        raw = base64.urlsafe_b64decode(segment.encode("ascii"))
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _account_id_from_jwt(*tokens: str) -> str:
    for token in tokens:
        if not token:
            continue
        payload = _jwt_payload(token)
        candidates = [
            payload.get("chatgpt_account_id"),
            (payload.get("https://api.openai.com/auth") or {}).get("chatgpt_account_id")
            if isinstance(payload.get("https://api.openai.com/auth"), dict)
            else None,
        ]
        organizations = payload.get("organizations")
        if isinstance(organizations, list):
            for item in organizations:
                if isinstance(item, dict) and item.get("id"):
                    candidates.append(item.get("id"))
        for value in candidates:
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def _jwt_expiration_ms(token: str) -> int | None:
    payload = _jwt_payload(token)
    exp = payload.get("exp")
    if isinstance(exp, bool) or not isinstance(exp, (int, float)):
        return None
    return int(exp * 1000)


def account_cache_name(account: dict, title: str, workspace_id: str) -> str:
    material = json.dumps(
        [
            "codex",
            str(workspace_id or ""),
            str(title or ""),
            str(account.get("home") or account.get("path") or ""),
        ],
        separators=(",", ":"),
    ).encode("utf-8")
    return "codex-home-" + hashlib.sha256(material).hexdigest()[:24]


def ambient_cache_name() -> str:
    """Cache name used by the ambient-only Codex card."""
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
        account, account_titles([account])[0], account_ids([account])[0]
    )


def clean_account_caches(homes_dir: Path | None = None) -> None:
    """Delete Codex account cache files that no saved account owns."""
    try:
        import common
    except Exception:
        return
    homes = Path(homes_dir) if homes_dir is not None else homes_dir_default()
    accounts = cli_accounts.load_accounts(homes)
    titles = account_titles(accounts)
    ids = account_ids(accounts)
    keep = {
        account_cache_name(account, title, workspace_id)
        for account, title, workspace_id in zip(accounts, titles, ids)
    }
    keep.add(ambient_cache_name())
    cache_dir = Path(common.CACHE_DIR)
    try:
        for pattern in ("codex-home-*.json", "codex-home-*.updating"):
            for path in cache_dir.glob(pattern):
                name = path.name
                stem = name[: -len(".updating")] if name.endswith(".updating") else path.stem
                if stem not in keep:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
    except OSError:
        pass


def is_ambient_home(home: Path | str) -> bool:
    """Whether a directory is the user's own read-only ``~/.codex``."""
    if _within_owned_homes(home):
        return False
    try:
        return Path(home).resolve() == ambient_dir_default().resolve()
    except OSError:
        return str(home) == str(ambient_dir_default())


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


def remember_ambient_refresh_fingerprint(homes_dir: Path | None = None) -> None:
    """Remember the current ambient refresh-token fingerprint on owned accounts."""
    homes = Path(homes_dir) if homes_dir is not None else homes_dir_default()
    try:
        ambient = read_auth_json(ambient_dir_default())
    except ValueError:
        return
    refresh = str(ambient.get("refresh_token") or "")
    if not refresh:
        return
    fingerprint = key_fingerprint(refresh)
    try:
        with file_lock(homes / cli_accounts.LOCK_NAME):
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
                metadata["ambient_refresh_fingerprints"] = fingerprints + [fingerprint]
                cli_accounts.write_metadata(home, metadata, root=homes)
    except (OSError, ValueError):
        return


def _safe_auth_path(home: Path | str) -> Path:
    home_path = Path(home)
    if not str(home_path) or str(home_path) == ".":
        raise ValueError("Codex account has no config directory")
    if _requests_ambient_path(home_path):
        try:
            return (home_path / "auth.json").resolve()
        except (OSError, RuntimeError):
            raise ValueError("Codex auth.json could not be resolved") from None
    if home_path.is_symlink():
        raise ValueError("Codex account directory is a symbolic link")
    ambient = ambient_dir_default()
    try:
        resolved_home = home_path.resolve()
        ambient_resolved = ambient.resolve()
    except OSError:
        raise ValueError("Codex account directory could not be resolved") from None
    path = home_path / "auth.json"
    if path.is_symlink():
        raise ValueError("Codex auth.json is a symbolic link")
    try:
        resolved_path = path.resolve()
    except OSError:
        raise ValueError("Codex auth.json could not be resolved") from None
    if resolved_path.parent != resolved_home or resolved_path.name != "auth.json":
        raise ValueError("Codex auth.json escapes its account directory")
    if resolved_home != ambient_resolved:
        ambient_cred = ambient / "auth.json"
        try:
            ambient_resolved_cred = ambient_cred.resolve()
        except OSError:
            ambient_resolved_cred = ambient_cred
        if resolved_path == ambient_resolved_cred:
            raise ValueError("Codex auth.json points to the user's own sign-in")
        if ambient_resolved in resolved_home.parents:
            raise ValueError("Codex account directory is inside the user's own sign-in")
        if ambient_cred.exists() and path.exists():
            try:
                if os.path.samefile(path, ambient_cred):
                    raise ValueError("Codex auth.json is the user's own sign-in")
            except OSError:
                pass
    return path


def _reservations_dir() -> Path:
    directory = toml_edit.lock_dir().parent / "refresh-reservations"
    if directory.is_symlink():
        raise CodexAccountError("the Codex refresh reservation directory is a symbolic link")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    return directory


def _reservation_path(refresh_token: str) -> Path:
    return _reservations_dir() / f"{key_fingerprint(refresh_token)}.json"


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
            raise CodexAccountError("the Codex refresh reservation is a symbolic link")
        if path.exists():
            if _reservation_active(path):
                raise CodexRefreshDeferred(
                    "Codex token refresh is already in progress for this token"
                )
            try:
                path.unlink()
            except OSError:
                raise CodexAccountError(
                    "the Codex refresh reservation could not be cleared"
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
            raise CodexAccountError(
                "the Codex refresh reservation could not be saved"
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


def read_auth_json(home: Path | str) -> dict:
    """Read ``<home>/auth.json`` and classify its credential mode.

    Returns a dict with ``mode`` (``oauth``, ``api_key``, ``pat`` or
    ``unknown``), OAuth fields when present, the JWT expiration and a short
    digest of the file used for cache identity.  Every error message is
    controlled and never contains credential material.
    """
    path = _safe_auth_path(home)
    try:
        raw_bytes = path.read_bytes()
    except FileNotFoundError:
        raise ValueError("Codex CLI is not signed in for this directory") from None
    except OSError:
        raise ValueError("Codex auth.json could not be read") from None
    digest = hashlib.sha256(raw_bytes).hexdigest()[:16]
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ValueError("Codex auth.json is invalid JSON") from None
    if not isinstance(data, dict):
        raise ValueError("Codex auth.json is invalid")

    tokens = data.get("tokens")
    if isinstance(tokens, dict):
        access = tokens.get("access_token") or tokens.get("accessToken")
        refresh = tokens.get("refresh_token") or tokens.get("refreshToken")
        id_token = tokens.get("id_token") or tokens.get("idToken")
        access = access.strip() if isinstance(access, str) and access.strip() else ""
        refresh = refresh.strip() if isinstance(refresh, str) and refresh.strip() else ""
        id_token = id_token.strip() if isinstance(id_token, str) and id_token.strip() else ""
        if access:
            raw_account_id = tokens.get("account_id") or tokens.get("accountId") or ""
            account_id = (
                raw_account_id.strip() if isinstance(raw_account_id, str) else ""
            ) or _account_id_from_jwt(id_token, access)
            expires_at = _jwt_expiration_ms(access)
            if expires_at is None:
                last_refresh = data.get("last_refresh")
                if isinstance(last_refresh, str) and last_refresh.strip():
                    try:
                        stamp = datetime.fromisoformat(
                            last_refresh.strip().replace("Z", "+00:00")
                        )
                        if stamp.tzinfo is None:
                            stamp = stamp.replace(tzinfo=timezone.utc)
                        if datetime.now(timezone.utc) - stamp > timedelta(days=8):
                            expires_at = 1
                    except ValueError:
                        pass
            return {
                "mode": "oauth",
                "access_token": access,
                "refresh_token": refresh,
                "id_token": id_token,
                "account_id": account_id,
                "expires_at": expires_at,
                "digest": digest,
                "path": str(path),
            }

    api_key = data.get("OPENAI_API_KEY")
    if isinstance(api_key, str) and api_key.strip():
        return {
            "mode": "api_key",
            "access_token": "",
            "refresh_token": "",
            "id_token": "",
            "account_id": "",
            "expires_at": None,
            "digest": digest,
            "path": str(path),
        }
    pat = data.get("personal_access_token") or data.get("personalAccessToken")
    if isinstance(pat, str) and pat.strip():
        return {
            "mode": "pat",
            "access_token": "",
            "refresh_token": "",
            "id_token": "",
            "account_id": "",
            "expires_at": None,
            "digest": digest,
            "path": str(path),
        }
    if isinstance(tokens, dict):
        raise ValueError("Codex auth.json contains no OAuth access token")
    return {
        "mode": "unknown",
        "access_token": "",
        "refresh_token": "",
        "id_token": "",
        "account_id": "",
        "expires_at": None,
        "digest": digest,
        "path": str(path),
    }


def _write_auth_json_locked(path: Path, data: dict) -> None:
    payload = json.dumps(data, indent=2, sort_keys=True) + "\n"
    atomic_write_text(path, payload, 0o600)


def _identity_snapshot(home: Path, account: dict) -> tuple[str, str] | None:
    """The present immutable id and card id, or None when unsafe/missing."""
    try:
        _safe_auth_path(home)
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


def _identity_still_valid(home: Path, account: dict) -> bool:
    """Whether the owned directory still names the account being refreshed."""
    return _identity_snapshot(home, account) is not None


def refresh_saved_account(
    account: dict,
    exchange,
    config_path: Path | None = None,
    *,
    deadline: float | None = None,
    ambiguous_ids: set[str] | None = None,
) -> dict | None:
    """Refresh one owned Codex directory's OAuth token under shared locks.

    The network exchange runs only after a token-fingerprint reservation is
    written under a separate cross-directory lock, so two directories holding
    the same single-use refresh token cannot exchange it at the same time.  A
    second caller defers while that reservation is active, and an abandoned
    reservation can be reclaimed after ``REFRESH_GUARD_SECONDS`` or when its
    process is gone.  The rotation is persisted only when the immutable account
    id and the auth.json bytes still match the snapshot that started it.
    """
    del ambiguous_ids
    home = Path(account.get("home") or account.get("path") or "")
    if not str(account.get("home") or account.get("path") or "") and config_path is not None:
        candidate = Path(config_path)
        home = candidate if candidate.is_dir() else candidate.parent
        if home.name == "codex-homes" and account.get("id"):
            home = home / str(account["id"])
    try:
        path = _safe_auth_path(home)
    except ValueError as error:
        raise CodexAccountError(str(error)) from None
    if account.get("read_only") or account.get("ambient") or is_ambient_home(home):
        raise CodexAccountError(
            "the user's own Codex sign-in is read-only; sign in again with the CLI"
        )
    expected_identity = _identity_snapshot(home, account)
    if expected_identity is None:
        return None
    result: dict = {"account": None}

    def read_snapshot() -> tuple[bytes, dict] | None:
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return None
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            return None
        return raw, data

    try:
        with file_lock(path):
            try:
                snapshot = read_snapshot()
            except (OSError, ValueError, UnicodeDecodeError):
                raise CodexAccountError(
                    "the Codex auth.json could not be read for refresh"
                ) from None
            if snapshot is None:
                return None
            raw_bytes, data = snapshot
            current = read_auth_json(home)
            if current.get("mode") != "oauth":
                raise CodexAccountError(
                    "Codex auth.json is not a ChatGPT OAuth sign-in"
                )
            requested_access = str(account.get("access_token") or account.get("key") or "")
            requested_refresh = str(account.get("refresh_token") or "")
            if requested_refresh and current["refresh_token"] != requested_refresh:
                result["account"] = current
                return result["account"]
            if requested_access and current["access_token"] != requested_access and not requested_refresh:
                result["account"] = current
                return result["account"]
            refresh_token = current["refresh_token"]
            if not refresh_token:
                raise CodexAccountError(
                    "Codex auth.json has no refresh token; sign in again with the CLI"
                )
            try:
                ambient_auth = read_auth_json(ambient_dir_default())
            except ValueError:
                ambient_auth = {}
                ambient_refresh = ""
            else:
                ambient_refresh = str(ambient_auth.get("refresh_token") or "")
            metadata = cli_accounts.read_metadata(home)
            known_ambient_fingerprints = metadata.get("ambient_refresh_fingerprints")
            if not isinstance(known_ambient_fingerprints, list):
                known_ambient_fingerprints = []
            ambient_account_id = str(ambient_auth.get("account_id") or "")
            owned_account_id = str(current.get("account_id") or "")
            same_ambient_account = bool(
                ambient_account_id and owned_account_id
                and ambient_account_id == owned_account_id
            )
            if (
                (ambient_refresh and refresh_token == ambient_refresh)
                or key_fingerprint(refresh_token) in known_ambient_fingerprints
                or same_ambient_account
            ):
                raise CodexAccountError(
                    "Codex refresh token matches the ambient CLI sign-in; "
                    "sign in separately in this directory"
                )
            if deadline is not None and deadline - time.monotonic() < REFRESH_RESERVE_SECONDS:
                raise CodexRefreshDeferred(
                    "Codex account refresh was deferred because the fetch deadline was reached"
                )
            reservation_path, reservation_owner = _acquire_reservation(refresh_token)
            try:
                try:
                    exchanged = exchange(refresh_token)
                    if isinstance(exchanged, (tuple, list)) and len(exchanged) == 2:
                        new_access, new_refresh = exchanged
                        new_id_token = ""
                    else:
                        new_access, new_refresh, new_id_token = exchanged
                except CodexAccountError:
                    raise
                except Exception:
                    raise CodexAccountError("Codex token refresh failed") from None
                if not isinstance(new_access, str) or not new_access.strip():
                    raise CodexAccountError("Codex token refresh returned no access token")
                new_access = new_access.strip()
                new_refresh_value = (
                    new_refresh.strip()
                    if isinstance(new_refresh, str) and new_refresh.strip()
                    else refresh_token
                )
                new_id_token_value = (
                    new_id_token.strip()
                    if isinstance(new_id_token, str) and new_id_token.strip()
                    else str(current.get("id_token") or "")
                )
                if _identity_snapshot(Path(home), account) != expected_identity:
                    return None
                # CAS: an external CLI may rewrite auth.json without our lock.
                try:
                    if path.read_bytes() != raw_bytes:
                        try:
                            latest = read_auth_json(home)
                        except ValueError:
                            latest = current
                        result["account"] = latest
                        return latest
                except OSError:
                    return None
                tokens = data.get("tokens")
                if not isinstance(tokens, dict):
                    tokens = {}
                key_name = "access_token" if "access_token" in tokens else "accessToken"
                refresh_key = (
                    "refresh_token" if "refresh_token" in tokens else "refreshToken"
                )
                tokens[key_name] = new_access
                tokens[refresh_key] = new_refresh_value
                if new_id_token_value:
                    if "id_token" in tokens or "idToken" not in tokens:
                        tokens["id_token"] = new_id_token_value
                    if "idToken" in tokens:
                        tokens["idToken"] = new_id_token_value
                data["tokens"] = tokens
                data["last_refresh"] = datetime.now(timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                )
                _write_auth_json_locked(path, data)
                updated = read_auth_json(home)
                result["account"] = updated
            finally:
                _release_reservation(reservation_path, reservation_owner)
    except CodexAccountError:
        raise
    except (OSError, ValueError):
        raise CodexAccountError(
            "the Codex credential file could not be updated after the refresh"
        ) from None
    return result["account"]
