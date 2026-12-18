"""Claude per-account CLI config directories: migration, fetch, caching, safety."""

import hashlib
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
import cli_accounts
import common
import providers.claude as claude
from agent_quota import _Provider, _status_json, fetch_one
from tests.isolated_home import IsolatedHome


_HOME = IsolatedHome()
def setUpModule() -> None:
    _HOME.start()


def _clear_cache():
    try:
        items = list(common.CACHE_DIR.iterdir())
    except FileNotFoundError:
        return
    for item in items:
        try:
            if item.is_file():
                item.unlink(missing_ok=True)
        except FileNotFoundError:
            # A short-lived worker may have completed cache cleanup after the
            # directory snapshot was taken.
            pass


def _drain_account_workers(timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        with claude._ACCOUNT_FETCHES_LOCK:
            fetches = list(claude._ACCOUNT_FETCHES.values())
        for fetch in fetches:
            if fetch.thread is not None:
                fetch.thread.join(max(0.0, min(0.05, deadline - time.monotonic())))
            else:
                fetch.done.wait(max(0.0, min(0.05, deadline - time.monotonic())))
        idle = claude._ACTIVE_REFRESHES.wait(
            max(0.0, min(0.05, deadline - time.monotonic()))
        )
        with claude._ACCOUNT_FETCHES_LOCK:
            pending = bool(claude._ACCOUNT_FETCHES)
        if not pending and idle:
            return
        if time.monotonic() >= deadline:
            raise AssertionError("Claude account worker threads did not drain")


def tearDownModule() -> None:
    try:
        _drain_account_workers()
    finally:
        _HOME.stop()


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


class ClaudeWorkerDrainTestCase(unittest.TestCase):
    def tearDown(self) -> None:
        _drain_account_workers()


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


class ClaudeMigrationTests(ClaudeWorkerDrainTestCase):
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


class ClaudeStoreTests(ClaudeWorkerDrainTestCase):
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


class ClaudeFetchTests(ClaudeWorkerDrainTestCase):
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
        self.assertNotIn("test-access-token", json.dumps(out, default=str))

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
        self.assertEqual(out[0]["identity"]["workspace_id"], "")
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
        encoded = json.dumps(out, default=str)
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
        self.assertNotIn("test-access-token", json.dumps(out, default=str))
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


class ClaudeLinkedCredentialDigestTests(ClaudeWorkerDrainTestCase):
    def setUp(self) -> None:
        _clear_cache()
        import shutil
        for target in (
            claude_accounts.CLAUDE_HOMES_DIR,
            claude_accounts.CLAUDE_CONFIG_PATH,
            claude_accounts.AMBIENT_CLAUDE_DIR,
        ):
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            elif target.exists():
                target.unlink(missing_ok=True)

    def test_linked_credential_cannot_reuse_warm_cache_or_expose_digest(self) -> None:
        created = claude_accounts.create_claude_account("Work")
        home = Path(created["home"])
        _write_creds(home)
        account = claude_accounts.load_saved_accounts()[0]
        with mock.patch.object(
            claude.requests, "Session",
            lambda: FakeSession(lambda url, headers: FakeResponse(200, {"five_hour": {"utilization": 32}})),
        ):
            warm = claude.get_claude_usage()
        self.assertEqual(warm[0]["five_hour"]["utilization"], 32)
        previous = home.parent.parent / "previous-creds.json"
        previous.write_bytes((home / ".credentials.json").read_bytes())
        (home / ".credentials.json").unlink()
        (home / ".credentials.json").symlink_to(previous)
        with mock.patch.object(
            claude.requests, "Session", side_effect=AssertionError("must not use HTTP")
        ):
            out = claude.get_claude_usage()
        self.assertIn("_error", out[0])
        self.assertNotIn("five_hour", out[0])
        self.assertEqual(claude._cache_identity(account, "Work", account["id"])["digest"], "")
        self.assertEqual(claude._account_digest_hint(account), "")
        self.assertNotIn(hashlib.sha256(previous.read_bytes()).hexdigest()[:16], json.dumps(out, default=str))

        # Cold identity with a fresh linked target also yields no digest.
        _clear_cache()
        target = home.parent.parent / "unique-creds.json"
        target.write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "unique-target-token",
            "refreshToken": "unique-target-refresh",
            "expiresAt": int(time.time() * 1000) + 3600000,
            "scopes": ["user:profile"],
        }}), encoding="utf-8")
        (home / ".credentials.json").unlink()
        (home / ".credentials.json").symlink_to(target)
        self.assertEqual(claude._cache_identity(account, "Work", account["id"])["digest"], "")
        self.assertEqual(claude._account_digest_hint(account), "")
        with mock.patch.object(
            claude.requests, "Session", side_effect=AssertionError("must not use HTTP")
        ):
            cold = claude._fetch_session_usages_uncached([account])
        self.assertIn("_error", cold[0])
        self.assertEqual(cold[0]["identity"]["credential_digest"], "")
        self.assertNotIn(hashlib.sha256(target.read_bytes()).hexdigest()[:16], json.dumps(cold, default=str))

        # A symlinked home is skipped and rejected by the digest helper.
        outside = home.parent.parent / "outside-home"
        outside.mkdir()
        _write_creds(outside)
        linked_home = claude_accounts.CLAUDE_HOMES_DIR / "linked-home"
        linked_home.symlink_to(outside, target_is_directory=True)
        self.assertNotIn(
            "linked-home", [item["id"] for item in claude_accounts.load_saved_accounts()]
        )
        linked_account = {"id": "linked-home", "home": str(linked_home), "path": str(linked_home), "title": "Linked"}
        self.assertEqual(claude._cache_identity(linked_account, "Linked", "linked-home")["digest"], "")
        self.assertEqual(claude._account_digest_hint(linked_account), "")
        with mock.patch.object(
            claude.requests, "Session", side_effect=AssertionError("must not use HTTP")
        ):
            failed = claude._fetch_session_usages_uncached([linked_account])
        self.assertIn("_error", failed[0])
        self.assertEqual(failed[0]["identity"]["credential_digest"], "")


class ClaudeStatusTests(ClaudeWorkerDrainTestCase):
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


class ClaudeCacheInvalidationTests(ClaudeWorkerDrainTestCase):
    def setUp(self) -> None:
        _clear_cache()
        import shutil
        for target in (
            claude_accounts.CLAUDE_HOMES_DIR,
            claude_accounts.CLAUDE_CONFIG_PATH,
            claude_accounts.AMBIENT_CLAUDE_DIR,
        ):
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            elif target.exists():
                target.unlink(missing_ok=True)

    def _seed_success(self, account_home: Path):
        _write_creds(account_home)
        payload = {"five_hour": {"utilization": 32}}
        with mock.patch.object(
            claude.requests, "Session",
            lambda: FakeSession(lambda url, headers: FakeResponse(200, payload)),
        ):
            out = claude.get_claude_usage()
        self.assertNotIn("_error", out[0])
        self.assertEqual(out[0]["five_hour"]["utilization"], 32)
        return out

    def test_logout_and_invalid_replacement_never_serve_cached_usage(self) -> None:
        created = claude_accounts.create_claude_account("Work")
        home = Path(created["home"])
        self._seed_success(home)
        for replacement in (b"{}", b"not json", None):
            if replacement is None:
                (home / ".credentials.json").unlink(missing_ok=True)
            else:
                (home / ".credentials.json").write_bytes(replacement)
            _clear_cache_files_only = None
            # Seed a fresh successful cache before each credential change.
            if replacement is not None:
                _write_creds(home)
                self._seed_success(home)
                (home / ".credentials.json").write_bytes(replacement)
            with mock.patch.object(
                claude.requests, "Session", side_effect=AssertionError("no HTTP")
            ):
                out = claude.get_claude_usage()
            self.assertIn("_error", out[0])
            self.assertNotIn("five_hour", out[0])
            self.assertIn("sign in again with the CLI", out[0]["_error"]["message"])

    def test_cache_match_requires_an_exact_credential_digest(self) -> None:
        cached = [{
            "identity": {
                "plan": "Work",
                "workspace_id": "id",
                "credential_digest": "abcdef",
            }
        }]
        self.assertFalse(claude._cache_matches(cached, [("Work", "id", "")]))
        self.assertFalse(claude._cache_matches(cached, [("Work", "id", "other")]))
        self.assertTrue(claude._cache_matches(cached, [("Work", "id", "abcdef")]))

    def test_cache_file_is_private_and_tightened(self) -> None:
        created = claude_accounts.create_claude_account("Work")
        home = Path(created["home"])
        _write_creds(home)
        with mock.patch.object(
            claude.requests, "Session",
            lambda: FakeSession(lambda url, headers: FakeResponse(200, {"five_hour": {"utilization": 1}})),
        ):
            claude.get_claude_usage()
        cache_files = list(common.CACHE_DIR.glob("claude-home-*.json"))
        self.assertEqual(len(cache_files), 1)
        self.assertEqual(cache_files[0].stat().st_mode & 0o777, 0o600)
        cache_files[0].chmod(0o644)
        with mock.patch.object(
            claude.requests, "Session",
            lambda: FakeSession(lambda url, headers: FakeResponse(200, {"five_hour": {"utilization": 1}})),
        ):
            claude.get_claude_usage()
        self.assertEqual(cache_files[0].stat().st_mode & 0o777, 0o600)


class ClaudeWindowMergeTests(ClaudeWorkerDrainTestCase):
    def test_mixed_flat_and_scoped_windows_keep_primary_gauges(self) -> None:
        usage = {
            "five_hour": {"utilization": 10},
            "seven_day": {"utilization": 20},
            "limits": [{
                "kind": "weekly_scoped",
                "group": "weekly",
                "percent": 30,
                "scope": {"model": {"display_name": "Fable"}},
            }],
        }
        windows = dict(claude.claude_limit_windows(usage))
        self.assertEqual(windows["5h"]["utilization"], 10)
        self.assertEqual(windows["7d"]["utilization"], 20)
        self.assertEqual(windows["Fable 7d"]["percent"], 30)

    def test_flat_only_and_scoped_only_and_equivalent_dedup(self) -> None:
        flat = claude.claude_limit_windows({
            "five_hour": {"utilization": 1}, "seven_day": {"utilization": 2},
        })
        self.assertEqual([label for label, _ in flat], ["5h", "7d"])
        scoped = claude.claude_limit_windows({
            "limits": [{
                "kind": "weekly_scoped", "group": "weekly", "percent": 4,
                "scope": {"model": {"display_name": "Sonnet"}},
            }]
        })
        self.assertEqual([label for label, _ in scoped], ["Sonnet 7d"])
        mixed = claude.claude_limit_windows({
            "five_hour": {"utilization": 1},
            "limits": [{"kind": "session", "percent": 1}],
        })
        self.assertEqual([label for label, _ in mixed], ["5h"])


class ClaudeSuccessfulResponseRedactionTests(ClaudeWorkerDrainTestCase):
    def setUp(self) -> None:
        _clear_cache()

    def test_successful_response_with_credential_echo_is_sanitized_before_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            homes = Path(tmp) / "claude-homes"
            with mock.patch.object(claude_accounts, "CLAUDE_HOMES_DIR", homes):
                created = claude_accounts.create_claude_account("Work")
                home = Path(created["home"])
                _write_creds(home)
                token = claude_accounts.read_credentials(home)["accessToken"]
                payload = {
                    "five_hour": {"utilization": 12},
                    "debug_token": token,
                    "extra_usage": {"note": token},
                }
                with mock.patch.object(
                    claude.requests, "Session",
                    lambda: FakeSession(lambda url, headers: FakeResponse(200, payload)),
                ):
                    out = claude.get_claude_usage()
                cache_file = next(common.CACHE_DIR.glob("claude-home-*.json"))
                cached = cache_file.read_text(encoding="utf-8")
        self.assertNotIn(token, json.dumps(out, default=str))
        self.assertNotIn(token, cached)
        self.assertNotIn("debug_token", out[0])


class ClaudeAliasSecurityTests(ClaudeWorkerDrainTestCase):
    def setUp(self) -> None:
        _clear_cache()

    def test_symlinked_ambient_credentials_are_rejected_without_http(self) -> None:
        ambient = claude_accounts.AMBIENT_CLAUDE_DIR
        ambient.mkdir(parents=True, exist_ok=True)
        _write_creds(ambient)
        before = (ambient / ".credentials.json").read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            homes = Path(tmp) / "claude-homes"
            home = homes / "owned"
            home.mkdir(parents=True)
            (home / ".credentials.json").symlink_to(ambient / ".credentials.json")
            with mock.patch.object(claude_accounts, "CLAUDE_HOMES_DIR", homes):
                with self.assertRaisesRegex(ValueError, "symbolic link"):
                    claude_accounts.read_credentials(home)
                account = {
                    "id": "owned", "home": str(home), "path": str(home),
                    "title": "Owned", "index": 1, "legacy": {},
                }
                with mock.patch.object(
                    claude.requests, "Session", side_effect=AssertionError("no HTTP")
                ):
                    out = claude._fetch_session_usages_uncached([account])
                self.assertIn("_error", out[0])
                self.assertNotIn("credentials", out[0].get("five_hour", {}))
            self.assertEqual((ambient / ".credentials.json").read_bytes(), before)

    def test_symlinked_home_is_skipped_and_metadata_write_is_refused(self) -> None:
        ambient = claude_accounts.AMBIENT_CLAUDE_DIR
        ambient.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as tmp:
            homes = Path(tmp) / "claude-homes"
            homes.mkdir()
            (homes / "linked").symlink_to(ambient, target_is_directory=True)
            with mock.patch.object(claude_accounts, "CLAUDE_HOMES_DIR", homes):
                self.assertEqual(claude_accounts.load_saved_accounts(homes), [])
            with self.assertRaisesRegex(ValueError, "symbolic link"):
                import cli_accounts
                cli_accounts.write_metadata(homes / "linked", {"title": "x"}, root=homes)
            self.assertFalse((ambient / "account.json").exists())


class ClaudeRestoredRegressionTests(ClaudeWorkerDrainTestCase):
    def setUp(self) -> None:
        _clear_cache()
        import shutil
        for target in (
            claude_accounts.CLAUDE_HOMES_DIR,
            claude_accounts.CLAUDE_CONFIG_PATH,
            claude_accounts.AMBIENT_CLAUDE_DIR,
        ):
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            elif target.exists():
                target.unlink(missing_ok=True)

    def _accounts(self, count: int = 2):
        accounts = []
        for index in range(count):
            created = claude_accounts.create_claude_account(f"A{index + 1}")
            _write_creds(Path(created["home"]))
            accounts.append(claude_accounts.load_saved_accounts(
                Path(created["home"]).parent
            )[-1] if count == 1 else None)
        if count == 1:
            return accounts
        return claude_accounts.load_saved_accounts()

    def test_timeout_card_keeps_workspace_and_digest_identity(self) -> None:
        accounts = []
        for index in range(2):
            created = claude_accounts.create_claude_account(f"A{index + 1}")
            _write_creds(Path(created["home"]))
            accounts.append(created)
        loaded = claude_accounts.load_saved_accounts()
        release = threading.Event()

        def fake_fetch(account, deadline):
            if account["title"] == "Work":
                release.wait(5)
            credential = claude_accounts.read_credentials(Path(account["home"]))
            return {"five_hour": {"utilization": 10}}, credential

        for account in loaded:
            if account["title"] == "A2":
                # Mark the slow account through its metadata title.
                meta = cli_accounts.read_metadata(Path(account["home"]))
                meta["title"] = "Work"
                cli_accounts.write_metadata(Path(account["home"]), meta, root=claude_accounts.CLAUDE_HOMES_DIR)
        loaded = claude_accounts.load_saved_accounts()
        try:
            with mock.patch.object(claude, "_fetch_session_account_usage", side_effect=fake_fetch):
                out = claude._fetch_session_usages_uncached(loaded, deadline_seconds=0.3)
        finally:
            release.set()
        self.assertEqual(len(out), 2)
        self.assertNotIn("_error", out[0])
        self.assertIn("_error", out[1])
        self.assertIn("timed out", out[1]["_error"]["message"])
        self.assertEqual(out[1]["identity"]["workspace_id"], loaded[1]["card_id"] or loaded[1]["id"])
        expected_digest = claude_accounts.read_credentials(Path(loaded[1]["home"]))["_digest"]
        self.assertEqual(out[1]["identity"]["credential_digest"], expected_digest)
        self.assertEqual(out[1]["identity"]["key_fingerprint"], loaded[1]["id"])

    def test_queued_accounts_never_start_after_deadline_and_repeated_refreshes_share(self) -> None:
        accounts = []
        for index in range(6):
            created = claude_accounts.create_claude_account(f"Q{index + 1}")
            _write_creds(Path(created["home"]))
        loaded = claude_accounts.load_saved_accounts()
        started: list[str] = []
        release = threading.Event()

        def fake_fetch(account, deadline):
            started.append(account["id"])
            release.wait(5)
            return {"five_hour": {"utilization": 1}}, claude_accounts.read_credentials(Path(account["home"]))

        try:
            with mock.patch.object(claude, "_fetch_session_account_usage", side_effect=fake_fetch):
                first = claude._fetch_session_usages_uncached(loaded, deadline_seconds=0.25)
                second = claude._fetch_session_usages_uncached(loaded, deadline_seconds=0.25)
                self.assertEqual(len(first), 6)
                self.assertEqual(len(second), 6)
                self.assertLessEqual(len(started), claude.MAX_CONCURRENT_ACCOUNT_FETCHES)
                time.sleep(0.15)
                self.assertLessEqual(len(started), claude.MAX_CONCURRENT_ACCOUNT_FETCHES)
        finally:
            release.set()

    def test_held_cache_marker_keeps_healthy_card(self) -> None:
        created = []
        for index in range(2):
            account = claude_accounts.create_claude_account(f"L{index + 1}")
            _write_creds(Path(account["home"]))
            created.append(account)
        loaded = claude_accounts.load_saved_accounts()
        titles = claude.claude_account_titles(loaded)
        ids = claude._claude_workspace_ids(loaded)
        release = threading.Event()
        for account, title, workspace_id in zip(loaded, titles, ids):
            name = claude._account_cache_name(account, title, workspace_id)
            (common.CACHE_DIR).mkdir(parents=True, exist_ok=True)
            (common.CACHE_DIR / f"{name}.updating").touch()

        def fake_fetch(account, deadline):
            if account["title"] == "L2":
                release.wait(5)
            return {"five_hour": {"utilization": 10}}, claude_accounts.read_credentials(Path(account["home"]))

        try:
            with mock.patch.object(common, "ACTIVE_PROVIDER_TIMEOUT", 0.5),                     mock.patch.object(claude, "_fetch_session_account_usage", side_effect=fake_fetch):
                out = claude._get_session_usages(loaded)
        finally:
            release.set()
        self.assertNotIn("_error", out[0])
        self.assertIn("_error", out[1])

    def test_worker_start_failure_leaves_no_registry_entry(self) -> None:
        created = claude_accounts.create_claude_account("W")
        _write_creds(Path(created["home"]))
        account = claude_accounts.load_saved_accounts()[0]
        class BadThread:
            def __init__(self, *args, **kwargs):
                pass
            def start(self):
                raise RuntimeError("thread failed")
        with mock.patch.object(claude.threading, "Thread", BadThread):
            with self.assertRaises(RuntimeError):
                claude._start_account_fetch_locked("k", account, time.monotonic() + 1)
        self.assertNotIn("k", claude._ACCOUNT_FETCHES)


class ClaudeCommonCachePermissionTests(ClaudeWorkerDrainTestCase):
    def test_clear_cache_ignores_a_marker_removed_after_directory_scan(self) -> None:
        common.CACHE_DIR.mkdir(parents=True, exist_ok=True)
        marker = common.CACHE_DIR / "claude-home-racing.json"
        marker.write_text("[]", encoding="utf-8")
        with mock.patch.object(Path, "unlink", side_effect=FileNotFoundError):
            _clear_cache()

    def test_rewriting_a_permissive_cache_makes_it_private(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            cache = cache_dir / "claude-home-test.json"
            cache.write_text("[]", encoding="utf-8")
            os.chmod(cache, 0o664)
            with mock.patch.object(common, "CACHE_DIR", cache_dir):
                common.get_cached_or_fetch("claude-home-test", lambda: ["x"], ttl=0)
            self.assertEqual(cache.stat().st_mode & 0o777, 0o600)

    def test_cache_hit_tightens_a_loose_cache_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            cache = cache_dir / "claude-home-hit.json"
            cache.write_text("[]", encoding="utf-8")
            os.chmod(cache, 0o664)
            with mock.patch.object(common, "CACHE_DIR", cache_dir):
                common.get_cached_or_fetch("claude-home-hit", lambda: ["x"], ttl=60)
            self.assertEqual(cache.stat().st_mode & 0o777, 0o600)

    def test_untightenable_loose_cache_is_not_reused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            cache = cache_dir / "claude-home-loose.json"
            cache.write_text(json.dumps(["old"]), encoding="utf-8")
            os.chmod(cache, 0o664)
            with mock.patch.object(common, "CACHE_DIR", cache_dir), \
                    mock.patch.object(common.os, "chmod", side_effect=PermissionError("denied")):
                data = common.get_cached_or_fetch("claude-home-loose", lambda: ["new"], ttl=60)
            self.assertEqual(data, ["new"])
            self.assertEqual(cache.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(cache.read_text(encoding="utf-8")), ["new"])

    def test_failed_fchmod_does_not_write_sensitive_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            cache = cache_dir / "claude-home-fchmod.json"
            cache.write_text("old", encoding="utf-8")
            os.chmod(cache, 0o664)
            with mock.patch.object(common, "CACHE_DIR", cache_dir), \
                    mock.patch.object(common.os, "fchmod", side_effect=OSError("no fchmod")):
                data = common.get_cached_or_fetch("claude-home-fchmod", lambda: ["secret"], ttl=0)
            self.assertEqual(data, ["secret"])
            self.assertEqual(cache.read_text(encoding="utf-8"), "old")

    def test_serialization_failure_does_not_double_close_descriptor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            cache = cache_dir / "claude-home-write.json"
            events: list[tuple[str, int]] = []
            real_open = os.open
            real_close = os.close

            def track_open(path, flags, mode=0o777):
                descriptor = real_open(path, flags, mode)
                if Path(path) == cache:
                    events.append(("open", descriptor))
                return descriptor

            def track_close(descriptor: int) -> None:
                events.append(("close", descriptor))
                real_close(descriptor)

            with mock.patch.object(common, "CACHE_DIR", cache_dir), \
                    mock.patch.object(common.json, "dump", side_effect=OSError("disk full")), \
                    mock.patch.object(common.os, "open", side_effect=track_open), \
                    mock.patch.object(common.os, "close", side_effect=track_close):
                data = common.get_cached_or_fetch("claude-home-write", lambda: ["x"], ttl=0)
            self.assertEqual(data, ["x"])
            opens = [index for index, (kind, _fd) in enumerate(events) if kind == "open"]
            self.assertTrue(opens)
            self.assertFalse(any(kind == "close" for kind, _fd in events[opens[0] + 1:]))


if __name__ == "__main__":
    unittest.main()
