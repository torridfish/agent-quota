#!/usr/bin/env python3
"""Local settings server for the Agent Quota GNOME extension.

The GNOME preferences window is only a launcher.  This process serves the
web-settings SPA on 127.0.0.1 and bridges it to the extension's GSettings
schema.  Secrets are write-only: the API can report whether a credential is
configured, but it never returns the value.

Settings are mirrored into the [gnome] table of the agent-quota config.toml
so they stay portable: user-facing preferences found there are validated and
pushed into GSettings when the server starts, and GSettings are written back
into the table on every save.  State the extension itself maintains (see
EXTENSION_OWNED_KEYS) is neither pushed from the file nor mirrored into it:
dconf is its only home (it holds account emails and workspace ids, which do not
belong in a world-readable file), and copies an older version left in the
table are removed on the next write.  The extension keeps reading GSettings.

Source of truth: config.toml for user-facing keys, dconf alone for
extension-owned ones.  Because the file wins at every server start, a dconf change to a
user-facing key made outside this server (e.g. ``gsettings set``) is reverted
by a stale file; each such revert is logged to stderr.
"""

from __future__ import annotations

import argparse
import atexit
import json
import math
import mimetypes
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import tomllib
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import SplitResult, parse_qs, parse_qsl, urlsplit

# toml_edit.py sits next to this file once installed, and at the repository
# root (one level up) when running from a checkout.
_HERE = Path(__file__).resolve().parent
for _candidate in (_HERE, _HERE.parent):
    if (_candidate / "toml_edit.py").is_file():
        if str(_candidate) not in sys.path:
            sys.path.insert(0, str(_candidate))
        break

from common import redact_secrets as _redact_shared_secrets  # noqa: E402
from toml_edit import (  # noqa: E402
    SecretFileUnreadable,
    atomic_write_text,
    check_label_value,
    check_secret_value,
    file_lock,
    find_secret_value,
    join_lines,
    load_secret_value,
    logical_entries,
    replace_tables,
    save_secret_value,
    save_secret_values,
    split_lines,
    toml_string,
    toml_value,
)
from cli_accounts import (  # noqa: E402
    valid_account_id as _valid_account_id,
    validate_owned_home as validate_owned_home,
)
from claude_accounts import (  # noqa: E402
    ambient_dir_default as claude_ambient_dir,
    create_claude_account,
    layout_accounts as layout_claude_accounts,
    load_saved_accounts as load_saved_claude_accounts,
    update_claude_accounts,
)
from gemini_accounts import (  # noqa: E402
    layout_accounts as layout_gemini_accounts,
    load_saved_accounts as load_saved_gemini_accounts,
    update_gemini_accounts,
)
from go_accounts import (  # noqa: E402
    layout_accounts,
    load_saved_accounts,
    update_go_accounts,
)
from codex_accounts import (  # noqa: E402
    ambient_dir_default as codex_ambient_dir,
    create_codex_account,
    layout_accounts as codex_layout_accounts,
    load_saved_accounts as load_codex_saved_accounts,
    update_codex_accounts,
)
from zen_workspaces import (  # noqa: E402
    load_saved_workspaces,
    update_zen_workspaces,
    update_zen_workspaces_report,
)

GIO_IMPORT_ERROR: Exception | None = None
try:
    import gi

    gi.require_version("Gio", "2.0")
    gi.require_version("GLib", "2.0")
    from gi.repository import Gio, GLib
except (ImportError, ValueError) as error:  # pragma: no cover - host dependent
    Gio = None
    GLib = None
    GIO_IMPORT_ERROR = error


SCHEMA_ID = "org.gnome.shell.extensions.agent-quota"
# Bumped whenever the HTTP API changes in a way the bundled page depends on, so
# that prefs.js (which reads this very line from the installed file) restarts a
# server that outlived a reinstall.  Bumped for the [display] threshold keys in
# state()'s settings, the topbarMetricOptions list the Appearance page uses, the
# shared /reset-display.js preview asset, the goAccounts state plus
# /api/go-accounts endpoint, and the goAccounts workspaceId plus the
# hidden-accounts setting, the geminiLabels state plus /api/gemini-labels,
# the per-card custom title in popup-layout, the pool-split layout and
# hidden-pools settings from #61, the Claude accounts endpoint from #63,
# the Codex accounts endpoint from #62, the zenWorkspaces state plus
# /api/zen-workspaces endpoint, the geminiAccounts state plus
# /api/gemini-accounts endpoint, and the per-account CLI config directories
# (claude-homes/codex-homes) plus the /api/cli-signin sign-in state/endpoint
# from #67.
# Merge sequence: main 11 -> #61:13 -> #63:14 -> #62:15 -> #64:none
# -> #65:16 -> #66:17 -> #67:18.
SERVER_VERSION = 18
CLI_CONFIG_NAME = "config.toml"
# Serialises every read-modify-write of config.toml, the credential files and
# the info file: ThreadingHTTPServer handles requests concurrently.
WRITE_LOCK = threading.RLock()
MAX_BODY_BYTES = 1024 * 1024
# Seconds a connection may sit idle (no request line, headers or body bytes).
REQUEST_TIMEOUT_SECONDS = 30.0
# Largest saved layout, serialised.  The cap on layout.providers (100 cards,
# a few hundred bytes each: id, gauge order, position) stays well below it.
MAX_LAYOUT_BYTES = 100 * 1024
MAX_LAYOUT_PROVIDERS = 100
# Largest saved grid coordinate.  layout-model.js packs cards into at most
# MAX_GRID_ROWS (1000) rows and assigns rows up to that, so a tall layout (many
# stacked Codex workspace cards) must be saveable; keep MAX_LAYOUT_ROW equal to
# MAX_GRID_ROWS there.  Columns are capped at 5 by validate_layout.
MAX_LAYOUT_ROW = 1000
MAX_LAYOUT_COL = 100
# Longest custom card label.  Keep equal to MAX_CARD_TITLE_LENGTH in
# layout-model.js, which normalizes the same value in the settings page and
# the popup before it ever reaches this check.
MAX_CARD_TITLE_LENGTH = 120
# GSettings keys the extension writes or migrates itself (detected gauges,
# detected workspaces, the selected workspace ids, layout JSON).  dconf is
# their only home: they are never pushed from config.toml (that would
# resurrect stale state and bypass validation) nor mirrored into it (they
# carry account emails and workspace ids, and the CLI does not read them).
# hidden-metrics is deliberately not here: it is user-facing and the file is
# meant to carry it, so it is pushed after a sanity check.
EXTENSION_OWNED_KEYS = frozenset({
    "popup-layout",
    "metric-options",
    "topbar-metric-options",
    "codex-workspace-options",
    "pool-options",
    "codex-workspaces",
    "hidden-accounts",
    "hidden-pools",
})
# [gnome] keys that earlier versions of the schema defined and the current one
# does not.  A config.toml that still carries them is not an error: they are
# dropped from the table the next time it is written, with no unknown-key
# warning.  warning-threshold and critical-threshold moved to the shared
# [display] table (the CLI reads it too); their old [gnome] copies are stale
# by definition and removed on the next write.
RETIRED_KEYS = frozenset({
    "circle-columns",
    "circle-header-spacing",
    "circle-provider-padding",
    "circle-text-position",
    "header-spacing",
    "meter-style",
    "metric-spacing",
    "popup-width",
    "provider-column-breaks",
    "provider-column-spacing",
    "provider-columns",
    "provider-layout",
    "provider-padding",
    "warning-threshold",
    "critical-threshold",
})
# Owned keys the page may still write (the user picks them); the rest are
# written by the extension or through /api/layout only.
USER_WRITABLE_OWNED_KEYS = frozenset({"codex-workspaces", "hidden-accounts", "hidden-pools"})
MAX_HIDDEN_METRICS = 256
MAX_HIDDEN_METRIC_LENGTH = 200
# Shared display severity thresholds. They are not GSettings keys: the
# [display] table of config.toml is their only home, so the CLI tables, the
# gauges and the top-bar icon all read (and the settings page writes) one set
# of numbers. The ranges mirror what the old schema ranges allowed.
DISPLAY_TABLE = "display"
DISPLAY_LIMITS = {"warning-threshold": (1, 99), "critical-threshold": (0, 98)}
DISPLAY_DEFAULTS = {"warning-threshold": 30, "critical-threshold": 10}
# Keys set_layout may batch next to the layout JSON, with their per-key bounds.
LAYOUT_INT_SETTINGS = {
    "layout-columns": (1, 5),
    "layout-gap": (0, 32),
    "layout-padding": (0, 24),
    "layout-gauge-spacing": (0, 32),
}
LAYOUT_PROVIDER_SETTINGS = frozenset({"provider-order", "providers", "override-providers"})
# String arrays that hold provider ids only (never layout card ids such as
# `codex:<workspace>`); the extension passes `providers` to `--only`.
PROVIDER_ID_LIST_SETTINGS = ("provider-order", "providers")
# String-array keys the page saves together with the layout so that layout,
# hidden gauges and selected workspaces are one all-or-nothing write.
LAYOUT_STRING_LIST_SETTINGS = frozenset(
    {"hidden-metrics", "codex-workspaces", "hidden-accounts", "hidden-pools"}
)
TOKEN_HEADER = "X-Agent-Quota-Token"
TOKEN_QUERY = "token"
# `token=<value>` anywhere in a log line (query string, quoted request line).
TOKEN_IN_TEXT = re.compile(rf"({TOKEN_QUERY}=)[^\s&\"']*", re.IGNORECASE)
MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".woff2": "font/woff2",
}
SECURITY_HEADERS = {
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "base-uri 'none'; "
        "form-action 'none'"
    ),
}


class SettingsError(RuntimeError):
    """A setting was applied in dconf but could not be written to config.toml.

    dconf is never rolled back: the setting is live, only the file mirror is
    stale.  The Handler reports it as HTTP 500 with ``code`` and
    ``persisted: false`` so the page can keep the new value and say why the
    file was not updated.  Subclasses that are not about that mirror set
    ``mirror_failed = False`` so the Handler does not make that claim.
    """

    code = "config_not_persisted"
    mirror_failed = True


class CredentialFileError(SettingsError):
    """A credential file exists but cannot be read, so nothing was written.

    Unrelated to dconf and config.toml: the Handler reports only the error and
    its code, never ``persisted`` or ``configError``.
    """

    code = "credential_unreadable"
    mirror_failed = False


class DisplayConfigError(SettingsError):
    """The [display] table of config.toml could not be written.

    Thresholds live in the file alone, so a failed write leaves nothing
    applied anywhere and there is no dconf side to roll back (other keys of a
    batch may already be live in dconf; the Handler's message covers that).
    """

    code = "config_not_persisted"
    mirror_failed = False


def ensure_private_dir(directory: Path) -> bool:
    """Create `directory` if it is missing; return whether this call created it.

    Only a directory created here is made 0700.  An existing directory is never
    chmodded: it may be a symlink into a dotfiles checkout, or owned by someone
    else, and its mode is the user's choice.  Missing parents are created with
    default modes.  A chmod failure is ignored (the directory was created
    0700 minus umask bits already) so it can never abort the write that follows.
    """
    try:
        os.mkdir(directory, 0o700)
    except FileExistsError:
        return False
    except FileNotFoundError:
        directory.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:  # lost a race with another creator
            return False
    if not directory.is_symlink():
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
    return True


def _short(value: object, limit: int = 80) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def check_hidden_metrics(value: object) -> None:
    """Sanity check for hidden-metrics (provider:label entries) from any source."""
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError("hidden-metrics expects a string array")
    if len(value) > MAX_HIDDEN_METRICS:
        raise ValueError(f"hidden-metrics has more than {MAX_HIDDEN_METRICS} entries")
    for item in value:
        if not item or len(item) > MAX_HIDDEN_METRIC_LENGTH:
            raise ValueError(
                f"hidden-metrics entries must be 1 to {MAX_HIDDEN_METRIC_LENGTH} characters"
            )


def parse_json_list(values: list[str]) -> list[object]:
    result = []
    for value in values:
        try:
            result.append(json.loads(value))
        except (TypeError, ValueError):
            continue
    return result


class SettingsBackend:
    """Small typed wrapper around Gio.Settings."""

    # The delayed Gio.Settings of the batch() in progress, if any.  Callers hold
    # WRITE_LOCK around a batch, so there is at most one.
    _pending: object | None = None

    def __init__(self, schema_dir: Path):
        if Gio is None or GLib is None:
            raise RuntimeError("python3-gi (PyGObject) is required for settings")
        source = Gio.SettingsSchemaSource.new_from_directory(
            str(schema_dir),
            Gio.SettingsSchemaSource.get_default(),
            False,
        )
        schema = source.lookup(SCHEMA_ID, False)
        if schema is None:
            raise RuntimeError(f"GSettings schema {SCHEMA_ID} was not found in {schema_dir}")
        self.schema = schema
        self.settings = Gio.Settings.new_full(schema, None, None)
        self.keys = set(schema.list_keys())

    def type_string(self, key: str) -> str:
        return self.schema.get_key(key).get_value_type().dup_string()

    def all(self) -> dict[str, object]:
        return {key: self.settings.get_value(key).unpack() for key in sorted(self.keys)}

    def get(self, key: str) -> object:
        return self.settings.get_value(key).unpack()

    def validate(self, key: str, value: object) -> object:
        """Return the GVariant for `value`, or raise ValueError.

        Checks the type and then the schema's range or choices, which
        Gio.Settings.set_value would otherwise only report as a False result.
        """
        if key not in self.keys:
            raise ValueError(f"unknown setting: {key}")
        expected = self.type_string(key)
        if expected == "b":
            if not isinstance(value, bool):
                raise ValueError(f"{key} expects a boolean")
        elif expected == "i":
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{key} expects an integer")
        elif expected == "s":
            if not isinstance(value, str):
                raise ValueError(f"{key} expects a string")
        elif expected == "as":
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ValueError(f"{key} expects a string array")
        else:  # pragma: no cover - schema currently only uses these types
            raise ValueError(f"unsupported GSettings type {expected} for {key}")
        try:
            variant = GLib.Variant(expected, value)
        except (OverflowError, TypeError) as error:
            raise ValueError(f"{key} is out of range") from error
        schema_key = self.schema.get_key(key)
        if not schema_key.range_check(variant):
            raise ValueError(f"{key} {self._allowed(schema_key)}")
        return variant

    @staticmethod
    def _allowed(schema_key: object) -> str:
        try:
            kind, payload = schema_key.get_range().unpack()
        except Exception:  # pragma: no cover - defensive
            return "is out of range or not an allowed value"
        if kind == "range":
            return f"must be between {payload[0]} and {payload[1]}"
        if kind == "enum":
            return "must be one of: " + ", ".join(str(item) for item in payload)
        return "is not an allowed value"

    def set(self, key: str, value: object) -> object:
        """Validate and write one key.

        Inside batch() the write is held back until the batch ends, and the
        value returned is the pending one.
        """
        target = self.settings if self._pending is None else self._pending
        variant = self.validate(key, value)
        if not target.set_value(key, variant):
            raise ValueError(f"{key} was rejected by GSettings (read-only or not an allowed value)")
        if target is self.settings:
            self.sync()
        return target.get_value(key).unpack()

    def sync(self) -> None:
        """Flush pending dconf writes (Gio.Settings.sync); never raises.

        dconf writes over D-Bus asynchronously, so a process that exits right
        after a save can drop the write unless it is flushed first.  Failing to
        flush must not turn a committed save into an error.
        """
        try:
            Gio.Settings.sync()
        except Exception as error:
            sys.stderr.write(f"dconf sync failed: {error}\n")

    @contextmanager
    def batch(self) -> Iterator[None]:
        """Make every set() inside the block one atomic GSettings change.

        The writes go to a throwaway Gio.Settings in delay mode.  On success
        apply() commits them together, so the extension sees one change
        notification, never an intermediate state; on any exception revert()
        discards them and the exception propagates, leaving nothing applied.
        A separate object is used because delay mode cannot be switched off
        again: delaying `self.settings` itself would hold back every later
        single-key set().  Readers of `self.settings` keep seeing the
        committed values until the block ends.
        """
        if self._pending is not None:
            raise RuntimeError("settings batches cannot be nested")
        delayed = Gio.Settings.new_full(self.schema, None, None)
        delayed.delay()
        self._pending = delayed
        try:
            yield
        except BaseException:
            delayed.revert()
            raise
        else:
            delayed.apply()
            self.sync()
        finally:
            self._pending = None


# gemini.conf keys for the labels that agy does not report (see
# providers/antigravity.py), by the field name that the page uses.
GEMINI_LABEL_KEYS = {"plan": "GEMINI_PLAN", "user": "GEMINI_USER"}


class SecretStore:
    def __init__(self, providers: list[dict], directory: Path):
        self.providers = providers
        self.directory = directory
        self.by_id = {provider["id"]: provider for provider in providers}

    def _file(self, provider_id: str) -> Path:
        return self.directory / f"{provider_id}.conf"

    def _provider(self, provider_id: str) -> dict:
        provider = self.by_id.get(provider_id)
        if provider is None:
            raise ValueError(f"unknown provider: {provider_id}")
        return provider

    def allowed_key(self, provider_id: str, key: str) -> None:
        provider = self._provider(provider_id)
        secret = provider.get("secret")
        if not secret or secret.get("key") != key:
            raise ValueError(f"{key} is not a credential field for {provider_id}")

    def configured(self, provider_id: str) -> bool:
        provider = self.by_id.get(provider_id)
        if not provider or not provider.get("secret"):
            return False
        # Unreadable or undecodable counts as not configured; state() must not
        # fail over it.
        return bool(load_secret_value(self._file(provider_id), provider["secret"]["key"]))

    def set(self, provider_id: str, key: str, value: str) -> bool:
        self.allowed_key(provider_id, key)
        check_secret_value(value)
        path = self._file(provider_id)
        # The in-process lock keeps this server's threads from piling up on the
        # file; save_secret_value takes the cross-process lock the CLI shares.
        with WRITE_LOCK:
            ensure_private_dir(self.directory)
            try:
                save_secret_value(path, key, value, header="# Managed by Agent Quota GNOME extension\n")
            except SecretFileUnreadable as error:
                # Never start over from a fresh header: that would discard the
                # file's other settings and comments.  It was left untouched.
                raise CredentialFileError(str(error)) from error
        return bool(value.strip())

    def _go_path(self) -> Path:
        return self._file("go")

    def go_accounts(self) -> list[dict]:
        """Saved OpenCode Go accounts, titles and layout workspace ids resolved,
        keys never included."""
        if "go" not in self.by_id:
            return []
        try:
            accounts = load_saved_accounts(self._go_path())
        except (OSError, UnicodeDecodeError) as error:
            raise CredentialFileError(
                f"{self._go_path()} could not be read: {error}"
            ) from error
        return layout_accounts(accounts)

    def set_go_accounts(self, entries: object, expected: object = None) -> list[dict]:
        """Replace the saved OpenCode Go account list.

        Each entry keeps an existing account by ``index`` (with a new title),
        or adds one with a new ``key``.  Accounts not listed are removed, and
        their lines are deleted from go.conf.  An empty list reverts the provider
        to the single key in opencode's auth.json.  Keys are never returned.

        ``expected`` is the account list the page rendered (index, title and
        workspaceId).
        When it no longer matches the file, the request is refused instead of
        applying an index-based edit to a different account.  The merge runs
        inside the credential-file lock, so a concurrent CLI write cannot be
        overwritten by a stale read.
        """
        if "go" not in self.by_id:
            raise ValueError("go is not a known provider")
        with WRITE_LOCK:
            ensure_private_dir(self.directory)
            try:
                return update_go_accounts(entries, expected, self._go_path())
            except SecretFileUnreadable as error:
                raise CredentialFileError(str(error)) from error

    def _claude_path(self) -> Path:
        return self._file("claude")

    def claude_accounts(self) -> list[dict]:
        """Claude CLI config directories, titles and layout ids resolved.

        Credentials stay inside each directory; this returns only public
        identity and title fields.
        """
        if "claude" not in self.by_id:
            return []
        try:
            accounts = load_saved_claude_accounts(self._claude_path())
        except (OSError, UnicodeDecodeError) as error:
            raise CredentialFileError(
                f"{self._claude_path()} could not be read: {error}"
            ) from error
        return layout_claude_accounts(accounts)

    def set_claude_accounts(
        self,
        entries: object,
        expected: object = None,
        *,
        before_remove: Callable[[dict], None] | None = None,
    ) -> list[dict]:
        """Edit the Claude CLI config directory list under one lock.

        Each existing entry keeps its directory by ``index`` and changes only
        its title.  A new entry creates an empty directory for the CLI
        sign-in.  Entries not listed have their directories removed.  Pasted
        session keys are refused.  ``expected`` is the list the page rendered;
        a stale snapshot is refused.
        """
        if "claude" not in self.by_id:
            raise ValueError("claude is not a known provider")
        with WRITE_LOCK:
            ensure_private_dir(self.directory)
            try:
                return update_claude_accounts(
                    entries,
                    expected,
                    self._claude_path(),
                    before_remove=before_remove,
                )
            except SecretFileUnreadable as error:
                raise CredentialFileError(str(error)) from error

    def _codex_path(self) -> Path:
        return self._file("codex")

    def codex_accounts(self) -> list[dict]:
        """Codex CLI config directories, titles and layout ids resolved.

        Credentials stay inside each directory; tokens are never returned.
        """
        if "codex" not in self.by_id:
            return []
        try:
            accounts = load_codex_saved_accounts(self._codex_path())
        except (OSError, UnicodeDecodeError) as error:
            raise CredentialFileError(
                f"{self._codex_path()} could not be read: {error}"
            ) from error
        return codex_layout_accounts(accounts)

    def set_codex_accounts(
        self,
        entries: object,
        expected: object = None,
        *,
        before_remove: Callable[[dict], None] | None = None,
    ) -> list[dict]:
        """Edit the Codex CLI config directory list under one lock.

        Each existing entry keeps its directory by ``index`` and changes only
        its title.  A new entry creates an empty directory for the CLI
        sign-in.  Entries not listed have their directories removed.  Pasted
        tokens are refused.  ``expected`` is the list the page rendered; a
        stale snapshot is refused.
        """
        if "codex" not in self.by_id:
            raise ValueError("codex is not a known provider")
        with WRITE_LOCK:
            ensure_private_dir(self.directory)
            try:
                return update_codex_accounts(
                    entries,
                    expected,
                    self._codex_path(),
                    before_remove=before_remove,
                )
            except SecretFileUnreadable as error:
                raise CredentialFileError(str(error)) from error

    def _claude_homes_dir(self) -> Path:
        return self._claude_path().parent / "claude-homes"

    def _codex_homes_dir(self) -> Path:
        return self._codex_path().parent / "codex-homes"

    def prepare_account(
        self, provider: str, *, title: str = "", account_id: str | None = None
    ) -> dict:
        """Return or create one CLI config directory for a sign-in."""
        if provider not in {"claude", "codex"}:
            raise ValueError("provider must be claude or codex")
        if provider not in self.by_id:
            raise ValueError(f"{provider} is not a known provider")
        with WRITE_LOCK:
            ensure_private_dir(self.directory)
            if provider == "claude":
                loader = load_saved_claude_accounts
                legacy = self._claude_path()
                creator = create_claude_account
                homes = self._claude_homes_dir()
            else:
                loader = load_codex_saved_accounts
                legacy = self._codex_path()
                creator = create_codex_account
                homes = self._codex_homes_dir()
            # Migrate any legacy conf for this config directory first.
            accounts = loader(legacy)
            if account_id not in (None, ""):
                wanted = str(account_id)
                for account in accounts:
                    card_id = str(account.get("card_id") or account.get("id") or "")
                    if account.get("id") == wanted or card_id == wanted:
                        home_path = Path(account["home"])
                        validate_owned_home(homes, home_path)
                        return {
                            "id": str(account.get("id") or wanted),
                            "card_id": card_id,
                            "home": str(account["home"]),
                            "path": str(account["path"]),
                            "title": str(account.get("title") or ""),
                        }
                if not _valid_account_id(wanted):
                    raise ValueError("invalid account id")
                candidate = homes / wanted
                if candidate.is_symlink():
                    validate_owned_home(homes, candidate)
                raise ValueError("account not found; reload the account list")
            return creator(title, homes_dir=homes, legacy_conf=legacy)

    def zen_workspaces(self) -> list[dict]:
        """Return only the numbered Zen workspaces saved in zen.conf."""
        if "zen" not in self.by_id:
            return []
        try:
            return load_saved_workspaces(self._file("zen"))
        except (OSError, ValueError) as error:
            # Exception messages can include credential file contents.
            raise CredentialFileError("Could not read Zen workspaces from zen.conf.") from error

    def _set_zen_workspaces(
        self, entries: object, expected: object, *, partial: bool
    ) -> tuple[list[dict], list[str]]:
        if "zen" not in self.by_id:
            raise ValueError("zen is not a known provider")
        with WRITE_LOCK:
            try:
                ensure_private_dir(self.directory)
                update = update_zen_workspaces_report if partial else update_zen_workspaces
                result = update(entries, expected, self._file("zen"))
                return result if partial else (result, [])
            except (OSError, UnicodeDecodeError) as error:
                raise CredentialFileError("Could not update Zen workspaces in zen.conf.") from error

    def set_zen_workspaces(self, entries: object, expected: object = None) -> list[dict]:
        """Replace Zen workspaces; any invalid row refuses the whole save."""
        saved, _errors = self._set_zen_workspaces(entries, expected, partial=False)
        return saved

    def set_zen_workspaces_report(
        self, entries: object, expected: object = None
    ) -> tuple[list[dict], list[str]]:
        """Replace valid Zen rows and return per-row validation errors."""
        return self._set_zen_workspaces(entries, expected, partial=True)

    def _gemini_path(self) -> Path:
        return self._file("gemini")

    def gemini_accounts(self) -> list[dict]:
        """Return saved Gemini account metadata without credentials."""
        if "gemini" not in self.by_id:
            return []
        try:
            accounts = load_saved_gemini_accounts(self._gemini_path())
        except (OSError, UnicodeDecodeError) as error:
            raise CredentialFileError(
                f"{self._gemini_path()} could not be read: {error}"
            ) from error
        return layout_gemini_accounts(accounts)

    def set_gemini_accounts(self, entries: object, expected: object = None) -> list[dict]:
        """Replace accounts only if the saved list still matches the page."""
        if "gemini" not in self.by_id:
            raise ValueError("gemini is not a known provider")
        with WRITE_LOCK:
            ensure_private_dir(self.directory)
            try:
                return update_gemini_accounts(entries, expected, self._gemini_path())
            except SecretFileUnreadable as error:
                raise CredentialFileError(str(error)) from error

    def gemini_labels(self) -> dict[str, str]:
        """The Gemini plan and user labels from gemini.conf.

        agy does not report them, so the user writes them. They are display
        labels, not credentials, so the page shows them. An unreadable file
        gives empty labels; saving then reports the error.
        """
        if "gemini" not in self.by_id:
            return {"plan": "", "user": ""}
        # One read for both keys, so a save between two reads cannot pair
        # the old plan with the new user.
        try:
            with open(self._gemini_path(), encoding="utf-8", newline="") as handle:
                text = handle.read()
        except (OSError, UnicodeDecodeError):
            text = ""
        return {
            field: find_secret_value(text, key) or ""
            for field, key in GEMINI_LABEL_KEYS.items()
        }

    def set_gemini_labels(self, labels: object) -> dict[str, str]:
        """Write both Gemini labels. An empty value removes the label."""
        if "gemini" not in self.by_id:
            raise ValueError("gemini is not a known provider")
        if not isinstance(labels, dict):
            raise ValueError("labels must be an object")
        values: dict[str, str] = {}
        for field, key in GEMINI_LABEL_KEYS.items():
            value = labels.get(field, "")
            if not isinstance(value, str):
                raise ValueError(f"{field} must be a string")
            value = value.strip()
            try:
                check_label_value(value)
            except ValueError as error:
                raise ValueError(f"{field}: {error}") from None
            values[key] = value
        with WRITE_LOCK:
            ensure_private_dir(self.directory)
            try:
                save_secret_values(
                    self._gemini_path(), values,
                    header="# Managed by Agent Quota GNOME extension\n",
                )
            except SecretFileUnreadable as error:
                raise CredentialFileError(str(error)) from error
            # Read back under the same lock, so a concurrent write cannot
            # give a mix of two saves.
            return self.gemini_labels()


def _normalize_display_pair(warning: int, critical: int) -> tuple[int, int]:
    """Keep critical strictly below warning (mirror of agent_quota's rule).

    The CLI normalizes the pair it reads (agent_quota._normalize_threshold_pair)
    and the page normalizes what it shows (normalizeThresholds in
    meter-layout.js); the server normalizes too so state() never reports a
    pair that differs from what the CLI will actually use. Keep all three in
    sync.
    """
    if critical > warning:
        warning, critical = critical, warning
    elif critical == warning:
        critical = warning - 1
    return max(1, min(99, warning)), max(0, min(98, critical))


def display_thresholds(path: Path) -> dict[str, int]:
    """Read the shared thresholds from config.toml's [display] table.

    Clamped into the accepted ranges and normalized (critical strictly below
    warning), with defaults for anything missing, non-integer, or unreadable
    (the page reports a parse problem separately through configError; the UI
    stays usable).
    """
    try:
        with open(path, "rb") as handle:
            document = tomllib.load(handle)
    except FileNotFoundError:
        document = {}
    except (OSError, ValueError, tomllib.TOMLDecodeError) as error:
        # UnicodeDecodeError and TOMLDecodeError are ValueErrors; keep the UI
        # usable and let state()'s configError carry the reason.
        sys.stderr.write(f"settings-server: reading [display] from {path} failed: {error}\n")
        document = {}
    table = document.get(DISPLAY_TABLE)
    table = table if isinstance(table, dict) else {}
    resolved: dict[str, int] = {}
    for key, default in DISPLAY_DEFAULTS.items():
        raw = table.get(key, table.get(key.replace("-", "_")))
        # TOML integers only: a float, a bool, or a string must not be read
        # two ways by the page and the CLI.
        if isinstance(raw, bool) or not isinstance(raw, int):
            resolved[key] = default
            continue
        lower, upper = DISPLAY_LIMITS[key]
        resolved[key] = max(lower, min(upper, raw))
    warning, critical = _normalize_display_pair(
        resolved["warning-threshold"], resolved["critical-threshold"]
    )
    return {"warning-threshold": warning, "critical-threshold": critical}


def check_display_threshold(key: str, value: object) -> int:
    """Validate and clamp one threshold before anything is written."""
    if key not in DISPLAY_LIMITS:
        raise ValueError(f"unknown display setting: {key}")
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{key} expects an integer")
    lower, upper = DISPLAY_LIMITS[key]
    return max(lower, min(upper, value))


def write_display_thresholds(path: Path, updates: dict[str, object]) -> dict[str, int]:
    """Validate, merge, and persist several thresholds as one atomic write.

    Returns the values actually persisted (clamped, with the sibling pushed so
    critical stays strictly below warning, matching the page's slider rule).
    When the update names both keys the written pair is honoured and, if it is
    inverted, swapped rather than silently changed.  One :func:`replace_tables`
    call: one lock acquisition, one atomic rename.
    """
    clamped = {key: check_display_threshold(key, value) for key, value in updates.items()}
    current = display_thresholds(path)
    warning = current["warning-threshold"]
    critical = current["critical-threshold"]
    if "warning-threshold" in clamped and "critical-threshold" in clamped:
        warning, critical = _normalize_display_pair(
            clamped["warning-threshold"], clamped["critical-threshold"]
        )
    elif "warning-threshold" in clamped:
        warning = clamped["warning-threshold"]
        if critical >= warning:
            critical = warning - 1
    else:
        critical = clamped["critical-threshold"]
        if warning <= critical:
            warning = critical + 1
    persisted = {
        "warning-threshold": max(1, min(99, warning)),
        "critical-threshold": max(0, min(98, critical)),
    }
    try:
        replace_tables(path, {DISPLAY_TABLE: persisted})
    except (OSError, ValueError) as error:
        raise DisplayConfigError(f"{path} could not be updated: {error}") from error
    return persisted


def write_display_threshold(path: Path, key: str, value: object) -> int:
    """Clamp and persist one threshold into the [display] table of config.toml.

    Thin wrapper over :func:`write_display_thresholds`; see there for the
    merge, normalization, and persistence rules.  Unlike the [gnome] mirror a
    missing file (and its directory) is created: dropping the user's threshold
    choice would silently desync the surfaces again, which is the bug this
    table exists to fix.
    """
    return write_display_thresholds(path, {key: value})[key]


def metric_options(values: list[str]) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {}
    for entry in values:
        text = str(entry)
        separator = text.find(":")
        if separator <= 0 or separator == len(text) - 1:
            continue
        key = text[:separator]
        label = text[separator + 1:]
        labels = grouped.setdefault(key, [])
        if label not in labels:
            labels.append(label)
    return grouped


def topbar_metric_options(values: list[str]) -> list[dict[str, str]]:
    """Friendly labels for the top bar gauge picker, from the popup's JSON list."""
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for option in parse_json_list(values):
        if not isinstance(option, dict):
            continue
        key = option.get("key")
        label = option.get("label")
        if not isinstance(key, str) or not key or key in seen:
            continue
        seen.add(key)
        result.append({
            "key": key,
            "label": label if isinstance(label, str) and label else key,
        })
    return result


def workspace_options(values: list[str]) -> list[dict[str, str]]:
    result = []
    seen = set()
    for option in parse_json_list(values):
        if not isinstance(option, dict):
            continue
        identifier = option.get("id")
        if not isinstance(identifier, str) or not identifier or identifier in seen:
            continue
        seen.add(identifier)
        label = option.get("label")
        result.append({
            "id": identifier,
            "label": label if isinstance(label, str) and label else identifier,
        })
    return result


_LAYOUT_ID_SUFFIX = re.compile(r"[A-Za-z0-9._:#@+=-]{1,64}")


def _is_layout_id(identifier: object, provider_ids: set[str]) -> bool:
    """A known provider id, or `<provider id>:<suffix>` for an extra card of
    that provider (e.g. one Codex workspace).  Keep in sync with store.js."""
    if not isinstance(identifier, str):
        return False
    if identifier in provider_ids:
        return True
    provider, separator, suffix = identifier.partition(":")
    return bool(separator) and provider in provider_ids and _LAYOUT_ID_SUFFIX.fullmatch(suffix) is not None


def check_string_array(key: str, value: object) -> None:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{key} expects a string array")


def check_provider_ids(key: str, value: object, provider_ids: set[str]) -> None:
    """Reject a `providers` / `provider-order` value that is not a list of known provider ids."""
    check_string_array(key, value)
    unknown_ids = [item for item in value if item not in provider_ids]
    if unknown_ids:
        raise ValueError(f"unknown provider: {unknown_ids[0]}")


def validate_layout(layout: object, provider_ids: set[str]) -> str:
    if not isinstance(layout, dict):
        raise ValueError("layout must be an object")
    columns = layout.get("columns")
    if isinstance(columns, bool) or not isinstance(columns, int) or not 1 <= columns <= 5:
        raise ValueError("layout.columns must be between 1 and 5")
    providers = layout.get("providers")
    if not isinstance(providers, list) or len(providers) > MAX_LAYOUT_PROVIDERS:
        raise ValueError("layout.providers must be a list")
    normalized = {"version": 1, "columns": columns, "providers": []}
    for entry in providers:
        if not isinstance(entry, dict):
            raise ValueError("each layout provider must be an object")
        identifier = entry.get("id")
        if not _is_layout_id(identifier, provider_ids):
            raise ValueError(f"unknown layout provider: {identifier!r}")
        item = {"id": identifier}
        gauge_columns = entry.get("gaugeColumns")
        if isinstance(gauge_columns, bool) or not isinstance(gauge_columns, int) or not 1 <= gauge_columns <= 5:
            raise ValueError(f"invalid gaugeColumns for {identifier}")
        item["gaugeColumns"] = gauge_columns
        order = entry.get("order")
        if not isinstance(order, list) or not all(isinstance(label, str) for label in order):
            raise ValueError(f"invalid gauge order for {identifier}")
        item["order"] = order
        title = entry.get("title")
        if title is not None:
            if not isinstance(title, str):
                raise ValueError(f"invalid title for {identifier}")
            # One line of text: line breaks and tabs collapse to spaces, and an
            # empty value stores no override so the card keeps its derived label.
            title = re.sub(r"[\x00-\x1f\x7f]+", " ", title)
            title = " ".join(title.split())
            if any(0xD800 <= ord(character) <= 0xDFFF for character in title):
                raise ValueError(f"invalid title for {identifier}")
            if len(title) > MAX_CARD_TITLE_LENGTH:
                raise ValueError(
                    f"title for {identifier} is longer than {MAX_CARD_TITLE_LENGTH} characters"
                )
            if title:
                item["title"] = title
        for axis, limit in (("col", MAX_LAYOUT_COL), ("row", MAX_LAYOUT_ROW)):
            if axis in entry:
                value = entry[axis]
                if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= limit:
                    raise ValueError(f"invalid {axis} for {identifier}")
                item[axis] = value
        normalized["providers"].append(item)
    raw = json.dumps(normalized, separators=(",", ":"))
    if len(raw.encode()) > MAX_LAYOUT_BYTES:
        raise ValueError("layout is too large")
    return raw


_GNOME_HEADER = re.compile(r"\[\s*(?:gnome|\"gnome\"|'gnome')\s*\]\s*(?:#.*)?")
_GNOME_ARRAY_HEADER = re.compile(r"\[\[\s*(?:gnome|\"gnome\"|'gnome')\s*[\].]")


def _key_path(line: str) -> list[str] | None:
    """Dotted key components of a ``key = value`` line, None for anything else.

    Quoted components are returned without their quotes (escapes are not
    decoded); comments, blank lines, table headers and lines without ``=``
    give None.
    """
    parts: list[str] = []
    i, n = 0, len(line)
    while True:
        while i < n and line[i] in " \t":
            i += 1
        if i >= n:
            return None
        if line[i] in "\"'":
            quote = line[i]
            end = i + 1
            while end < n and line[end] != quote:
                end += 2 if quote == '"' and line[end] == "\\" else 1
            if end >= n:
                return None
            parts.append(line[i + 1 : end])
            i = end + 1
        else:
            end = i
            while end < n and (line[end].isascii() and (line[end].isalnum() or line[end] in "-_")):
                end += 1
            if end == i:
                return None
            parts.append(line[i:end])
            i = end
        while i < n and line[i] in " \t":
            i += 1
        if i >= n:
            return None
        if line[i] == "=":
            return parts
        if line[i] != ".":
            return None
        i += 1


def _reject_unsupported_gnome_forms(lines: list[str], entries: list[tuple[int, int]]) -> None:
    """Refuse a config.toml whose `gnome` is not a plain ``[gnome]`` header table.

    A root-level ``gnome = {...}`` or ``gnome.key = ...`` is valid TOML, but the
    ``[gnome]`` table appended next to it would declare the table twice, so the
    mirror cannot edit such a file.  The same goes for ``[[gnome]]``.  Raises a
    ValueError that says so, before anything is written.
    """
    in_root = True
    for first, _ in entries:
        text = lines[first].strip()
        if _GNOME_ARRAY_HEADER.match(text):
            raise ValueError(
                "config.toml defines gnome as an array of tables ([[gnome]]); "
                "convert it to a [gnome] table so the settings page can mirror it"
            )
        if text.startswith("["):
            in_root = False
            continue
        if not in_root:
            continue
        path = _key_path(lines[first])
        if path and path[0] == "gnome":
            if len(path) > 1:
                form = "dotted keys"
            elif text.partition("=")[2].lstrip().startswith("{"):
                form = "an inline table"
            else:
                form = "a value that is not a table"
            raise ValueError(
                f"config.toml defines [gnome] as {form}; "
                "convert it to a [gnome] table so the settings page can mirror it"
            )


def replace_gnome_section(
    contents: str,
    values: dict[str, object],
    remove: Iterable[str] = (),
) -> str:
    """Write `values` into the [gnome] table, leaving the rest of it alone.

    The mirror only owns the keys it was handed: the table also carries
    settings it does not manage (display thresholds) and anything a newer
    version wrote, so untouched lines are preserved verbatim.  Everything
    outside the table is preserved too.  Any logical line starting with ``[``
    (``[other]``, ``[ other ]``, ``[[array.of.tables]]``) ends the section, and
    a multi-line value is replaced as a whole rather than on its first line.

    Keys in `remove` (and not in `values`) are deleted from the table together
    with their whole, possibly multi-line, value; comments and every other key
    stay.  Lines are split on "\\n" only (see toml_edit.split_lines) and the
    file's newline style is kept.  With nothing to write and no [gnome] table
    the text comes back unchanged.
    """
    lines, newline = split_lines(contents)
    drop = set(remove) - values.keys()
    rendered = {key: f"{key} = {toml_value(values[key])}" for key in sorted(values)}
    entries = logical_entries(lines)
    start_entry = next(
        (n for n, (first, _) in enumerate(entries) if _GNOME_HEADER.fullmatch(lines[first].strip())),
        None,
    )
    if start_entry is None:
        if not rendered:
            return contents
        _reject_unsupported_gnome_forms(lines, entries)
        # Append the new table; the existing text is kept as it is, apart from
        # the line break that ends it and one blank line separating the table
        # from a last line that is not blank already.
        section = ["[gnome]"] + [rendered[key] for key in sorted(rendered)]
        separator = [""] if lines and lines[-1].strip() else []
        return join_lines(lines + separator + section, newline)

    end_entry = next(
        (n for n in range(start_entry + 1, len(entries)) if lines[entries[n][0]].lstrip().startswith("[")),
        len(entries),
    )
    tail_from = entries[end_entry][0] if end_entry < len(entries) else len(lines)

    body: list[str] = []
    seen: set[str] = set()
    after_statement = 0  # len(body) just past the last real statement
    for first, last in entries[start_entry + 1 : end_entry]:
        bare = lines[first].split("#", 1)[0].strip()
        path = _key_path(lines[first])
        key = path[0] if path else None
        if path and len(path) > 1 and (key in rendered or key in drop):
            # `layout-gap.x = 1` makes layout-gap a table; the mirror would have
            # to write `layout-gap = <value>` next to it.
            raise ValueError(
                f"config.toml [gnome] defines {key} with dotted keys ({lines[first].strip()}); "
                f"replace it with a plain {key} = <value> line so the settings page can mirror it"
            )
        if path and len(path) > 1:
            key = None  # a dotted key of a setting the mirror does not manage
        if key in drop:
            continue
        if key in rendered:
            body.append(rendered[key])
            seen.add(key)
        else:
            body.extend(lines[first:last])
        if bare:
            after_statement = len(body)

    missing = [rendered[key] for key in sorted(rendered) if key not in seen]
    # New keys go after the last real statement.  What follows it is blank and
    # comment lines: comments directly under that statement (before the first
    # blank line) stay with it, but a comment block that is separated from it
    # by a blank line, or that sits right above the next table header, is that
    # table's own heading and must stay attached to it.
    insert_at = after_statement
    attached = 0
    while after_statement + attached < len(body) and body[after_statement + attached].strip():
        attached += 1
    if after_statement + attached < len(body) or end_entry == len(entries):
        insert_at += attached  # a blank line follows them, or the file ends
    body[insert_at:insert_at] = missing
    result = join_lines(lines[: entries[start_entry][1]] + body + lines[tail_from:], newline)
    if tail_from < len(lines) and not contents.endswith("\n"):
        # Text after the table is untouched, including a last line without a
        # line break; only a table that ends the file gets its break added.
        result = result.removesuffix(newline)
    return result


def write_gnome_section(
    path: Path,
    values: dict[str, object],
    *,
    remove: Iterable[str] = (),
) -> bool:
    """Merge `values` into the [gnome] table of an existing config.toml.

    Keys in `remove` are deleted from the table (see replace_gnome_section).
    Returns whether the file was written: a merge that changes nothing leaves
    the file alone.  The file is never created: agent_quota.py treats a
    config.toml without ``enabled`` as "not configured yet", so a [gnome]-only
    file created here would hide its first-run setup.  A file that is not
    valid TOML is never touched, and neither is one that would not be valid
    after the merge.
    """
    if not path.exists():
        return False
    # WRITE_LOCK serialises this process's threads; the file lock also covers
    # `agent-quota setup`, which rewrites the same file from another process.
    with WRITE_LOCK, file_lock(path):
        try:
            # newline="" keeps CRLF intact so the file's style survives.
            with path.open(encoding="utf-8", newline="") as handle:
                contents = handle.read()
        except FileNotFoundError:  # removed since the check above
            return False
        except UnicodeDecodeError as error:
            raise ValueError(f"it is not valid UTF-8, leaving it unchanged: {error}") from error
        try:
            tomllib.loads(contents)
        except tomllib.TOMLDecodeError as error:
            raise ValueError(f"it is not valid TOML, leaving it unchanged: {error}") from error
        updated = replace_gnome_section(contents, values, remove)
        if updated == contents:
            return False
        try:
            tomllib.loads(updated)
        except tomllib.TOMLDecodeError as error:
            raise ValueError(f"refusing to write invalid TOML: {error}") from error
        atomic_write_text(path, updated, 0o644, preserve_mode=True)
        return True


def read_gnome_section(path: Path) -> dict[str, object] | None:
    """Return the [gnome] table of config.toml ({} when it has none).

    None when the file is missing; OSError and ValueError (TOMLDecodeError, or
    UnicodeDecodeError for a file that is not UTF-8) propagate when it exists
    yet cannot be read or parsed."""
    if not path.exists():
        return None
    with path.open("rb") as handle:
        data = tomllib.load(handle)
    section = data.get("gnome")
    return section if isinstance(section, dict) else {}


def cli_enabled_from(data: dict[str, object] | None, provider_ids: set[str]) -> list[str] | None:
    """Known provider ids from the top-level ``enabled`` list, or None when unset."""
    enabled = data.get("enabled") if data else None
    if not isinstance(enabled, list):
        return None
    return [item for item in enabled if isinstance(item, str) and item in provider_ids]


def write_private_json(path: Path, payload: dict[str, object]) -> None:
    with WRITE_LOCK:
        ensure_private_dir(path.parent)
        atomic_write_text(path, json.dumps(payload, separators=(",", ":")), 0o600)


def remove_info_file(path: Path, pid: int, token: str) -> None:
    """Unlink the info file only if it still describes this server.

    A newer server may have replaced it while this one was shutting down;
    deleting that file would strand the newer server's clients.
    """
    with WRITE_LOCK:
        try:
            info = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(info, dict) or info.get("pid") != pid or info.get("token") != token:
            return
        try:
            path.unlink()
        except FileNotFoundError:
            pass


SIGNIN_TIMEOUT_SECONDS = 15 * 60.0
SIGNIN_ENV_REMOVE = frozenset({
    "CLAUDE_CONFIG_DIR",
    "CODEX_HOME",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BEDROCK_BASE_URL",
    "ANTHROPIC_VERTEX_BASE_URL",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "OPENAI_BASE_URL",
    "OPENAI_API_KEY",
    "OPENAI_ADMIN_KEY",
    "OPENAI_ORG_ID",
    "OPENAI_PROJECT_ID",
    "CODEX_API_KEY",
})
_SIGNIN_URL_RE = re.compile(
    r"[a-z][a-z0-9+.-]*://[^\s<>\"']+", re.IGNORECASE
)
_SIGNIN_CODE_VALUE = (
    r"(?:[A-Z]{4}-[A-Z]{4}|(?=[A-Z0-9-]*\d)[A-Z0-9]{4,}(?:-[A-Z0-9]{4,})?)"
)
_SIGNIN_CODE_RE = re.compile(
    r"(?i:device\s+code|user\s+code|code)"
    r"(?:\s*\([^)]*\))?\s*[:=]?\s*(" + _SIGNIN_CODE_VALUE + r")"
)
_SIGNIN_BARE_CODE_RE = re.compile(r"^\s*(" + _SIGNIN_CODE_VALUE + r")\s*$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

_SIGNIN_URL_HOSTS = {
    "claude": {
        "claude.ai",
        "www.claude.ai",
        "claude.com",
        "www.claude.com",
        "console.anthropic.com",
        "platform.claude.com",
    },
    "codex": {
        "auth.openai.com",
        "chatgpt.com",
        "www.chatgpt.com",
        "platform.openai.com",
    },
}
_SIGNIN_SENSITIVE_PARAM_PARTS = (
    "token",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "session",
    "cookie",
    "authorization",
    "credential",
)


_SIGNIN_ALLOWED_PARAMS = frozenset({
    "client_id",
    "response_type",
    "redirect_uri",
    "scope",
    "state",
    "code_challenge",
    "code_challenge_method",
    "code",
    "id_token_add_organizations",
    "codex_cli_simplified_flow",
    "originator",
})
_SIGNIN_BOOL_PARAMS = frozenset({
    "id_token_add_organizations",
    "codex_cli_simplified_flow",
})
_SIGNIN_OPAQUE_QUERY_RE = re.compile(r"z-[A-Za-z0-9_-]{40,64}")
_SIGNIN_CREDENTIAL_VALUE_RE = re.compile(
    r"(?i)(?:^|[?&#;])(?:access[_-]?token|refresh[_-]?token|id[_-]?token|token|"
    r"authorization[_-]?code|auth|code|secret|password|passwd|api[_-]?key|"
    r"session|cookie|credential)[=:]"
)
_SIGNIN_CREDENTIAL_SHAPE_RE = re.compile(
    r"(?i)\bBearer\s+[A-Za-z0-9._~+/=\-]+|\bsk-[A-Za-z0-9_-]{8,}|"
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
)


def _signin_value_has_credential(value: str) -> bool:
    text = str(value or "")
    if _SIGNIN_CREDENTIAL_VALUE_RE.search(text):
        return True
    if _SIGNIN_CREDENTIAL_SHAPE_RE.search(text):
        return True
    if "://" in text:
        try:
            nested = urlsplit(text)
        except ValueError:
            return True
        if nested.username is not None or nested.password is not None:
            return True
        for component in (nested.query, nested.fragment):
            if component and not _signin_params_valid(component):
                return True
    return False


def _signin_params_valid(component: str, provider: str | None = None) -> bool:
    if not component:
        return True
    if provider == "claude" and _SIGNIN_OPAQUE_QUERY_RE.fullmatch(component):
        return True
    pairs = parse_qsl(component, keep_blank_values=True)
    if not pairs:
        return False
    for key, value in pairs:
        normalized = str(key or "").strip().lower().replace("-", "_")
        if normalized not in _SIGNIN_ALLOWED_PARAMS:
            return False
        if normalized == "code":
            if str(value).strip().lower() not in {"true", "false"}:
                return False
            continue
        if normalized == "response_type":
            if str(value).strip().lower() != "code":
                return False
            continue
        if normalized in _SIGNIN_BOOL_PARAMS:
            if str(value).strip().lower() not in {"true", "false"}:
                return False
            continue
        if _signin_value_has_credential(str(value)):
            return False
    return True


def _signin_component_has_credential(component: str) -> bool:
    return bool(component) and not _signin_params_valid(component)


def _redact_signin_codes(text: object, known_code: str = "") -> str:
    cleaned = str(text or "")
    if known_code:
        cleaned = re.sub(re.escape(known_code), "[redacted]", cleaned, flags=re.IGNORECASE)
    return re.sub(
        _SIGNIN_CODE_RE,
        lambda match: match.group(0)[: match.start(1) - match.start(0)] + "[redacted]",
        cleaned,
    )


def _redact_submitted_code(text: object, session: dict) -> str:
    cleaned = str(text or "")
    submitted = str(session.get("_submitted_code") or "")
    if submitted:
        cleaned = re.sub(
            re.escape(submitted), "[redacted]", cleaned, flags=re.IGNORECASE
        )
    return cleaned


def _clean_signin_url(provider: str, raw: str) -> str:
    """Return a validated provider authorization URL, or an empty string."""
    candidate = str(raw or "").strip().rstrip(".,);]'\"")
    if not candidate:
        return ""
    try:
        parsed = urlsplit(candidate)
    except ValueError:
        return ""
    if parsed.scheme != "https":
        return ""
    host = (parsed.hostname or "").lower()
    if host not in _SIGNIN_URL_HOSTS.get(provider, set()):
        return ""
    if parsed.username is not None or parsed.password is not None:
        return ""
    path = parsed.path.lower()
    if not any(part in path for part in ("oauth", "authorize", "login", "signin", "device")):
        return ""
    if any(part in path for part in _SIGNIN_SENSITIVE_PARAM_PARTS):
        return ""
    if not _signin_params_valid(parsed.query, provider):
        return ""
    if not _signin_params_valid(parsed.fragment):
        return ""
    return candidate


def _signin_url_needs_code(url: str) -> bool:
    """Whether the CLI prints a manual-flow URL that needs a pasted code."""
    try:
        parsed = urlsplit(str(url or ""))
    except ValueError:
        return False
    redirect = ""
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        if str(key).strip().lower().replace("-", "_") == "redirect_uri":
            redirect = str(value or "").strip()
            break
    if not redirect:
        return True
    try:
        target = urlsplit(redirect)
    except ValueError:
        return True
    return (target.hostname or "").lower() not in {"localhost", "127.0.0.1", "::1"}


def _signin_safe_text(text: str, limit: int = 200) -> str:
    """One bounded diagnostic line with all URLs and credentials removed."""
    cleaned = _ANSI_RE.sub("", str(text))
    cleaned = _SIGNIN_URL_RE.sub("[URL omitted]", cleaned)
    cleaned = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=\-]+", "Bearer [redacted]", cleaned)
    cleaned = re.sub(r"\bsk-[A-Za-z0-9_-]{8,}", "[redacted]", cleaned)
    cleaned = re.sub(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}", "[redacted]", cleaned)
    cleaned = re.sub(r"(?i)(https?://)[^/\s@]+@", r"\1[redacted]@", cleaned)
    cleaned = re.sub(
        r"(?i)([?&#](?:access[_-]?token|refresh[_-]?token|id[_-]?token|token|code|"
        r"secret|password|passwd|api[_-]?key|session|cookie|authorization|credential)"
        r"[^=\s&#]*=)[^&\s#'\"]*",
        r"\1[redacted]",
        cleaned,
    )
    try:
        cleaned = _redact_shared_secrets(cleaned)
    except Exception:
        pass
    cleaned = " ".join(cleaned.split())
    return cleaned[:limit]


def _signin_cli_candidates(cli: str) -> list[Path]:
    home = Path.home()
    candidates = [
        home / ".local" / "bin" / cli,
        Path("/usr/local/bin") / cli,
        Path("/opt/homebrew/bin") / cli,
        Path("/usr/bin") / cli,
        Path("/snap/bin") / cli,
        home / ".npm-global" / "bin" / cli,
        home / ".npm" / "bin" / cli,
        Path("/usr/local/lib/node_modules/.bin") / cli,
        home / ".bun" / "bin" / cli,
        home / ".volta" / "bin" / cli,
        home / ".local" / "share" / "pnpm" / cli,
        home / ".asdf" / "shims" / cli,
        home / ".local" / "share" / "fnm" / "aliases" / "default" / "bin" / cli,
        home / ".fnm" / "aliases" / "default" / "bin" / cli,
    ]
    for base in (
        home / ".nvm" / "versions" / "node",
        home / ".config" / "nvm" / "versions" / "node",
        home / ".local" / "share" / "nvm" / "versions" / "node",
    ):
        try:
            candidates.extend(sorted(base.glob("*/bin/" + cli), reverse=True))
        except OSError:
            pass
    for base in (
        home / ".local" / "share" / "fnm" / "node-versions",
        home / ".fnm" / "node-versions",
    ):
        try:
            candidates.extend(sorted(base.glob("*/installation/bin/" + cli), reverse=True))
        except OSError:
            pass
    return candidates


def _resolve_signin_cli(cli: str, env: Mapping[str, str]) -> str | None:
    search_path = env.get("PATH", "")
    if search_path:
        found = shutil.which(cli, path=search_path)
        if found:
            return found
    for candidate in _signin_cli_candidates(cli):
        try:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
        except OSError:
            continue
    return None


class CliSignInManager:
    """Runs one official CLI sign-in per provider and surfaces its URL/code.

    The settings page only displays the URL/device code and a copyable command;
    it never embeds a browser.  No raw CLI output is exposed: parsed URL/code
    and a bounded redacted message are the only fields in the API, so a CLI
    printing credential material cannot leak it into JSON or logs.
    """

    PROVIDERS = {
        "claude": ("claude", "CLAUDE_CONFIG_DIR", ["claude", "auth", "login"]),
        "codex": ("codex", "CODEX_HOME", ["codex", "login"]),
    }

    def __init__(self, secrets_store: SecretStore):
        self.secrets = secrets_store
        self._lock = threading.RLock()
        self._sessions: dict[str, dict] = {}
        self._retired_sessions: dict[tuple[str, str], list[dict]] = {}
        self._shutdown_errors: list[str] = []

    def _public(self, session: dict) -> dict:
        submitted = str(session.get("_submitted_code") or "")
        code = str(session.get("code") or "")
        if submitted and code.casefold() == submitted.casefold():
            code = ""
        public = {
            key: session.get(key)
            for key in (
                "provider",
                "accountId",
                "accountTitle",
                "home",
                "command",
                "url",
                "state",
                "returncode",
            )
        }
        public["code"] = code
        public["error"] = _redact_submitted_code(
            _signin_safe_text(session.get("error") or ""), session
        )
        public["message"] = _redact_submitted_code(
            _signin_safe_text(session.get("message") or ""), session
        )
        deadline = session.get("_deadline")
        if session.get("state") in {"starting", "running", "waiting"}:
            public["expiresIn"] = (
                max(0, math.ceil(deadline - time.monotonic()))
                if isinstance(deadline, (int, float))
                else SIGNIN_TIMEOUT_SECONDS
            )
        else:
            public["expiresIn"] = 0
        public["needsCode"] = bool(session.get("needsCode"))
        public["codeSubmitted"] = bool(session.get("codeSubmitted"))
        return public

    def snapshot(self) -> dict[str, dict]:
        with self._lock:
            return {
                provider: self._public(session)
                for provider, session in self._sessions.items()
            }

    def state(self, provider: str) -> dict | None:
        with self._lock:
            session = self._sessions.get(provider)
            return self._public(session) if session else None

    def env_for(self, provider: str, home: str) -> dict[str, str]:
        _cli, var, _argv = self.PROVIDERS[provider]
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in SIGNIN_ENV_REMOVE
        }
        env[var] = str(home)
        return env

    def _remember_retired_session_locked(self, provider: str, session: dict) -> None:
        process = session.get("_process")
        if process is None:
            return
        try:
            if process.poll() is not None:
                return
        except Exception:
            pass
        account_id = str(session.get("accountId") or "")
        if not account_id:
            return
        key = (provider, account_id)
        retired = self._retired_sessions.setdefault(key, [])
        if session not in retired:
            retired.append(session)

    def _forget_retired_session_locked(self, provider: str, session: dict) -> None:
        account_id = str(session.get("accountId") or "")
        key = (provider, account_id)
        retired = self._retired_sessions.get(key)
        if not retired:
            return
        self._retired_sessions[key] = [item for item in retired if item is not session]
        if not self._retired_sessions[key]:
            self._retired_sessions.pop(key, None)

    def _cancel_session_locked(self, session: dict) -> None:
        timer = session.get("_timer")
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
        already_cancelled = bool(session.get("cancelled"))
        known_code = str(session.get("code") or "")
        session["cancelled"] = True
        session["url"] = ""
        session["code"] = ""
        session["needsCode"] = False
        session["message"] = _redact_submitted_code(
            _redact_signin_codes(session.get("message") or "", known_code),
            session,
        )
        if session.get("error"):
            session["error"] = _redact_submitted_code(
                _redact_signin_codes(session["error"], known_code), session
            )
        if session.get("state") not in {"done", "failed", "cancelled"}:
            session["state"] = "cancelled"
        process = session.get("_process")
        if process is not None and not already_cancelled:
            self._terminate_process(process)
            self._close_process_stdin(process)

    def _owns_session(self, provider: str, session: dict) -> bool:
        with self._lock:
            return (
                self._sessions.get(provider) is session
                and not session.get("cancelled")
            )

    def _start_error(self, provider: str, session: dict, message: str) -> dict:
        with self._lock:
            if self._sessions.get(provider) is session and not session.get("cancelled"):
                session["state"] = "failed"
                session["error"] = _signin_safe_text(message)
                session["url"] = ""
                session["code"] = ""
                session["needsCode"] = False
            return self._public(session)

    def start(
        self,
        provider: str,
        *,
        account_id: str | None = None,
        title: str = "",
    ) -> dict:
        if provider not in self.PROVIDERS:
            raise ValueError("provider must be claude or codex")
        if not isinstance(account_id, str) or not account_id.strip():
            raise ValueError("account id is required for CLI sign-in")

        # Install this operation's unique pending session before directory
        # preparation. Replacing and cancelling the previous session happens
        # atomically, so a slow earlier start cannot later take ownership.
        cli, var, argv = self.PROVIDERS[provider]
        session = {
            "provider": provider,
            "accountId": account_id.strip(),
            "accountTitle": title,
            "home": "",
            "command": "",
            "url": "",
            "code": "",
            "state": "starting",
            "error": "",
            "message": "",
            "returncode": None,
            "needsCode": False,
            "codeSubmitted": False,
            "cancelled": False,
            "_deadline": None,
        }
        with self._lock:
            previous = self._sessions.get(provider)
            if previous is not None:
                self._cancel_session_locked(previous)
                self._remember_retired_session_locked(provider, previous)
            self._sessions[provider] = session

        try:
            account = self.secrets.prepare_account(
                provider, title=title, account_id=account_id.strip()
            )
        except Exception as error:
            return self._start_error(provider, session, str(error))
        home = str(account["home"])
        with self._lock:
            session["home"] = home
            session["accountId"] = str(account.get("id") or account_id.strip())
            session["accountTitle"] = str(account.get("title") or title)
            if (
                self._sessions.get(provider) is not session
                or session.get("cancelled")
            ):
                return self._public(session)

        homes = (
            self.secrets._claude_homes_dir()
            if provider == "claude"
            else self.secrets._codex_homes_dir()
        )
        home_path = Path(home)
        try:
            validate_owned_home(homes, home_path)
            credential_name = ".credentials.json" if provider == "claude" else "auth.json"
            credential_path = home_path / credential_name
            if credential_path.is_symlink():
                raise ValueError("sign-in credential path is a symbolic link")
            ambient_root = (
                claude_ambient_dir() if provider == "claude" else codex_ambient_dir()
            )
            ambient_credential = ambient_root / credential_name
            try:
                if (
                    credential_path.exists()
                    and ambient_credential.exists()
                    and credential_path.samefile(ambient_credential)
                ):
                    raise ValueError("sign-in credential path is the user's own sign-in")
            except OSError:
                pass
        except Exception as error:
            return self._start_error(provider, session, str(error))
        if not self._owns_session(provider, session):
            return self._public(session)

        try:
            env = self.env_for(provider, home)
            binary = _resolve_signin_cli(cli, env)
        except Exception as error:
            return self._start_error(provider, session, str(error))
        if not self._owns_session(provider, session):
            return self._public(session)
        if binary is None:
            return self._start_error(
                provider,
                session,
                f"{cli} CLI was not found on PATH or in ~/.local/bin, "
                "/usr/local/bin, npm/nvm global bin",
            )
        launch_argv = [binary, *argv[1:]]
        session["command"] = f"{var}={shlex.quote(home)} {shlex.join(launch_argv)}"

        # Serialize the final ownership check, Popen, and process attachment
        # with cancellation/replacement. A cancel that arrives during Popen
        # waits for attachment and then terminates this process.
        with self._lock:
            if self._sessions.get(provider) is not session or session.get("cancelled"):
                return self._public(session)
            try:
                process = subprocess.Popen(
                    launch_argv,
                    env=env,
                    cwd=home,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                )
            except FileNotFoundError:
                session["state"] = "failed"
                session["error"] = f"{cli} CLI was not found at {binary}"
                return self._public(session)
            except Exception:
                session["state"] = "failed"
                session["error"] = f"could not start {cli} sign-in at {binary}"
                return self._public(session)
            session["_process"] = process
            session["state"] = "running"
            session["_deadline"] = time.monotonic() + SIGNIN_TIMEOUT_SECONDS
            timer = threading.Timer(
                SIGNIN_TIMEOUT_SECONDS,
                self._timeout_session,
                args=(provider, session),
            )
            timer.daemon = True
            session["_timer"] = timer
            reader = threading.Thread(
                target=self._read_process,
                args=(provider, session, process),
                daemon=True,
            )
            session["_thread"] = reader
        try:
            timer.start()
            reader.start()
        except Exception:
            with self._lock:
                timer.cancel()
                if (
                    self._sessions.get(provider) is session
                    and not session.get("cancelled")
                ):
                    session["state"] = "failed"
                    session["error"] = f"could not monitor {cli} sign-in at {binary}"
                self._terminate_process(process)
                self._close_process_stdin(process)
                return self._public(session)

        wait_seconds = min(0.5, max(0.0, SIGNIN_TIMEOUT_SECONDS * 0.5))
        wait_until = time.monotonic() + wait_seconds
        while time.monotonic() < wait_until:
            with self._lock:
                if (
                    self._sessions.get(provider) is not session
                    or session.get("url")
                    or session.get("code")
                    or session.get("state") in {"done", "failed", "cancelled"}
                ):
                    break
            time.sleep(0.02)
        return self._public(session)

    def _parse_line(self, provider: str, session: dict, line: str) -> None:
        text = _ANSI_RE.sub("", line).strip()
        if not text:
            return
        with self._lock:
            submitted = str(session.get("_submitted_code") or "")
            parse_text = text
            if submitted:
                parse_text = re.sub(
                    re.escape(submitted), " ", parse_text, flags=re.IGNORECASE
                )
            session["message"] = _redact_submitted_code(
                _signin_safe_text(parse_text), session
            )
            for raw_url in _SIGNIN_URL_RE.findall(parse_text):
                url = _clean_signin_url(provider, raw_url)
                if url:
                    session["url"] = url
                    session["needsCode"] = _signin_url_needs_code(url)
                    break
            code_text = _SIGNIN_URL_RE.sub(" ", parse_text)
            match = _SIGNIN_CODE_RE.search(code_text)
            if match:
                code = match.group(1).replace(" ", "-").upper()
                if code:
                    session["code"] = code
            bare = _SIGNIN_BARE_CODE_RE.match(code_text.strip())
            if bare:
                value = bare.group(1).upper()
                if any(ch.isdigit() for ch in value) or "-" in value:
                    session["code"] = value
            if session.get("state") not in {"done", "failed", "cancelled"}:
                session["state"] = "waiting" if (session.get("url") or session.get("code")) else "running"

    def _read_process(self, provider: str, session: dict, process) -> None:
        stream = getattr(process, "stdout", None)
        last_line = ""
        try:
            if stream is not None:
                for line in iter(stream.readline, ""):
                    if isinstance(line, bytes):
                        line = line.decode("utf-8", "replace")
                    last_line = line
                    self._parse_line(provider, session, line)
                try:
                    stream.close()
                except Exception:
                    pass
            try:
                returncode = process.wait(timeout=5)
            except Exception:
                returncode = getattr(process, "returncode", 1)
        except Exception:
            returncode = getattr(process, "returncode", 1)
        with self._lock:
            timer = session.get("_timer")
            if timer is not None:
                try:
                    timer.cancel()
                except Exception:
                    pass
            self._close_process_stdin(process)
            known_code = str(session.get("code") or "")
            session["returncode"] = returncode
            session["url"] = ""
            session["code"] = ""
            session["message"] = _redact_submitted_code(
                _redact_signin_codes(session.get("message") or "", known_code),
                session,
            )
            if session.get("error"):
                session["error"] = _redact_submitted_code(
                    _redact_signin_codes(session["error"], known_code),
                    session,
                )
            if session.get("_timed_out"):
                session["state"] = "failed"
            elif session.get("cancelled"):
                session["state"] = "cancelled"
            elif returncode == 0:
                session["state"] = "done"
            else:
                session["state"] = "failed"
                reason = _signin_safe_text(
                    _redact_submitted_code(last_line, session), limit=200
                )
                reason = _redact_submitted_code(
                    _redact_signin_codes(reason, known_code), session
                )
                session["error"] = (
                    f"{self.PROVIDERS[provider][0]} sign-in exited with status "
                    f"{returncode}" + (f": {reason}" if reason else "")
                )
            try:
                still_running = process.poll() is None
            except Exception:
                still_running = True
            if still_running:
                reaper = threading.Thread(
                    target=self._wait_for_retired_process,
                    args=(provider, session, process),
                    daemon=True,
                )
                reaper.start()
            else:
                self._forget_retired_session_locked(provider, session)

    def _wait_for_retired_process(self, provider: str, session: dict, process) -> None:
        try:
            process.wait()
        except Exception:
            return
        with self._lock:
            self._forget_retired_session_locked(provider, session)

    @staticmethod
    def _terminate_process(process: object) -> None:
        try:
            poll = getattr(process, "poll", None)
            if poll is None or poll() is None:
                process.terminate()
        except Exception:
            pass

    @staticmethod
    def _close_process_stdin(process: object) -> None:
        stdin = getattr(process, "stdin", None)
        if stdin is not None:
            try:
                stdin.close()
            except Exception:
                pass

    def submit_code(self, provider: str, code: str) -> dict:
        if provider not in self.PROVIDERS:
            raise ValueError("provider must be claude or codex")
        if not isinstance(code, str):
            raise ValueError("code must be a string")
        cleaned = code.strip()
        if not cleaned or len(cleaned) > 1024 or any(
            ord(character) < 32 or ord(character) == 127 for character in cleaned
        ):
            raise ValueError("Enter the code from the browser on one line")
        with self._lock:
            session = self._sessions.get(provider)
            if not session or session.get("state") not in {
                "starting", "running", "waiting"
            }:
                raise ValueError("There is no active CLI sign-in")
            if not session.get("needsCode"):
                raise ValueError("This CLI sign-in does not accept a code")
            process = session.get("_process")
            stdin = getattr(process, "stdin", None) if process is not None else None
            if stdin is None:
                raise ValueError("The CLI is not ready for a code yet")
            try:
                stdin.write(cleaned + "\n")
                stdin.flush()
            except Exception:
                raise ValueError(
                    "The CLI is no longer waiting for a code; start sign-in again"
                ) from None
            session["_submitted_code"] = cleaned
            session["code"] = ""
            session["needsCode"] = False
            session["codeSubmitted"] = True
            return self._public(session)

    def _timeout_session(self, provider: str, session: dict) -> None:
        with self._lock:
            if self._sessions.get(provider) is not session:
                return
            if session.get("state") not in {"starting", "running", "waiting"}:
                return
            timer = session.get("_timer")
            if timer is not None:
                try:
                    timer.cancel()
                except Exception:
                    pass
            known_code = str(session.get("code") or "")
            session["cancelled"] = True
            session["_timed_out"] = True
            session["url"] = ""
            session["code"] = ""
            session["message"] = _redact_submitted_code(
                _redact_signin_codes(session.get("message") or "", known_code),
                session,
            )
            session["state"] = "failed"
            session["error"] = (
                f"{self.PROVIDERS[provider][0]} CLI sign-in timed out"
            )
            process = session.get("_process")
            if process is not None:
                self._terminate_process(process)
                self._close_process_stdin(process)

    def cancel(self, provider: str) -> dict | None:
        with self._lock:
            session = self._sessions.get(provider)
            if not session:
                return None
            self._cancel_session_locked(session)
            return self._public(session)

    def cancel_all(self) -> None:
        with self._lock:
            current = [
                (provider, str(session.get("accountId") or ""))
                for provider, session in self._sessions.items()
            ]
            retired = list(self._retired_sessions)
        failures = []
        for provider, account_id in current + retired:
            try:
                if account_id:
                    self.cancel_account_and_wait(provider, account_id)
                else:
                    self.cancel(provider)
            except ValueError as error:
                failures.append(str(error))
            except Exception:
                failures.append("could not stop a CLI sign-in process")
        self._shutdown_errors.extend(failures)

    def cancel_account_and_wait(self, provider: str, account_id: str) -> None:
        """Stop all CLI sessions for an account before its directory is deleted."""
        key = (provider, account_id)
        with self._lock:
            sessions = list(self._retired_sessions.get(key, []))
            current = self._sessions.get(provider)
            if current is not None and str(current.get("accountId") or "") == account_id:
                sessions.append(current)
            unique_sessions = []
            seen: set[int] = set()
            for session in sessions:
                if id(session) not in seen:
                    seen.add(id(session))
                    unique_sessions.append(session)
                    self._cancel_session_locked(session)
            processes = [session.get("_process") for session in unique_sessions]
            readers = [session.get("_thread") for session in unique_sessions]

        for process in processes:
            if process is None:
                continue
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except Exception:
                    pass
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    raise ValueError(
                        "the CLI sign-in process did not stop; account removal was cancelled"
                    ) from None
            except Exception:
                self._terminate_process(process)
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    raise ValueError(
                        "the CLI sign-in process did not stop; account removal was cancelled"
                    ) from None
            if process.poll() is None:
                raise ValueError(
                    "the CLI sign-in process is still running; account removal was cancelled"
                )
        for reader in readers:
            if reader is not None and reader is not threading.current_thread():
                reader.join(timeout=2)
        with self._lock:
            self._retired_sessions.pop(key, None)

    def cancel_if_removed(self, provider: str, accounts: list[dict]) -> None:
        """Cancel active and replaced sign-ins for accounts removed from the list."""
        passed = {
            str(account.get("workspaceId") or "")
            for account in accounts
            if isinstance(account, dict) and account.get("workspaceId")
        }
        live = set(passed)
        try:
            if provider == "claude":
                raw = load_saved_claude_accounts(self.secrets._claude_path())
            elif provider == "codex":
                raw = load_codex_saved_accounts(self.secrets._codex_path())
            else:
                raw = []
        except Exception:
            raw = []
        for account in raw:
            if not isinstance(account, dict):
                continue
            account_id = str(account.get("id") or "")
            card_id = str(account.get("card_id") or "")
            if account_id in passed or card_id in passed:
                live.add(account_id)
                live.add(card_id)
        with self._lock:
            tracked = set(self._retired_sessions)
            session = self._sessions.get(provider)
            if session is not None:
                tracked.add((provider, str(session.get("accountId") or "")))
        for tracked_provider, account_id in tracked:
            if tracked_provider == provider and account_id and account_id not in live:
                self.cancel_account_and_wait(provider, account_id)


class App:
    # [gnome] keys whose file value was rejected at startup (see
    # _apply_cli_config).  Immutable and reassigned, so the class default is safe.
    _rejected_file_keys: frozenset[str] = frozenset()
    # The most recent failed write to config.toml (startup top-up or a save) as
    # one (message, was_parse) pair, or None.  was_parse is True when the write
    # failed because config.toml did not parse, so it stops being relevant as
    # soon as a fresh read shows the file parses.  It is not the reported error
    # by itself: see config_error.  The pair is replaced as a unit, always under
    # _error_lock (GET and POST handlers run on different threads).  The lock is
    # separate from WRITE_LOCK, which callers of _record_write_failure already
    # hold, and nothing takes WRITE_LOCK while holding it.  Immutable default
    # and one lock per process, so the class-level values are safe.
    _write_failure: tuple[str, bool] | None = None
    _error_lock = threading.RLock()

    @property
    def last_write_error(self) -> str | None:
        with self._error_lock:
            failure = self._write_failure
        return failure[0] if failure else None

    @last_write_error.setter
    def last_write_error(self, message: str | None) -> None:
        with self._error_lock:
            self._write_failure = None if message is None else (message, False)

    @property
    def last_write_error_was_parse(self) -> bool:
        with self._error_lock:
            failure = self._write_failure
        return bool(failure and failure[1])

    def __init__(self, args: argparse.Namespace):
        self.schema_dir = Path(args.schema_dir).expanduser()
        self.web_dir = Path(args.web_dir).expanduser()
        self.icons_dir = Path(args.icons_dir).expanduser()
        self.cache_dir = Path(args.cache_dir).expanduser()
        self.token = args.token or secrets.token_urlsafe(32)
        self.idle_timeout = max(60, int(args.idle_timeout))
        self.info_path = self.cache_dir / "settings-server.json"
        self.backend = SettingsBackend(self.schema_dir)
        metadata = json.loads((self.web_dir / "providers.json").read_text())
        self.providers = metadata["providers"]
        self.browsers = metadata.get("browsers", [""])
        self.provider_ids = {provider["id"] for provider in self.providers}
        config_dir = Path(args.config_dir).expanduser() if args.config_dir else Path.home() / ".config" / "agent-quota"
        self.cli_config_path = config_dir / CLI_CONFIG_NAME
        self.secrets = SecretStore(self.providers, config_dir)
        self.signins = CliSignInManager(self.secrets)
        self.last_activity = time.monotonic()
        self.stop_event = threading.Event()
        self.httpd: ThreadingHTTPServer | None = None
        self._idle_thread: threading.Thread | None = None
        self._apply_cli_config()

    def _filter_saved_setting(self, key: str, value: object) -> object:
        """Keep entries for providers in the current registry."""
        if not isinstance(value, list):
            return value
        if key in PROVIDER_ID_LIST_SETTINGS:
            return [item for item in value if item in self.provider_ids]
        if key in {"hidden-metrics", "metric-options", "topbar-metrics"}:
            # Pins for a provider the registry no longer knows are noise; a
            # provider that is merely failing keeps its pin (the prefix is
            # still a known id).
            return [item for item in value if item.partition(":")[0] in self.provider_ids]
        return value

    def _apply_cli_config(self) -> None:
        """Push the user-facing config.toml [gnome] preferences into GSettings.

        config.toml is the source of truth for user-facing keys (dconf for
        extension-owned ones), so a preference found in the file overrides the
        current dconf state at every start, even when dconf was changed outside
        this server (``gsettings set``).  Each key whose pushed value differs
        from dconf is logged to stderr as "config.toml sets <key> = <value>
        (was <old>)"; behaviour is otherwise unchanged.  The value is validated
        first (type, range, choices). Saved provider and metric lists may
        contain ids from an older release. Ignore those ids on load.
        Keys in EXTENSION_OWNED_KEYS are never pushed: the extension rewrites
        them in dconf, so the file copy may be stale (and popup-layout would
        bypass validate_layout).  They are refreshed from dconf below instead.
        The extension's legacy-label migration runs on enable(). The file
        copy is refreshed from dconf on every save. The server removes retired
        settings, including reset preferences for providers the schema dropped.
        It warns about other unknown settings and leaves them in the file. A key that is in
        the file but rejected by validation is likewise left untouched (with a
        warning) so a hand edit is never silently replaced; dconf keeps its
        current value meanwhile.  Only keys absent from the file are topped up
        from dconf so the file describes the whole schema and stays portable
        (EXTENSION_OWNED_KEYS excepted: they are never written to the file, and
        copies found there are removed).  The push is applied as one batch.
        """
        try:
            section = read_gnome_section(self.cli_config_path)
        except (OSError, ValueError) as error:
            # ValueError: TOMLDecodeError, or UnicodeDecodeError for a file that
            # is not UTF-8.  An unreadable file is the user's to fix; never rewrite it from
            # dconf state, which would discard whatever they had written.
            # state() reports it, re-reading the file on every call.
            sys.stderr.write(f"leaving {self.cli_config_path} untouched, could not read it: {error}\n")
            return
        self.last_write_error = None
        if section is None:
            # No config.toml yet: it is created by `agent-quota setup`, not here.
            return
        applied: set[str] = set()
        rejected: set[str] = set()
        retired = self._retired_keys() & section.keys()
        # The schema owns the per-provider reset settings in this namespace.
        retired |= {
            key for key in section.keys() - self.backend.keys
            if key.startswith("show-reset-when-full-")
        }
        # One batch: the extension sees the whole startup push as one change,
        # not one notification per key.  A rejected key is caught inside it;
        # validation and set_value() refusals write nothing, so they do not
        # need the revert.
        with self.backend.batch():
            for key, value in section.items():
                if key not in self.backend.keys:
                    if key not in retired:
                        sys.stderr.write(f"ignoring unknown setting {key!r} in {self.cli_config_path}\n")
                    continue
                if key in EXTENSION_OWNED_KEYS:
                    continue
                try:
                    if key == "hidden-metrics":
                        check_hidden_metrics(value)
                    elif key in PROVIDER_ID_LIST_SETTINGS:
                        check_string_array(key, value)
                    previous = self.backend.get(key)
                    pushed = self.backend.set(key, self._filter_saved_setting(key, value))
                except (ValueError, TypeError, OverflowError) as error:
                    sys.stderr.write(
                        f"warning: ignoring invalid {key!r} in {self.cli_config_path}: {error}; "
                        "the file value is left as written and the current setting is kept. "
                        "Fix or remove it.\n"
                    )
                    rejected.add(key)
                    continue
                if pushed != previous:
                    sys.stderr.write(
                        f"settings-server: config.toml sets {key} = {_short(pushed)} (was {_short(previous)})\n"
                    )
                applied.add(key)
        self._rejected_file_keys = frozenset(rejected)
        # Extension-owned keys are neither topped up nor kept: they hold
        # account emails and workspace ids, which do not belong in a file that
        # is world-readable and may live in a dotfiles repo.  Copies an older
        # version leaked there are removed.
        missing = sorted(self.backend.keys - applied - rejected - EXTENSION_OWNED_KEYS)
        leaked = EXTENSION_OWNED_KEYS & section.keys()
        if retired:
            sys.stderr.write(
                f"dropping retired settings from {self.cli_config_path}: {', '.join(sorted(retired))}\n"
            )
        if not missing and not leaked and not retired:
            return
        try:
            write_gnome_section(
                self.cli_config_path,
                {key: self._filter_saved_setting(key, self.backend.get(key)) for key in missing},
                remove=EXTENSION_OWNED_KEYS | retired,
            )
        except Exception as error:
            sys.stderr.write(f"could not update {self.cli_config_path}: {error}\n")
            self._record_write_failure(f"{self.cli_config_path} could not be updated: {error}")

    def _retired_keys(self) -> frozenset[str]:
        """RETIRED_KEYS the live schema really lacks (a key it still has is not retired)."""
        return RETIRED_KEYS - self.backend.keys

    def _read_config(self) -> tuple[dict[str, object] | None, str | None]:
        """Parse config.toml once: (data, problem).

        A missing file is (None, None) and deliberately not a problem
        (`agent-quota setup` creates it); a file that cannot be read or parsed
        is (None, reason).  Reads the file, which is small, on every call.
        """
        path = self.cli_config_path
        try:
            with path.open("rb") as handle:
                return tomllib.load(handle), None
        except FileNotFoundError:
            return None, None
        except tomllib.TOMLDecodeError as error:
            return None, f"{path} could not be parsed: {error}"
        except (OSError, ValueError) as error:  # ValueError covers UnicodeDecodeError
            return None, f"{path} could not be read: {error}"

    def _read_problem(self) -> str | None:
        """Why config.toml cannot be read right now, or None."""
        return self._read_config()[1]

    def _record_write_failure(self, reason: str) -> None:
        # Classified after the fact: the write failed on a parse problem when
        # the file does not parse right now.
        with self._error_lock:
            self._write_failure = (reason, self._read_problem() is not None)

    @property
    def config_error(self) -> str | None:
        """Why config.toml needs attention, computed fresh from the file.

        Reported by state() as "configError" and in the body of a 500 from a
        failed save.  A missing file is None (deliberately not an error).  A
        file that exists but cannot be read or parsed reports that problem.
        Otherwise it is the last failed write (last_write_error), which is
        cleared by the next successful write, or earlier when the failure was
        a parse failure and the file now parses.  A write that failed for
        another reason (permissions, disk full) keeps showing until a write
        succeeds.
        """
        # One critical section: a concurrent _record_write_failure must not be
        # cleared by a read that predates it.
        with self._error_lock:
            exists = self.cli_config_path.exists()
            return self._classify_config_error(exists, self._read_problem() if exists else None)

    def _classify_config_error(self, exists: bool, problem: str | None) -> str | None:
        """The config_error rules for one read of the file; `_error_lock` held."""
        if not exists:
            self._write_failure = None
            return None
        if problem is not None:
            return problem
        failure = self._write_failure
        if failure is None:
            return None
        if failure[1]:
            self._write_failure = None  # the file parses now
            return None
        return failure[0]

    def _persist_cli_config(self) -> None:
        """Mirror the current GSettings into config.toml's [gnome] table.

        Keys in EXTENSION_OWNED_KEYS are never mirrored (they carry account
        emails and workspace ids, and are not read back from the file), and any
        copy of them already in the table is removed by the same write.

        Keys whose file value was rejected at startup are skipped, so that
        value stays exactly as the user wrote it for as long as this server
        runs, until that same key is written through the API (set_setting or
        set_layout), which hands the key back via _release_rejected.  Saving
        any other setting never touches it.

        A missing config.toml is not an error (the server never creates it).
        A file that exists but cannot be used, or a failed write, raises
        SettingsError after recording it in last_write_error (surfaced as
        config_error); dconf already holds the new value by then and is left
        alone.
        """
        values = {
            key: self._filter_saved_setting(key, value) for key, value in self.backend.all().items()
            if key not in self._rejected_file_keys and key not in EXTENSION_OWNED_KEYS
        }
        try:
            write_gnome_section(
                self.cli_config_path, values, remove=EXTENSION_OWNED_KEYS | self._retired_keys()
            )
        except Exception as error:
            reason = f"{self.cli_config_path} could not be updated: {error}"
            sys.stderr.write(f"{reason}\n")
            self._record_write_failure(reason)
            raise SettingsError(f"saved in dconf, but {reason}") from error
        self.last_write_error = None

    def _release_rejected(self, keys: Iterable[str]) -> None:
        """Stop protecting the file value of keys the user just wrote."""
        self._rejected_file_keys = self._rejected_file_keys.difference(keys)

    def touch(self) -> None:
        self.last_activity = time.monotonic()

    def state(self) -> dict[str, object]:
        values = {
            key: self._filter_saved_setting(key, value)
            for key, value in self.backend.all().items()
        }
        # Thresholds are not GSettings keys: they live in config.toml so the CLI
        # and the popup judge severity with the same numbers. The page reads and
        # writes them through the same settings keys it always used.
        values.update(display_thresholds(self.cli_config_path))
        # One parse of config.toml feeds both fields, inside the error lock so
        # configError keeps the semantics documented on config_error.
        with self._error_lock:
            data, problem = self._read_config()
            config_error = self._classify_config_error(data is not None or problem is not None, problem)
        try:
            # Account and workspace endpoints write under WRITE_LOCK;
            # taking it here keeps this snapshot from returning the list just
            # before such a write lands.  (The page also drops reads older
            # than its own save, see store.js.)
            with WRITE_LOCK:
                go_accounts = self.secrets.go_accounts()
            go_accounts_error = None
        except CredentialFileError as error:
            go_accounts = []
            go_accounts_error = str(error)
        try:
            with WRITE_LOCK:
                claude_accounts = self.secrets.claude_accounts()
            claude_accounts_error = None
        except CredentialFileError as error:
            claude_accounts = []
            claude_accounts_error = str(error)
        try:
            with WRITE_LOCK:
                codex_accounts = self.secrets.codex_accounts()
            codex_accounts_error = None
        except CredentialFileError as error:
            codex_accounts = []
            codex_accounts_error = str(error)
        try:
            with WRITE_LOCK:
                gemini_accounts = self.secrets.gemini_accounts()
            gemini_accounts_error = None
        except CredentialFileError as error:
            gemini_accounts = []
            gemini_accounts_error = str(error)
        try:
            with WRITE_LOCK:
                zen_workspaces = self.secrets.zen_workspaces()
            zen_workspaces_error = None
        except CredentialFileError as error:
            zen_workspaces = []
            zen_workspaces_error = str(error)
        return {
            "version": SERVER_VERSION,
            "settings": values,
            "keys": {key: self.backend.type_string(key) for key in sorted(self.backend.keys)},
            "providers": self.providers,
            "browsers": self.browsers,
            "secrets": {
                provider["id"]: self.secrets.configured(provider["id"])
                for provider in self.providers
                if provider.get("secret")
            },
            "goAccounts": go_accounts,
            "goAccountsError": go_accounts_error,
            "claudeAccounts": claude_accounts,
            "claudeAccountsError": claude_accounts_error,
            "codexAccounts": codex_accounts,
            "codexAccountsError": codex_accounts_error,
            "geminiAccounts": gemini_accounts,
            "geminiAccountsError": gemini_accounts_error,
            "cliSignIns": self.signins.snapshot() if hasattr(self, "signins") else {},
            "signIns": self.signins.snapshot() if hasattr(self, "signins") else {},
            "zenWorkspaces": zen_workspaces,
            "zenWorkspacesError": zen_workspaces_error,
            "geminiLabels": self.secrets.gemini_labels(),
            "metricOptions": metric_options(values.get("metric-options", [])),
            "topbarMetricOptions": topbar_metric_options(values.get("topbar-metric-options", [])),
            "workspaces": workspace_options(values.get("codex-workspace-options", [])),
            "cliEnabled": cli_enabled_from(data, self.provider_ids),
            "configError": config_error,  # fresh read, see config_error
        }

    def _check_user_setting(self, key: str, value: object) -> None:
        """Pre-checks every user-facing write shares (the schema check is the backend's)."""
        if key in EXTENSION_OWNED_KEYS - USER_WRITABLE_OWNED_KEYS:
            raise ValueError(f"{key} cannot be changed through this endpoint")
        if key == "hidden-metrics":
            check_hidden_metrics(value)
        elif key in PROVIDER_ID_LIST_SETTINGS:
            check_provider_ids(key, value, self.provider_ids)

    def set_setting(self, key: str, value: object) -> object:
        if key in DISPLAY_LIMITS:
            # Not a GSettings key: write the shared [display] table directly.
            with WRITE_LOCK:
                return write_display_threshold(self.cli_config_path, key, value)
        self._check_user_setting(key, value)
        with WRITE_LOCK:
            result = self.backend.set(key, value)
            self._release_rejected((key,))
            self._persist_cli_config()
        return result

    def _apply_settings(self, updates: dict[str, object]) -> dict[str, object]:
        """Write `updates` as one atomic change and one config.toml mirror write.

        Every value is validated before the first write, so a rejected key
        cannot leave anything half-applied.  The GSettings keys are one dconf
        batch (skipped entirely for a pure threshold save, which would
        otherwise commit an empty change and needlessly wake the extension);
        the shared thresholds go to the [display] table through one
        :func:`write_display_thresholds` call, whose persisted values are what
        the caller sees back.  The [gnome] mirror is written only when dconf
        changed, so a threshold-only batch never creates a [gnome] table.
        Returns the values as stored.
        """
        with WRITE_LOCK:
            display_updates = {
                key: value for key, value in updates.items() if key in DISPLAY_LIMITS
            }
            dconf_updates = {
                key: value for key, value in updates.items() if key not in DISPLAY_LIMITS
            }
            # Validate everything (dconf shape here, display bounds below)
            # before the first write, so a rejected key cannot leave anything
            # half-applied.
            for key, value in display_updates.items():
                check_display_threshold(key, value)
            for key, value in dconf_updates.items():
                self.backend.validate(key, value)
            stored: dict[str, object] = {}
            if dconf_updates:
                with self.backend.batch():
                    stored = {key: self.backend.set(key, value) for key, value in dconf_updates.items()}
                self._release_rejected(dconf_updates)
            if display_updates:
                stored.update(write_display_thresholds(self.cli_config_path, display_updates))
                # Only requested keys belong in the response.
                stored = {key: stored[key] for key in updates}
            if dconf_updates:
                self._persist_cli_config()
            return stored

    def set_settings_batch(self, payload: dict[str, object]) -> dict[str, object]:
        """Apply several user-facing settings atomically (POST /api/settings/batch).

        Accepts exactly the keys set_setting accepts, with the same per-key
        checks; nothing is written if any one of them is invalid.
        """
        settings = payload.get("settings")
        if not isinstance(settings, dict) or not settings:
            raise ValueError("settings must be a non-empty object")
        for key, value in settings.items():
            self._check_user_setting(key, value)
        return self._apply_settings(settings)

    def set_layout(self, payload: dict[str, object]) -> None:
        layout = payload.get("layout")
        raw = validate_layout(layout, self.provider_ids)
        settings = payload.get("settings", {})
        if not isinstance(settings, dict):
            raise ValueError("settings must be an object")
        unknown = (
            set(settings) - LAYOUT_INT_SETTINGS.keys() - LAYOUT_PROVIDER_SETTINGS - LAYOUT_STRING_LIST_SETTINGS
        )
        if unknown:
            raise ValueError(f"unsupported layout setting: {sorted(unknown)[0]}")
        updates: dict[str, object] = {"popup-layout": raw}
        for key, (lower, upper) in LAYOUT_INT_SETTINGS.items():
            if key not in settings:
                continue
            value = settings[key]
            if isinstance(value, bool) or not isinstance(value, int) or not lower <= value <= upper:
                raise ValueError(f"{key} is out of range")
            updates[key] = value
        for key in PROVIDER_ID_LIST_SETTINGS:
            if key not in settings:
                continue
            value = settings[key]
            check_provider_ids(key, value, self.provider_ids)
            updates[key] = value
        if "override-providers" in settings:
            updates["override-providers"] = settings["override-providers"]
        if "hidden-metrics" in settings:
            check_hidden_metrics(settings["hidden-metrics"])  # same check as set_setting
            updates["hidden-metrics"] = settings["hidden-metrics"]
        for key in ("codex-workspaces", "hidden-accounts", "hidden-pools"):
            if key not in settings:
                continue
            value = settings[key]
            check_string_array(key, value)
            updates[key] = value
        self._apply_settings(updates)

    def flush(self) -> None:
        """Flush dconf before the process goes away; safe to call repeatedly."""
        try:
            self.backend.sync()
        except Exception as error:
            sys.stderr.write(f"dconf sync failed: {error}\n")

    def _shutdown(self) -> None:
        self.flush()
        if self.httpd is not None:
            self.httpd.shutdown()

    def stop(self) -> None:
        """Stop serving; shared by /api/stop, SIGTERM/SIGINT and the idle timeout."""
        try:
            self.signins.cancel_all()
        except Exception:
            pass
        self.stop_event.set()
        if self.httpd is not None:
            threading.Thread(target=self._shutdown, daemon=True).start()
        else:
            self.flush()

    def idle_watch(self) -> None:
        while not self.stop_event.wait(10):
            if time.monotonic() - self.last_activity >= self.idle_timeout:
                self.stop()
                return


class Handler(BaseHTTPRequestHandler):
    server_version = "AgentQuotaSettings/1"
    # StreamRequestHandler applies this with settimeout() on the connection, so
    # a client that connects and stays silent, or stalls mid-body, frees its
    # thread instead of holding it forever.  Every endpoint answers from local
    # state in one response (nothing streams), so no legitimate request idles.
    timeout: float | None = REQUEST_TIMEOUT_SECONDS

    @property
    def app(self) -> App:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: object) -> None:
        # Every path (log_request, log_error, send_error) ends up here, and the
        # raw request line they format can carry ?token=.  Redact it here.
        message = TOKEN_IN_TEXT.sub(r"\1<redacted>", fmt % args)
        sys.stderr.write(f"{self.address_string()} - {message}\n")

    def log_request(self, code: object = "-", size: object = "-") -> None:
        # BaseHTTPRequestHandler logs the raw request line, including the
        # ?token= on the initial page load. Log only the path.  A request
        # line that failed to parse early has no `path` attribute yet.
        parsed = self._parse_target()
        route = parsed.path if parsed is not None else "<malformed target>"
        sys.stderr.write(f"{self.address_string()} - {route} {code} {size}\n")

    def _parse_target(self) -> SplitResult | None:
        """Split the request target, or None when it is not a valid URL.

        urlsplit raises ValueError for targets such as ``http://[`` (invalid
        IPv6 URL), and an unhandled one would kill the handler thread without
        answering.  Callers answer 400 on None (see _bad_target), before any
        route or token decision.  Parsed once per request.
        """
        if not hasattr(self, "_parsed_target"):
            try:
                self._parsed_target: SplitResult | None = urlsplit(getattr(self, "path", ""))
            except ValueError:
                self._parsed_target = None
        return self._parsed_target

    def _host_allowed(self) -> bool:
        """True unless the Host header names something other than this server.

        The server only listens on 127.0.0.1, but a page on another origin can
        reach it through DNS rebinding, and the static assets are served
        without a token.  Browsers always send Host with the port for a
        non-default port, so only ``127.0.0.1:<port>`` and ``localhost:<port>``
        pass.  A missing header (HTTP/1.0 clients) is allowed; repeated ones
        are not.
        """
        hosts = self.headers.get_all("Host") or []
        if not hosts:
            return True
        if len(hosts) > 1:
            return False
        port = self.server.server_address[1]
        return hosts[0].strip().lower() in {f"127.0.0.1:{port}", f"localhost:{port}"}

    def _reject_foreign_host(self) -> bool:
        """Answer 403 and return True when the Host header is not ours."""
        if self._host_allowed():
            return False
        self._error(HTTPStatus.FORBIDDEN, "forbidden host")
        return True

    def _authorized(self, parsed: SplitResult) -> bool:
        supplied = self.headers.get(TOKEN_HEADER, "")
        if not supplied:
            query = parse_qs(parsed.query)
            supplied = (query.get(TOKEN_QUERY) or [""])[0]
        if not supplied:
            return False
        # compare_digest raises TypeError for non-ASCII str; compare bytes.
        valid = secrets.compare_digest(
            supplied.encode("utf-8", "surrogatepass"),
            self.app.token.encode("utf-8", "surrogatepass"),
        )
        if valid:
            # Only an authenticated request counts as activity: a stray
            # poller must not keep an idle server alive.
            self.app.touch()
        return valid

    def _send(self, status: int, body: bytes, content_type: str = "application/json; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in SECURITY_HEADERS.items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload: object) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode()
        self._send(status, body)

    def _error(self, status: int, message: str) -> None:
        self._json(status, {"error": message})

    def _static(self, path: Path, root: Path) -> None:
        try:
            resolved = path.resolve()
            root_resolved = root.resolve()
            if root_resolved not in resolved.parents and resolved != root_resolved:
                self._error(HTTPStatus.NOT_FOUND, "not found")
                return
            if not resolved.is_file():
                self._error(HTTPStatus.NOT_FOUND, "not found")
                return
            body = resolved.read_bytes()
        except OSError:
            self._error(HTTPStatus.NOT_FOUND, "not found")
            return
        content_type = MIME_TYPES.get(resolved.suffix) or mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
        self._send(HTTPStatus.OK, body, content_type)

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_GET(self) -> None:
        if self._reject_foreign_host():
            return
        parsed = self._parse_target()
        if parsed is None:
            self._error(HTTPStatus.BAD_REQUEST, "malformed request target")
            return
        route = parsed.path
        if route in {"/", "/index.html"}:
            if not self._authorized(parsed):
                self._error(HTTPStatus.FORBIDDEN, "invalid settings token")
                return
            self._static(self.app.web_dir / "index.html", self.app.web_dir)
            return
        if route == "/api/health":
            if not self._authorized(parsed):
                self._error(HTTPStatus.FORBIDDEN, "invalid settings token")
                return
            self._json(HTTPStatus.OK, {"ok": True, "version": SERVER_VERSION})
            return
        if route == "/api/gemini-accounts":
            if not self._authorized(parsed):
                self._error(HTTPStatus.FORBIDDEN, "invalid settings token")
                return
            try:
                with WRITE_LOCK:
                    accounts = self.app.secrets.gemini_accounts()
            except CredentialFileError as error:
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(error), "code": error.code})
                return
            self._json(HTTPStatus.OK, {"accounts": accounts})
            return
        if route == "/api/state":
            if not self._authorized(parsed):
                self._error(HTTPStatus.FORBIDDEN, "invalid settings token")
                return
            self._json(HTTPStatus.OK, self.app.state())
            return
        if route == "/api/cli-signin":
            if not self._authorized(parsed):
                self._error(HTTPStatus.FORBIDDEN, "invalid settings token")
                return
            signins = self.app.signins.snapshot()
            self._json(HTTPStatus.OK, {"signIns": signins})
            return
        if route in {"/layout-model.js", "/meter-layout.js", "/provider-header.js", "/reset-display.js", "/workspace-selection.js"}:
            self._static(self.app.web_dir.parent / route.removeprefix("/"), self.app.web_dir.parent)
            return
        if route.startswith("/icons/"):
            self._static(self.app.icons_dir / route.removeprefix("/icons/"), self.app.icons_dir)
            return
        if route.startswith("/"):
            self._static(self.app.web_dir / route.removeprefix("/"), self.app.web_dir)
            return
        self._error(HTTPStatus.NOT_FOUND, "not found")

    def do_POST(self) -> None:
        if self._reject_foreign_host():
            return
        parsed = self._parse_target()
        if parsed is None:
            self._error(HTTPStatus.BAD_REQUEST, "malformed request target")
            return
        if not self._authorized(parsed):
            self._error(HTTPStatus.FORBIDDEN, "invalid settings token")
            return
        route = parsed.path
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY_BYTES:
            self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "request body is too large")
            return
        try:
            raw_body = self.rfile.read(length)
        except (TimeoutError, OSError):
            # The client declared a body and stalled (or went away): drop the
            # connection quietly rather than answer a peer that is not reading.
            self.close_connection = True
            return
        try:
            payload = json.loads(raw_body or b"{}")
        except (ValueError, UnicodeDecodeError):
            self._error(HTTPStatus.BAD_REQUEST, "invalid JSON")
            return
        if not isinstance(payload, dict):
            self._error(HTTPStatus.BAD_REQUEST, "JSON body must be an object")
            return
        try:
            if route == "/api/cli-signin":
                provider = payload.get("provider")
                if provider not in {"claude", "codex"}:
                    raise ValueError("provider must be claude or codex")
                action = payload.get("action") or "start"
                if action == "cancel":
                    state = self.app.signins.cancel(provider)
                elif action == "status":
                    state = self.app.signins.state(provider)
                elif action in {"code", "input", "submit-code"}:
                    code = payload.get("code", payload.get("input"))
                    if not isinstance(code, str):
                        raise ValueError("code must be a string")
                    state = self.app.signins.submit_code(provider, code)
                elif action == "start":
                    account_ref = payload.get("account")
                    if isinstance(account_ref, dict):
                        account_ref = account_ref.get("id") or account_ref.get("workspaceId")
                    account_id = (
                        payload.get("id")
                        or payload.get("accountId")
                        or payload.get("workspaceId")
                        or account_ref
                    )
                    if account_id is not None and not isinstance(account_id, str):
                        raise ValueError("account id must be a string")
                    title = payload.get("title", "")
                    if not isinstance(title, str):
                        raise ValueError("title must be a string")
                    state = self.app.signins.start(
                        provider, account_id=account_id or None, title=title
                    )
                else:
                    raise ValueError("action must be start, code, cancel or status")
                try:
                    if provider == "claude":
                        accounts = self.app.secrets.claude_accounts()
                    else:
                        accounts = self.app.secrets.codex_accounts()
                except Exception:
                    accounts = []
                body = {
                    "signIn": state,
                    "signIns": self.app.signins.snapshot(),
                    "accounts": accounts,
                }
                if provider == "claude":
                    body["claudeAccounts"] = accounts
                else:
                    body["codexAccounts"] = accounts
                if isinstance(state, dict):
                    body.update({
                        key: value for key, value in state.items()
                        if key not in body
                    })
                self._json(HTTPStatus.OK, body)
                return
            if route == "/api/settings":
                key = payload.get("key")
                if not isinstance(key, str):
                    raise ValueError("key is required")
                value = self.app.set_setting(key, payload.get("value"))
                self._json(HTTPStatus.OK, {"key": key, "value": value})
                return
            if route == "/api/settings/batch":
                values = self.app.set_settings_batch(payload)
                self._json(HTTPStatus.OK, {"settings": values})
                return
            if route == "/api/layout":
                self.app.set_layout(payload)
                self._json(HTTPStatus.OK, {"ok": True})
                return
            if route == "/api/secret":
                provider = payload.get("provider")
                key = payload.get("key")
                value = payload.get("value", "")
                if not isinstance(provider, str) or not isinstance(key, str) or not isinstance(value, str):
                    raise ValueError("provider, key, and value are required")
                configured = self.app.secrets.set(provider, key, value)
                self._json(HTTPStatus.OK, {"configured": configured})
                return
            if route == "/api/go-accounts":
                accounts = self.app.secrets.set_go_accounts(
                    payload.get("accounts"), payload.get("expected")
                )
                self._json(HTTPStatus.OK, {"accounts": accounts})
                return
            if route == "/api/claude-accounts":
                before_remove = (
                    lambda account: self.app.signins.cancel_account_and_wait(
                        "claude", str(account.get("id") or "")
                    )
                    if hasattr(self.app, "signins")
                    else None
                )
                accounts = self.app.secrets.set_claude_accounts(
                    payload.get("accounts"),
                    payload.get("expected"),
                    before_remove=before_remove,
                )
                if hasattr(self.app, "signins"):
                    self.app.signins.cancel_if_removed("claude", accounts)
                self._json(HTTPStatus.OK, {"accounts": accounts})
                return
            if route == "/api/codex-accounts":
                before_remove = (
                    lambda account: self.app.signins.cancel_account_and_wait(
                        "codex", str(account.get("id") or "")
                    )
                    if hasattr(self.app, "signins")
                    else None
                )
                accounts = self.app.secrets.set_codex_accounts(
                    payload.get("accounts"),
                    payload.get("expected"),
                    before_remove=before_remove,
                )
                if hasattr(self.app, "signins"):
                    self.app.signins.cancel_if_removed("codex", accounts)
                self._json(HTTPStatus.OK, {"accounts": accounts})
                return
            if route == "/api/gemini-accounts":
                accounts = self.app.secrets.set_gemini_accounts(
                    payload.get("accounts"), payload.get("expected")
                )
                self._json(HTTPStatus.OK, {"accounts": accounts})
                return
            if route == "/api/zen-workspaces":
                workspaces, errors = self.app.secrets.set_zen_workspaces_report(
                    payload.get("workspaces"), payload.get("expected")
                )
                body = {"ok": True, "workspaces": workspaces}
                if errors:
                    body["errors"] = errors
                self._json(HTTPStatus.OK, body)
                return
            if route == "/api/gemini-labels":
                labels = self.app.secrets.set_gemini_labels(payload.get("labels"))
                self._json(HTTPStatus.OK, {"labels": labels})
                return
            if route == "/api/stop":
                self._json(HTTPStatus.OK, {"ok": True})
                self.app.stop()
                return
            self._error(HTTPStatus.NOT_FOUND, "not found")
        except SettingsError as error:
            body: dict[str, object] = {"error": str(error), "code": error.code}
            if error.mirror_failed:
                # The change is live in dconf; only the config.toml mirror failed.
                body["persisted"] = False
                body["configError"] = self.app.config_error
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, body)
        except ValueError as error:
            self._error(HTTPStatus.BAD_REQUEST, str(error))
        except Exception as error:  # pragma: no cover - defensive boundary
            sys.stderr.write(f"settings request failed: {error}\n")
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "settings request failed")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schema-dir", required=True)
    parser.add_argument("--web-dir", required=True)
    parser.add_argument("--icons-dir", required=True)
    parser.add_argument("--cache-dir", required=True)
    parser.add_argument("--config-dir", default="")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--token", default="")
    parser.add_argument("--idle-timeout", type=int, default=1800)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    if GIO_IMPORT_ERROR is not None:
        sys.stderr.write(
            "Agent Quota settings need python3-gi (PyGObject). "
            f"Could not import Gio: {GIO_IMPORT_ERROR}\n"
        )
        return 2
    args = parse_args(argv if argv is not None else sys.argv[1:])
    app = App(args)
    httpd = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    httpd.daemon_threads = True
    httpd.app = app  # type: ignore[attr-defined]
    app.httpd = httpd
    port = httpd.server_address[1]
    url = f"http://127.0.0.1:{port}/?{TOKEN_QUERY}={app.token}"
    write_private_json(app.info_path, {
        "pid": os.getpid(),
        "port": port,
        "token": app.token,
        "url": url,
        "started_at": int(time.time()),
        "version": SERVER_VERSION,
    })
    app._idle_thread = threading.Thread(target=app.idle_watch, daemon=True)
    app._idle_thread.start()

    def handle_signal(_signum: int, _frame: object) -> None:
        app.stop()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    print(url, flush=True)
    atexit.register(app.flush)
    try:
        httpd.serve_forever(poll_interval=0.25)
    finally:
        app.flush()
        remove_info_file(app.info_path, os.getpid(), app.token)
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
