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


class Round5ClaudeTests(Round5Base):
    def test_expired_token_refreshes_in_fetch_all_with_30s_timeout(self) -> None:
        created = claude_accounts.create_claude_account("Work")
        home = Path(created["home"])
        _write_claude_creds(home, accessToken="expired-access", refreshToken="refresh-round5", expiresAt=1)
        posts = []
        auth_headers = []

        class Session:
            def get(self, url, headers=None, timeout=None):
                auth_headers.append(headers["Authorization"])
                return FakeResponse(200, {"five_hour": {"utilization": 20}})

        def fake_post(url, data=None, json=None, timeout=None, **kwargs):
            posts.append(data if data is not None else json)
            return FakeResponse(200, {
                "access_token": "fresh-access",
                "refresh_token": "fresh-refresh",
                "expires_in": 3600,
            })

        provider = agent_quota._Provider(
            name="Claude",
            mode="usage",
            fetch=claude.get_claude_usage,
            adapt=agent_quota._adapt_claude,
            plan=agent_quota._plan_claude,
            user=agent_quota._user_claude,
        )
        with mock.patch.object(claude.requests, "Session", lambda: Session()), \
                mock.patch.object(claude.requests, "post", fake_post):
            statuses = agent_quota.fetch_all({"claude": provider}, None)
        self.assertEqual(len(statuses), 1)
        status = statuses[0]
        self.assertEqual(status.state, "ok", status.error)
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["refresh_token"], "refresh-round5")
        self.assertEqual(auth_headers, ["Bearer fresh-access"])
        self.assertNotIn("timed out", status.error)

    def test_symlinked_ambient_home_is_readable_and_owned_symlink_is_rejected(self) -> None:
        target = Path(tempfile.mkdtemp()) / "dotfiles-claude"
        target.mkdir()
        _write_claude_creds(target)
        (target / ".credentials.json").chmod(0o600)
        before = (target / ".credentials.json").read_bytes()
        ambient = claude_accounts.AMBIENT_CLAUDE_DIR
        ambient.parent.mkdir(parents=True, exist_ok=True)
        ambient.symlink_to(target, target_is_directory=True)
        accounts = claude.load_claude_accounts(
            homes_dir=Path(tempfile.mkdtemp()) / "empty-homes"
        )
        self.assertEqual(len(accounts), 1)
        self.assertTrue(accounts[0]["ambient"])
        with mock.patch.object(
            claude.requests, "Session",
            lambda: FakeSession(lambda url, headers: FakeResponse(200, {"five_hour": {"utilization": 9}})),
        ):
            out = claude._fetch_session_usages_uncached(accounts)
        self.assertNotIn("_error", out[0])
        self.assertEqual(out[0]["five_hour"]["utilization"], 9)
        self.assertEqual(out[0]["identity"]["credential_digest"], claude_accounts.read_credentials(target)["_digest"])
        self.assertEqual((target / ".credentials.json").read_bytes(), before)
        self.assertEqual((target / ".credentials.json").stat().st_mode & 0o777, 0o600)

        homes = claude_accounts.CLAUDE_HOMES_DIR
        homes.mkdir(parents=True, exist_ok=True)
        owned = homes / "owned-link"
        owned.symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symbolic link"):
            claude_accounts.read_credentials(owned)

    def test_only_saved_claude_accounts_are_returned_when_any_exist(self) -> None:
        ambient = claude_accounts.AMBIENT_CLAUDE_DIR
        ambient.mkdir(parents=True, exist_ok=True)
        _write_claude_creds(ambient)
        saved = claude_accounts.create_claude_account("Work")
        _write_claude_creds(Path(saved["home"]))
        accounts = claude.load_claude_accounts()
        self.assertEqual([account["id"] for account in accounts], [saved["id"]])
        self.assertNotIn("cli", [account["id"] for account in accounts])
        empty = claude.load_claude_accounts(
            homes_dir=Path(tempfile.mkdtemp()) / "empty-homes"
        )
        self.assertEqual([account["id"] for account in empty], ["cli"])


    def test_ambient_cache_survives_account_edits_and_provider_cleanup(self) -> None:
        ambient = claude_accounts.AMBIENT_CLAUDE_DIR
        ambient.mkdir(parents=True, exist_ok=True)
        _write_claude_creds(ambient)
        common.CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_name = claude_accounts.ambient_cache_name()
        cache_file = common.CACHE_DIR / f"{cache_name}.json"
        updating_file = common.CACHE_DIR / f"{cache_name}.updating"
        cache_file.write_text("[]", encoding="utf-8")
        updating_file.touch()
        created = claude_accounts.create_claude_account("Work")
        _write_claude_creds(Path(created["home"]))
        saved = claude_accounts.load_saved_accounts(claude_accounts.CLAUDE_HOMES_DIR)
        renamed = claude_accounts.update_claude_accounts(
            [{"index": 1, "title": "Renamed"}],
            claude_accounts.layout_accounts(saved),
            homes_dir=claude_accounts.CLAUDE_HOMES_DIR,
        )
        self.assertTrue(cache_file.exists())
        self.assertTrue(updating_file.exists())
        claude_accounts.update_claude_accounts(
            [{"index": 1, "title": "Work"}],
            renamed,
            homes_dir=claude_accounts.CLAUDE_HOMES_DIR,
        )
        with mock.patch.object(
            claude.requests, "Session",
            lambda: FakeSession(lambda url, headers: FakeResponse(200, {"five_hour": {"utilization": 7}})),
        ):
            claude.get_claude_usage()
        self.assertTrue(cache_file.exists())
        self.assertTrue(updating_file.exists())

    def test_key_fingerprint_is_directory_id_across_credential_changes(self) -> None:
        created = claude_accounts.create_claude_account("Work")
        home = Path(created["home"])
        _write_claude_creds(home, accessToken="first-access", refreshToken="first-refresh")
        accounts = claude_accounts.load_saved_accounts(claude_accounts.CLAUDE_HOMES_DIR)
        with mock.patch.object(
            claude.requests, "Session",
            lambda: FakeSession(lambda url, headers: FakeResponse(200, {"five_hour": {"utilization": 3}})),
        ):
            first = claude._fetch_session_usages_uncached(accounts)
        _write_claude_creds(home, accessToken="second-access", refreshToken="second-refresh")
        with mock.patch.object(
            claude.requests, "Session",
            lambda: FakeSession(lambda url, headers: FakeResponse(200, {"five_hour": {"utilization": 4}})),
        ):
            second = claude._fetch_session_usages_uncached(accounts)
        self.assertEqual(first[0]["identity"]["key_fingerprint"], created["id"])
        self.assertEqual(second[0]["identity"]["key_fingerprint"], created["id"])
        self.assertNotEqual(
            first[0]["identity"]["credential_digest"],
            second[0]["identity"]["credential_digest"],
        )
