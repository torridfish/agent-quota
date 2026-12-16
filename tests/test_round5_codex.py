"""Regression tests for the issue #67 review round 5 findings."""

import base64
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import agent_quota
import claude_accounts
import codex_accounts
import common
import providers.claude as claude
import providers.codex as codex
from tests.isolated_home import IsolatedHome


_HOME = IsolatedHome()
setUpModule = _HOME.start
tearDownModule = _HOME.stop


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = {} if payload is None else payload
        self.text = text

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, script):
        self.script = script

    def get(self, url, headers=None, timeout=None):
        return self.script(url, headers)


def _clear_cache():
    if common.CACHE_DIR.exists():
        for item in common.CACHE_DIR.iterdir():
            if item.is_file():
                item.unlink()


def _remove_tree_or_link(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path, ignore_errors=True)


def _write_claude_creds(home: Path, **overrides):
    oauth = {
        "accessToken": "old-access-token",
        "refreshToken": "old-refresh-token",
        "expiresAt": int(time.time() * 1000) + 3600_000,
        "scopes": ["user:inference", "user:profile"],
        "subscriptionType": "max",
    }
    oauth.update(overrides)
    (home / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": oauth}), encoding="utf-8"
    )


def _jwt(expires_at: int) -> str:
    payload = {
        "exp": expires_at,
        "chatgpt_account_id": "acc-round5",
    }
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJub25lIn0.{encoded}.sig"


def _write_codex_auth(home: Path, access="old-access-token", refresh="old-refresh-token"):
    (home / "auth.json").write_text(
        json.dumps({"tokens": {
            "access_token": access,
            "refresh_token": refresh,
            "account_id": "acc-round5",
        }}),
        encoding="utf-8",
    )


def _codex_credit_usage(**overrides):
    usage = {
        "plan_type": "self_serve_business_usage_based",
        "credits": {"has_credits": False, "unlimited": False, "balance": "0"},
        "spend_control": {
            "individual_limit": {
                "limit": "10",
                "used": "8.131699562072754",
                "remaining": "1.868300437927246",
                "remaining_percent": 19,
                "reset_at": 1793491200,
            }
        },
        "rate_limit": {
            "primary_window": {
                "used_percent": 10,
                "limit_window_seconds": 18000,
            }
        },
    }
    usage.update(overrides)
    return usage


class Round5Base(unittest.TestCase):
    def setUp(self) -> None:
        _clear_cache()
        for target in (
            claude_accounts.CLAUDE_HOMES_DIR,
            claude_accounts.AMBIENT_CLAUDE_DIR,
            codex_accounts.CODEX_HOMES_DIR,
            codex_accounts.AMBIENT_CODEX_DIR,
        ):
            _remove_tree_or_link(target)


class Round5CodexTests(Round5Base):
    def test_symlinked_ambient_home_is_readable_and_owned_symlink_is_rejected(self) -> None:
        target = Path(tempfile.mkdtemp()) / "dotfiles-codex"
        target.mkdir()
        _write_codex_auth(target)
        before = (target / "auth.json").read_bytes()
        ambient = codex_accounts.AMBIENT_CODEX_DIR
        ambient.parent.mkdir(parents=True, exist_ok=True)
        ambient.symlink_to(target, target_is_directory=True)
        accounts = codex.load_codex_accounts(
            homes_dir=Path(tempfile.mkdtemp()) / "empty-homes"
        )
        self.assertEqual(len(accounts), 1)
        self.assertTrue(accounts[0]["ambient"])
        with mock.patch.object(
            codex.requests, "Session",
            lambda: FakeSession(lambda url, headers: FakeResponse(200, {
                "plan_type": "plus",
                "rate_limit": {"primary_window": {"used_percent": 8}},
            })),
        ):
            out = codex.get_codex_account_usages(accounts)
        self.assertNotIn("_error", out[0])
        self.assertEqual(out[0]["rate_limit"]["primary_window"]["used_percent"], 8)
        self.assertEqual(out[0]["identity"]["credential_digest"], codex_accounts.read_auth_json(target)["digest"])
        self.assertEqual((target / "auth.json").read_bytes(), before)

        homes = codex_accounts.CODEX_HOMES_DIR
        homes.mkdir(parents=True, exist_ok=True)
        owned = homes / "owned-link"
        owned.symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symbolic link"):
            codex_accounts.read_auth_json(owned)

    def test_codex_home_environment_controls_ambient_directory(self) -> None:
        target = Path(tempfile.mkdtemp()) / "codex-env-home"
        target.mkdir()
        _write_codex_auth(target)
        before = (target / "auth.json").read_bytes()
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(target)}):
            self.assertEqual(codex_accounts.ambient_dir_default(), target)
            self.assertTrue(codex_accounts.is_ambient_home(target))
            accounts = codex.load_codex_accounts(
                homes_dir=Path(tempfile.mkdtemp()) / "empty-homes"
            )
            self.assertEqual(len(accounts), 1)
            self.assertEqual(Path(accounts[0]["home"]), target)
            with mock.patch.object(
                codex.requests, "Session",
                lambda: FakeSession(lambda url, headers: FakeResponse(200, {
                    "plan_type": "plus",
                    "rate_limit": {"primary_window": {"used_percent": 6}},
                })),
            ):
                out = codex.get_codex_account_usages(accounts)
            self.assertNotIn("_error", out[0])
        self.assertEqual((target / "auth.json").read_bytes(), before)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CODEX_HOME", None)
            self.assertEqual(codex_accounts.ambient_dir_default(), Path.home() / ".codex")

    def test_only_saved_codex_accounts_are_returned_when_any_exist(self) -> None:
        ambient = codex_accounts.AMBIENT_CODEX_DIR
        ambient.mkdir(parents=True, exist_ok=True)
        _write_codex_auth(ambient)
        saved = codex_accounts.create_codex_account("Work")
        _write_codex_auth(Path(saved["home"]))
        accounts = codex.load_codex_accounts()
        self.assertEqual([account["id"] for account in accounts], [saved["id"]])
        self.assertNotIn("cli", [account["id"] for account in accounts])
        empty = codex.load_codex_accounts(
            homes_dir=Path(tempfile.mkdtemp()) / "empty-homes"
        )
        self.assertEqual([account["id"] for account in empty], ["cli"])


    def test_ambient_cache_survives_account_edits_and_provider_cleanup(self) -> None:
        ambient = codex_accounts.AMBIENT_CODEX_DIR
        ambient.mkdir(parents=True, exist_ok=True)
        _write_codex_auth(ambient)
        common.CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_name = codex_accounts.ambient_cache_name()
        cache_file = common.CACHE_DIR / f"{cache_name}.json"
        updating_file = common.CACHE_DIR / f"{cache_name}.updating"
        cache_file.write_text("[]", encoding="utf-8")
        updating_file.touch()
        created = codex_accounts.create_codex_account("Work")
        _write_codex_auth(Path(created["home"]))
        saved = codex_accounts.load_saved_accounts(codex_accounts.CODEX_HOMES_DIR)
        renamed = codex_accounts.update_codex_accounts(
            [{"index": 1, "title": "Renamed"}],
            codex_accounts.layout_accounts(saved),
            homes_dir=codex_accounts.CODEX_HOMES_DIR,
        )
        self.assertTrue(cache_file.exists())
        self.assertTrue(updating_file.exists())
        codex_accounts.update_codex_accounts(
            [{"index": 1, "title": "Work"}],
            renamed,
            homes_dir=codex_accounts.CODEX_HOMES_DIR,
        )
        with mock.patch.object(
            codex.requests, "Session",
            lambda: FakeSession(lambda url, headers: FakeResponse(200, {
                "plan_type": "plus",
                "rate_limit": {"primary_window": {"used_percent": 7}},
            })),
        ):
            codex.get_codex_usages()
        self.assertTrue(cache_file.exists())
        self.assertTrue(updating_file.exists())

    def test_key_fingerprint_is_directory_id_across_credential_changes(self) -> None:
        created = codex_accounts.create_codex_account("Work")
        home = Path(created["home"])
        _write_codex_auth(home, access="first-access", refresh="first-refresh")
        accounts = codex_accounts.load_saved_accounts(codex_accounts.CODEX_HOMES_DIR)
        with mock.patch.object(
            codex.requests, "Session",
            lambda: FakeSession(lambda url, headers: FakeResponse(200, {
                "plan_type": "plus",
                "rate_limit": {"primary_window": {"used_percent": 3}},
            })),
        ):
            first = codex.get_codex_account_usages(accounts)
        _write_codex_auth(home, access="second-access", refresh="second-refresh")
        with mock.patch.object(
            codex.requests, "Session",
            lambda: FakeSession(lambda url, headers: FakeResponse(200, {
                "plan_type": "plus",
                "rate_limit": {"primary_window": {"used_percent": 4}},
            })),
        ):
            second = codex.get_codex_account_usages(accounts)
        self.assertEqual(first[0]["identity"]["key_fingerprint"], created["id"])
        self.assertEqual(second[0]["identity"]["key_fingerprint"], created["id"])
        self.assertNotEqual(
            first[0]["identity"]["credential_digest"],
            second[0]["identity"]["credential_digest"],
        )

    def test_untitled_plus_plan_is_formatted_and_title_keeps_business_credits_view(self) -> None:
        untitled = codex_accounts.create_codex_account("")
        _write_codex_auth(Path(untitled["home"]))
        accounts = codex_accounts.load_saved_accounts(codex_accounts.CODEX_HOMES_DIR)
        with mock.patch.object(
            codex.requests, "Session",
            lambda: FakeSession(lambda url, headers: FakeResponse(200, {
                "plan_type": "plus",
                "rate_limit": {"primary_window": {"used_percent": 25}},
            })),
        ):
            out = codex.get_codex_account_usages(accounts)
        self.assertNotIn("_error", out[0])
        self.assertEqual(out[0]["identity"]["plan"], "Plus")
        self.assertEqual(codex.plan_codex(out[0]), "Plus")

        _clear_cache()
        for target in (codex_accounts.CODEX_HOMES_DIR,):
            _remove_tree_or_link(target)
        titled = codex_accounts.create_codex_account("Work")
        _write_codex_auth(Path(titled["home"]))
        accounts = codex_accounts.load_saved_accounts(codex_accounts.CODEX_HOMES_DIR)
        with mock.patch.object(
            codex.requests, "Session",
            lambda: FakeSession(lambda url, headers: FakeResponse(200, _codex_credit_usage())),
        ):
            out = codex.get_codex_account_usages(accounts)
        self.assertNotIn("_error", out[0])
        self.assertEqual(out[0]["identity"]["api_plan"], "self_serve_business_usage_based")
        self.assertEqual(out[0]["identity"]["plan"], "Work")
        self.assertEqual(codex.plan_codex(out[0]), "Work")
        metrics = codex.adapt_codex(out[0])
        self.assertEqual([metric.label for metric in metrics], ["Credits"])
