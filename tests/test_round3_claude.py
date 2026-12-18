"""Regression tests for the issue #67 review round 3 findings."""

import json
import os
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import claude_accounts
import common
import providers.claude as claude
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


def _write_codex_auth(home: Path, access="old-access-token", refresh="old-refresh-token"):
    (home / "auth.json").write_text(
        json.dumps({"tokens": {
            "access_token": access,
            "refresh_token": refresh,
            "account_id": "acc-round3",
        }}),
        encoding="utf-8",
    )


class ClaudeRound3Tests(unittest.TestCase):
    def setUp(self) -> None:
        _clear_cache()
        import shutil
        for target in (claude_accounts.CLAUDE_HOMES_DIR, claude_accounts.AMBIENT_CLAUDE_DIR):
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            elif target.exists():
                target.unlink(missing_ok=True)
        profile = Path.home() / ".claude.json"
        if profile.exists():
            profile.unlink(missing_ok=True)

    def test_managed_expired_token_refreshes_and_persists_rotation(self) -> None:
        created = claude_accounts.create_claude_account("Work")
        home = Path(created["home"])
        _write_claude_creds(home, expiresAt=1)
        accounts = claude_accounts.load_saved_accounts(claude_accounts.CLAUDE_HOMES_DIR)
        posts = []
        auth_headers = []

        class Session:
            def get(self, url, headers=None, timeout=None):
                auth_headers.append(headers["Authorization"])
                return FakeResponse(200, {"five_hour": {"utilization": 22}})

        def fake_post(url, data=None, timeout=None, **kwargs):
            posts.append((url, data))
            return FakeResponse(200, {
                "access_token": "fresh-access-token",
                "refresh_token": "fresh-refresh-token",
                "expires_in": 3600,
            })

        with mock.patch.object(claude.requests, "Session", lambda: Session()), \
                mock.patch.object(claude.requests, "post", fake_post):
            out = claude._fetch_session_usages_uncached(accounts)
        self.assertNotIn("_error", out[0])
        self.assertEqual(len(posts), 1)
        url, body = posts[0]
        self.assertEqual(url, "https://platform.claude.com/v1/oauth/token")
        self.assertEqual(body["grant_type"], "refresh_token")
        self.assertEqual(body["refresh_token"], "old-refresh-token")
        self.assertEqual(body["client_id"], claude.OAUTH_CLIENT_ID)
        self.assertEqual(auth_headers, ["Bearer fresh-access-token"])
        saved = json.loads((home / ".credentials.json").read_text(encoding="utf-8"))
        oauth = saved["claudeAiOauth"]
        self.assertEqual(oauth["accessToken"], "fresh-access-token")
        self.assertEqual(oauth["refreshToken"], "fresh-refresh-token")
        self.assertGreater(oauth["expiresAt"], int(time.time() * 1000))
        self.assertEqual(oauth["scopes"], ["user:inference", "user:profile"])
        self.assertEqual((home / ".credentials.json").stat().st_mode & 0o777, 0o600)
        encoded = json.dumps(out, default=str)
        self.assertNotIn("old-access-token", encoded)
        self.assertNotIn("fresh-access-token", encoded)
        self.assertNotIn("fresh-refresh-token", encoded)

    def test_direct_refresh_accepts_two_or_three_value_exchange_and_rejects_ambient(self) -> None:
        created = claude_accounts.create_claude_account("Work")
        home = Path(created["home"])
        _write_claude_creds(home)
        account = claude_accounts.load_saved_accounts(claude_accounts.CLAUDE_HOMES_DIR)[0]
        snapshot = dict(account, access_token="old-access-token", refresh_token="old-refresh-token")
        updated = claude_accounts.refresh_saved_account(
            snapshot, lambda token: ("fresh-access-token", "fresh-refresh-token", 3600)
        )
        self.assertEqual(updated["accessToken"], "fresh-access-token")
        claude_accounts.AMBIENT_CLAUDE_DIR.mkdir(parents=True, exist_ok=True)
        _write_claude_creds(
            claude_accounts.AMBIENT_CLAUDE_DIR,
            expiresAt=1,
        )
        ambient = claude.load_claude_accounts(
            homes_dir=Path(created["home"]).parent.parent / "empty"
        )[0]
        self.assertTrue(ambient["read_only"])
        with self.assertRaises(claude_accounts.ClaudeAccountError):
            claude_accounts.refresh_saved_account(
                dict(ambient, read_only=False, ambient=False),
                lambda token: ("must-not-run", "", 3600),
            )

    def test_ambient_expired_token_never_refreshes_or_writes(self) -> None:
        ambient = claude_accounts.AMBIENT_CLAUDE_DIR
        ambient.mkdir(parents=True, exist_ok=True)
        _write_claude_creds(ambient, expiresAt=1)
        before = (ambient / ".credentials.json").read_bytes()
        accounts = claude.load_claude_accounts(
            homes_dir=Path(created := created_dir()) / "empty"
        )
        with mock.patch.object(claude.requests, "Session", side_effect=AssertionError("no HTTP")), \
                mock.patch.object(claude.requests, "post", side_effect=AssertionError("no refresh")):
            out = claude._fetch_session_usages_uncached(accounts)
        self.assertEqual((ambient / ".credentials.json").read_bytes(), before)
        self.assertIn("sign in again with the CLI", out[0]["_error"]["message"])
        self.assertEqual(created_dir().exists(), True)

    def test_ambient_profile_reads_both_paths(self) -> None:
        ambient = claude_accounts.AMBIENT_CLAUDE_DIR
        ambient.mkdir(parents=True, exist_ok=True)
        _write_claude_creds(ambient, expiresAt=int(time.time() * 1000) + 3600_000)
        (Path.home() / ".claude.json").write_text(
            json.dumps({"oauthAccount": {
                "emailAddress": "ambient@example.com",
                "accountUuid": "uuid-ambient",
            }}),
            encoding="utf-8",
        )
        accounts = claude.load_claude_accounts(homes_dir=Path(created_dir()) / "homes")
        with mock.patch.object(
            claude.requests, "Session",
            lambda: FakeSession(lambda url, headers: FakeResponse(200, {"five_hour": {"utilization": 3}})),
        ):
            out = claude._fetch_session_usages_uncached(accounts)
        self.assertNotIn("_error", out[0])
        self.assertEqual(out[0]["identity"]["user_name"], "ambient@example.com")
        self.assertEqual(out[0]["identity"]["workspace_id"], "")

        custom = Path(created_dir()) / "custom-claude"
        custom.mkdir()
        _write_claude_creds(custom, expiresAt=int(time.time() * 1000) + 3600_000)
        (custom / ".claude.json").write_text(
            json.dumps({"oauthAccount": {
                "emailAddress": "custom-dir@example.com",
                "accountUuid": "uuid-custom",
            }}),
            encoding="utf-8",
        )
        with mock.patch.object(claude_accounts, "AMBIENT_CLAUDE_DIR", custom):
            custom_accounts = claude.load_claude_accounts(homes_dir=Path(created_dir()) / "homes")
            with mock.patch.object(
                claude.requests, "Session",
                lambda: FakeSession(lambda url, headers: FakeResponse(200, {"five_hour": {"utilization": 4}})),
            ):
                custom_out = claude._fetch_session_usages_uncached(custom_accounts)
        self.assertNotIn("_error", custom_out[0])
        self.assertEqual(custom_out[0]["identity"]["user_name"], "custom-dir@example.com")

    def test_ambient_home_honors_claude_config_dir_environment(self) -> None:
        custom = Path(created_dir()) / "env-claude"
        custom.mkdir()
        _write_claude_creds(custom, expiresAt=int(time.time() * 1000) + 3600_000)
        (custom / ".claude.json").write_text(
            json.dumps({"oauthAccount": {
                "emailAddress": "env-dir@example.com",
                "accountUuid": "uuid-env",
            }}),
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(custom)}):
            accounts = claude.load_claude_accounts(homes_dir=Path(created_dir()) / "empty")
            self.assertEqual(Path(accounts[0]["home"]), custom)
            with mock.patch.object(
                claude.requests, "Session",
                lambda: FakeSession(lambda url, headers: FakeResponse(200, {"five_hour": {"utilization": 5}})),
            ):
                out = claude._fetch_session_usages_uncached(accounts)
        self.assertEqual(out[0]["identity"]["user_name"], "env-dir@example.com")

    def test_ambient_plan_and_workspace_id(self) -> None:
        ambient = claude_accounts.AMBIENT_CLAUDE_DIR
        ambient.mkdir(parents=True, exist_ok=True)
        _write_claude_creds(ambient, subscriptionType="max")
        accounts = claude.load_claude_accounts(homes_dir=Path(created_dir()) / "empty")
        self.assertEqual(claude_accounts.layout_accounts(accounts)[0]["workspaceId"], "")
        with mock.patch.object(
            claude.requests, "Session",
            lambda: FakeSession(lambda url, headers: FakeResponse(200, {"five_hour": {"utilization": 1}})),
        ):
            out = claude._fetch_session_usages_uncached(accounts)
        self.assertEqual(out[0]["identity"]["plan"], "Max")
        self.assertEqual(out[0]["identity"]["workspace_id"], "")

    def test_in_flight_credential_change_refetches_and_discards_stale_generation(self) -> None:
        created = claude_accounts.create_claude_account("Work")
        home = Path(created["home"])
        _write_claude_creds(
            home,
            accessToken="generation-n-access",
            refreshToken="generation-n-refresh",
            expiresAt=int(time.time() * 1000) + 3600_000,
        )
        accounts = claude_accounts.load_saved_accounts(claude_accounts.CLAUDE_HOMES_DIR)
        initial_digest = claude_accounts.read_credentials(home)["_digest"]
        first_started = threading.Event()
        release_first = threading.Event()
        seen_headers: list[str] = []

        class SlowSession:
            def get(self, url, headers=None, timeout=None):
                auth = headers["Authorization"]
                seen_headers.append(auth)
                if auth == "Bearer generation-n-access":
                    first_started.set()
                    if not release_first.wait(5):
                        raise AssertionError("timed out waiting to release the first response")
                    return FakeResponse(200, {"five_hour": {"utilization": 11}})
                if auth == "Bearer generation-n-access-2":
                    return FakeResponse(200, {"five_hour": {"utilization": 22}})
                return FakeResponse(500)

        result: dict[str, object] = {}

        def run() -> None:
            result["out"] = claude._get_session_usages(accounts)

        with mock.patch.object(claude.requests, "Session", lambda: SlowSession()):
            thread = threading.Thread(target=run)
            thread.start()
            self.assertTrue(first_started.wait(5))
            _write_claude_creds(
                home,
                accessToken="generation-n-access-2",
                refreshToken="generation-n-refresh-2",
                expiresAt=int(time.time() * 1000) + 3600_000,
            )
            live_digest = claude_accounts.read_credentials(home)["_digest"]
            self.assertNotEqual(live_digest, initial_digest)
            release_first.set()
            thread.join(10)
        self.assertFalse(thread.is_alive())
        out = result["out"]
        self.assertNotIn("_error", out[0])
        self.assertEqual(out[0]["five_hour"]["utilization"], 22)
        self.assertEqual(out[0]["identity"]["credential_digest"], live_digest)
        self.assertNotEqual(out[0]["identity"]["credential_digest"], initial_digest)
        self.assertEqual(seen_headers, [
            "Bearer generation-n-access",
            "Bearer generation-n-access-2",
        ])
        cache_files = list(common.CACHE_DIR.glob("claude-home-*.json"))
        self.assertEqual(len(cache_files), 1)
        cached = json.loads(cache_files[0].read_text(encoding="utf-8"))
        self.assertEqual(cached[0]["five_hour"]["utilization"], 22)
        self.assertEqual(cached[0]["identity"]["credential_digest"], live_digest)
        self.assertNotIn('"utilization": 11', cache_files[0].read_text(encoding="utf-8"))

    def test_cache_events_and_orphan_cache_cleanup(self) -> None:
        created = claude_accounts.create_claude_account("Work")
        _write_claude_creds(Path(created["home"]))
        accounts = claude_accounts.load_saved_accounts(claude_accounts.CLAUDE_HOMES_DIR)
        with mock.patch.object(
            claude.requests, "Session",
            lambda: FakeSession(lambda url, headers: FakeResponse(200, {"five_hour": {"utilization": 11}})),
        ):
            first = claude._get_session_usages(accounts)
        self.assertIsInstance(first[0].get("_cache_event"), common.CacheEvent)
        with mock.patch.object(claude.requests, "Session", side_effect=AssertionError("cache hit must not use HTTP")):
            second = claude._get_session_usages(accounts)
        self.assertIsInstance(second[0].get("_cache_event"), common.CacheEvent)
        self.assertEqual(len(list(common.CACHE_DIR.glob("claude-home-*.json"))), 1)
        first_layout = claude_accounts.layout_accounts(accounts)
        renamed = claude_accounts.update_claude_accounts(
            [{"index": 1, "title": "Office"}], first_layout,
            homes_dir=claude_accounts.CLAUDE_HOMES_DIR,
        )
        self.assertEqual(list(common.CACHE_DIR.glob("claude-home-*.json")), [])
        named = claude_accounts.update_claude_accounts(
            [{"index": 1, "title": "Home"}], renamed,
            homes_dir=claude_accounts.CLAUDE_HOMES_DIR,
        )
        claude_accounts.update_claude_accounts(
            [], named, homes_dir=claude_accounts.CLAUDE_HOMES_DIR
        )
        self.assertEqual(list(common.CACHE_DIR.glob("claude-home-*")), [])


def created_dir() -> Path:
    import tempfile
    return Path(tempfile.mkdtemp())
