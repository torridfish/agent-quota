"""Claude per-account CLI config directories: migration, fetch, caching, safety."""

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import agent_quota
import claude_accounts
import common
import providers.claude as claude
from agent_quota import _Provider, _status_json, fetch_one
from tests.isolated_home import IsolatedHome


_HOME = IsolatedHome()
setUpModule = _HOME.start
tearDownModule = _HOME.stop


def _clear_cache():
    if common.CACHE_DIR.exists():
        for item in common.CACHE_DIR.iterdir():
            if item.is_file():
                item.unlink()


def _write_creds(home: Path, **overrides):
    oauth = {
        "accessToken": "test-access-token",
        "refreshToken": "test-refresh",
        "expiresAt": int(time.time() * 1000) + 3600_000,
        "scopes": ["user:inference", "user:profile"],
        "subscriptionType": "max",
    }
    oauth.update(overrides)
    (home / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": oauth}), encoding="utf-8"
    )


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = {} if payload is None else payload
        self.text = text

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, script, log=None):
        self.script = script
        self.log = log if log is not None else []

    def get(self, url, headers=None, timeout=None):
        self.log.append((url, headers, timeout))
        return self.script(url, headers)


class ClaudeMigrationTests(unittest.TestCase):
    def test_legacy_conf_becomes_directories_with_old_card_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conf = root / "claude.conf"
            conf.write_text(
                "CLAUDE_SESSION_KEY_1=sk-ant-old-secret\nCLAUDE_TITLE_1=Work\n"
                "CLAUDE_SESSION_KEY_2=sk-ant-second\nCLAUDE_TITLE_2=Personal\n",
                encoding="utf-8",
            )
            before = conf.read_bytes()
            with mock.patch.object(claude_accounts, "CLAUDE_HOMES_DIR", root / "claude-homes"):
                accounts = claude_accounts.load_saved_accounts()
                layout = claude_accounts.layout_accounts(accounts)
            self.assertEqual(len(accounts), 2)
            self.assertEqual([a["title"] for a in accounts], ["Work", "Personal"])
            self.assertEqual(
                [a["workspaceId"] for a in layout],
                [
                    claude_accounts.key_fingerprint("sk-ant-old-secret"),
                    claude_accounts.key_fingerprint("sk-ant-second"),
                ],
            )
            # Old pasted keys are never copied into a directory or metadata.
            for account in accounts:
                home = Path(account["home"])
                self.assertTrue(home.is_dir())
                self.assertFalse((home / ".credentials.json").exists())
                self.assertNotIn("sk-ant-old-secret", str(account))
                self.assertNotIn("sk-ant-old-secret", (home / "account.json").read_text())
            # Legacy file stays readable for one release.
            self.assertEqual(conf.read_bytes(), before)
            self.assertTrue(accounts[0]["legacy"].get("reauth_required"))

    def test_migration_card_keeps_old_id_and_disappears_after_cli_signin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conf = root / "claude.conf"
            conf.write_text("CLAUDE_SESSION_KEY_1=old-key\nCLAUDE_TITLE_1=Work\n")
            homes = root / "claude-homes"
            with mock.patch.object(claude_accounts, "CLAUDE_HOMES_DIR", homes):
                accounts = claude_accounts.load_saved_accounts()
                old_id = claude_accounts.workspace_ids(accounts)[0]
                with mock.patch.object(
                    claude.requests, "Session", side_effect=AssertionError("no HTTP")
                ):
                    out = claude._fetch_session_usages_uncached(accounts)
                self.assertIn("migrated from claude.conf", out[0]["_error"]["message"])
                self.assertIn("sign in again with the CLI", out[0]["_error"]["message"])
                self.assertEqual(out[0]["identity"]["workspace_id"], old_id)
                # Same directory re-authenticated with the CLI keeps the card id.
                _write_creds(Path(accounts[0]["home"]))
                def script(url, headers):
                    return FakeResponse(200, {"five_hour": {"utilization": 20}})
                with mock.patch.object(claude.requests, "Session", lambda: FakeSession(script)):
                    out2 = claude._fetch_session_usages_uncached(accounts)
                self.assertNotIn("_error", out2[0])
                self.assertEqual(out2[0]["identity"]["workspace_id"], old_id)
                self.assertEqual(claude_accounts.workspace_ids(claude_accounts.load_saved_accounts())[0], old_id)


class ClaudeStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        _clear_cache()

    def test_rename_keeps_id_and_remove_deletes_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            homes = Path(tmp) / "claude-homes"
            with mock.patch.object(claude_accounts, "CLAUDE_HOMES_DIR", homes):
                self.assertEqual(claude_accounts.load_saved_accounts(), [])
                saved = claude_accounts.update_claude_accounts(
                    [{"title": "Work"}], [], homes_dir=homes
                )
                account_id = saved[0]["workspaceId"]
                first_home = homes / account_id
                self.assertTrue(first_home.is_dir())
                renamed = claude_accounts.update_claude_accounts(
                    [{"index": 1, "title": "Office"}], saved, homes_dir=homes
                )
                self.assertEqual(renamed[0]["workspaceId"], account_id)
                removed = claude_accounts.update_claude_accounts(
                    [], renamed, homes_dir=homes
                )
                self.assertEqual(removed, [])
                self.assertFalse(first_home.exists())

    def test_rejects_pasted_keys_and_duplicate_titles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            homes = Path(tmp) / "claude-homes"
            with self.assertRaisesRegex(ValueError, "pasted credentials"):
                claude_accounts.update_claude_accounts(
                    [{"key": "sk-ant-x"}], [], homes_dir=homes
                )
            with self.assertRaisesRegex(ValueError, "must be unique"):
                claude_accounts.update_claude_accounts(
                    [{"title": "Work"}, {"title": "Work"}], [], homes_dir=homes
                )


class ClaudeFetchTests(unittest.TestCase):
    def setUp(self) -> None:
        _clear_cache()
        import shutil
        for path in (
            claude_accounts.CLAUDE_HOMES_DIR,
            claude_accounts.CLAUDE_CONFIG_PATH.parent / "claude.conf",
            claude_accounts.AMBIENT_CLAUDE_DIR,
        ):
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            elif path.exists():
                path.unlink(missing_ok=True)

    def _account(self, title: str = "Work"):
        account = claude_accounts.create_claude_account(title)
        return account

    def test_fetches_oauth_usage_with_required_headers_and_optional_shape(self) -> None:
        created = self._account()
        _write_creds(Path(created["home"]))
        payload = {
            "five_hour": {"utilization": 10, "resets_at": "2026-01-01T00:00:00Z"},
            "limits": [
                {
                    "kind": "weekly_scoped",
                    "percent": 30,
                    "scope": {"model": {"display_name": "Fable"}},
                }
            ],
        }
        log = []
        Session = lambda: FakeSession(lambda url, headers: FakeResponse(200, payload), log)
        with mock.patch.object(claude.requests, "Session", Session):
            accounts = claude.load_claude_accounts(homes_dir=Path(created["home"]).parent)
            out = claude._fetch_session_usages_uncached(accounts)
        self.assertEqual(len(log), 1)
        url, headers, _timeout = log[0]
        self.assertEqual(url, "https://api.anthropic.com/api/oauth/usage")
        self.assertEqual(headers["Authorization"], "Bearer test-access-token")
        self.assertEqual(headers["anthropic-beta"], "oauth-2025-04-20")
        self.assertNotIn("impersonate", headers)
        self.assertNotIn("_error", out[0])
        self.assertEqual(out[0]["identity"]["plan"], "Work")
        self.assertEqual(out[0]["identity"]["workspace_id"], created["id"])
        self.assertIn("Fable 7d", dict(claude.claude_limit_windows(out[0])))
        self.assertNotIn("test-access-token", json.dumps(out))

    def test_missing_optional_windows_and_scoped_limits_tolerated(self) -> None:
        created = self._account("Personal")
        _write_creds(Path(created["home"]))
        payload = {"five_hour": {"utilization": 5}}
        with mock.patch.object(
            claude.requests, "Session",
            lambda: FakeSession(lambda url, headers: FakeResponse(200, payload)),
        ):
            accounts = claude.load_claude_accounts(homes_dir=Path(created["home"]).parent)
            out = claude._fetch_session_usages_uncached(accounts)
        self.assertNotIn("_error", out[0])
        self.assertEqual(dict(claude.claude_limit_windows(out[0]))["5h"]["utilization"], 5)

    def test_expired_user_cli_account_is_read_only_and_not_refreshed(self) -> None:
        ambient = claude_accounts.AMBIENT_CLAUDE_DIR
        ambient.mkdir(parents=True, exist_ok=True)
        _write_creds(ambient, expiresAt=1)
        before = (ambient / ".credentials.json").read_bytes()
        accounts = claude.load_claude_accounts(homes_dir=Path(tempfile.mkdtemp()) / "empty")
        self.assertTrue(accounts[0]["read_only"])
        with mock.patch.object(
            claude.requests, "Session", side_effect=AssertionError("no HTTP")
        ):
            out = claude._fetch_session_usages_uncached(accounts)
        self.assertIn("sign in again with the CLI", out[0]["_error"]["message"])
        self.assertEqual(out[0]["identity"]["workspace_id"], "cli")
        self.assertEqual((ambient / ".credentials.json").read_bytes(), before)

    def test_missing_scope_or_401_gives_cli_hint(self) -> None:
        created = self._account()
        _write_creds(Path(created["home"]), scopes=["user:inference"])
        accounts = [claude.load_saved_accounts(homes_dir=Path(created["home"]).parent)[0]]
        with mock.patch.object(
            claude.requests, "Session", side_effect=AssertionError("no HTTP")
        ):
            out = claude._fetch_session_usages_uncached(accounts)
        self.assertIn("user:profile", out[0]["_error"]["message"])
        self.assertIn("sign in again with the CLI", out[0]["_error"]["message"])

    def test_one_failing_account_does_not_hide_healthy_account(self) -> None:
        homes = Path(tempfile.mkdtemp()) / "claude-homes"
        with mock.patch.object(claude_accounts, "CLAUDE_HOMES_DIR", homes):
            good = claude_accounts.create_claude_account("Good")
            bad = claude_accounts.create_claude_account("Bad")
            _write_creds(Path(good["home"]))
            # Bad has no credentials file.
            accounts = claude_accounts.load_saved_accounts(homes)
            with mock.patch.object(
                claude.requests, "Session",
                lambda: FakeSession(lambda url, headers: FakeResponse(200, {"five_hour": {"utilization": 1}})),
            ):
                out = claude._fetch_session_usages_uncached(accounts)
        self.assertEqual(len(out), 2)
        self.assertNotIn("_error", out[0])
        self.assertIn("_error", out[1])
        self.assertEqual(out[1]["identity"]["workspace_id"], bad["id"])

    def test_secret_bearing_exceptions_never_reach_cache_or_json(self) -> None:
        created = self._account()
        _write_creds(Path(created["home"]))
        secret = "test-access-token"

        class Boom(Exception):
            pass

        def raising_session():
            raise Boom(f"Bearer {secret} token=leak")

        with mock.patch.object(claude.requests, "Session", raising_session):
            accounts = [claude.load_saved_accounts(homes_dir=Path(created["home"]).parent)[0]]
            out = claude._fetch_session_usages_uncached(accounts)
        encoded = json.dumps(out)
        self.assertNotIn(secret, encoded)
        self.assertNotIn("leak", encoded)
        self.assertIn("_error", out[0])

    def test_error_body_containing_token_is_not_echoed(self) -> None:
        created = self._account()
        _write_creds(Path(created["home"]))
        with mock.patch.object(
            claude.requests, "Session",
            lambda: FakeSession(
                lambda url, headers: FakeResponse(
                    403, {"error": "invalid token test-access-token"}, "test-access-token"
                )
            ),
        ):
            accounts = [claude.load_saved_accounts(homes_dir=Path(created["home"]).parent)[0]]
            out = claude._fetch_session_usages_uncached(accounts)
        self.assertNotIn("test-access-token", json.dumps(out))
        self.assertIn("sign in again with the CLI", out[0]["_error"]["message"])

    def test_cache_key_is_per_account_and_credential_change_invalidates(self) -> None:
        homes = Path(tempfile.mkdtemp()) / "claude-homes"
        with mock.patch.object(claude_accounts, "CLAUDE_HOMES_DIR", homes):
            a = claude_accounts.create_claude_account("A")
            b = claude_accounts.create_claude_account("B")
            _write_creds(Path(a["home"]))
            _write_creds(Path(b["home"]))
            accounts = claude_accounts.load_saved_accounts(homes)
            titles = claude.claude_account_titles(accounts)
            ids = claude._claude_workspace_ids(accounts)
            names = [
                claude._account_cache_name(account, title, account_id)
                for account, title, account_id in zip(accounts, titles, ids)
            ]
            self.assertEqual(len(set(names)), 2)
            self.assertNotIn("chrome", names[0])
            self.assertNotIn("firefox", names[0])
            self.assertNotIn("test-access-token", names[0])
            identity = claude._cache_identity(accounts[0], titles[0], ids[0])
            cached = [{
                "identity": {
                    "plan": titles[0],
                    "workspace_id": ids[0],
                    "credential_digest": "stale",
                }
            }]
            self.assertFalse(
                claude._cache_matches(cached, [(titles[0], ids[0], identity["digest"])])
            )
            # A changed credential produces a new digest, so the cache check
            # refuses the old entry and the next fetch runs again.
            _write_creds(Path(a["home"]), accessToken="new-token")
            changed = claude._cache_identity(accounts[0], titles[0], ids[0])
            self.assertNotEqual(changed["digest"], identity["digest"])


class ClaudeStatusTests(unittest.TestCase):
    def test_two_accounts_become_two_cards_and_failed_keeps_id(self) -> None:
        raw = [
            {"identity": {"plan": "Personal", "workspace_id": "fp1"}, "limits": [{"kind": "session", "percent": 10}]},
            {"identity": {"plan": "Work", "workspace_id": "fp2"}, "_error": {"message": "401"}},
        ]
        provider = _Provider(
            name="Claude", mode="usage", fetch=lambda browsers: raw,
            adapt=lambda item: [], plan=lambda item: item["identity"]["plan"],
        )
        statuses = fetch_one("claude", provider, None)
        self.assertEqual([s.workspace_id for s in statuses], ["fp1", "fp2"])
        self.assertEqual(statuses[1].state, "auth_err")


if __name__ == "__main__":
    unittest.main()
