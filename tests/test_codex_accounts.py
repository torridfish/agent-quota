"""Codex per-account CLI config directories: migration, auth modes, refresh, safety."""

import base64
import hashlib
import json
import multiprocessing
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import codex_accounts
import common
import providers.codex as codex
from agent_quota import _Provider, _plan_codex, _user_codex, fetch_one
from tests.isolated_home import IsolatedHome


_HOME = IsolatedHome()
setUpModule = _HOME.start
tearDownModule = _HOME.stop


def _clear_cache():
    if common.CACHE_DIR.exists():
        for item in common.CACHE_DIR.iterdir():
            if item.is_file():
                item.unlink()


def _jwt(payload: dict) -> str:
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJub25lIn0.{encoded}.sig"


def _write_auth(home: Path, payload: dict):
    (home / "auth.json").write_text(json.dumps(payload), encoding="utf-8")


def _oauth_auth(access="test-access-token", refresh="test-refresh-token",
                account_id="acc-1", expires_at=None):
    token = access
    if expires_at is not None:
        token = _jwt({"exp": int(expires_at / 1000), "chatgpt_account_id": account_id or ""})
    tokens = {"access_token": token, "refresh_token": refresh}
    if account_id is not None:
        tokens["account_id"] = account_id
    return {"tokens": tokens}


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


class CodexMigrationTests(unittest.TestCase):
    def test_legacy_conf_becomes_directories_with_old_card_ids(self) -> None:
        with tempfile_dir() as tmp:
            root = Path(tmp)
            conf = root / "codex.conf"
            conf.write_text(
                "CODEX_ACCESS_TOKEN_1=tok-old-secret\n"
                "CODEX_REFRESH_TOKEN_1=r-old-secret\n"
                "CODEX_TITLE_1=Work\n"
                "CODEX_ID_1=stable-work-id\n"
                "CODEX_ACCESS_TOKEN_2=t2\nCODEX_TITLE_2=Home\n",
                encoding="utf-8",
            )
            before = conf.read_bytes()
            with mock.patch.object(codex_accounts, "CODEX_HOMES_DIR", root / "codex-homes"):
                accounts = codex_accounts.load_saved_accounts()
                layout = codex_accounts.layout_accounts(accounts)
            self.assertEqual(len(accounts), 2)
            self.assertEqual(
                [entry["workspaceId"] for entry in layout],
                ["stable-work-id", codex_accounts.key_fingerprint("t2")],
            )
            for account in accounts:
                home = Path(account["home"])
                self.assertTrue(home.is_dir())
                self.assertFalse((home / "auth.json").exists())
                self.assertNotIn("tok-old-secret", str(account))
                self.assertNotIn("tok-old-secret", (home / "account.json").read_text())
            self.assertEqual(conf.read_bytes(), before)

    def test_migration_card_keeps_id_after_cli_login(self) -> None:
        with tempfile_dir() as tmp:
            root = Path(tmp)
            conf = root / "codex.conf"
            conf.write_text("CODEX_ACCESS_TOKEN_1=t\nCODEX_TITLE_1=Work\nCODEX_ID_1=my-id\n")
            homes = root / "codex-homes"
            with mock.patch.object(codex_accounts, "CODEX_HOMES_DIR", homes):
                accounts = codex_accounts.load_saved_accounts()
                with mock.patch.object(
                    codex.requests, "Session", side_effect=AssertionError("no HTTP")
                ):
                    out = codex._fetch_codex_account_usages_uncached(accounts)
                self.assertIn("migrated from codex.conf", out[0]["_error"]["message"])
                self.assertIn("sign in again with the CLI", out[0]["_error"]["message"])
                self.assertEqual(out[0]["identity"]["workspace_id"], "my-id")
                _write_auth(Path(accounts[0]["home"]), _oauth_auth())
                with mock.patch.object(
                    codex.requests, "Session",
                    lambda: FakeSession(
                        lambda url, headers: FakeResponse(200, {"plan_type": "plus"})
                    ),
                ):
                    out2 = codex._fetch_codex_account_usages_uncached(accounts)
                self.assertNotIn("_error", out2[0])
                self.assertEqual(out2[0]["identity"]["workspace_id"], "my-id")
                self.assertEqual(codex_accounts.account_ids(codex_accounts.load_saved_accounts()), ["my-id"])


class CodexCredentialTests(unittest.TestCase):
    def test_oauth_fields_and_jwt_account_fallback(self) -> None:
        with tempfile_dir() as tmp:
            home = Path(tmp)
            token = _jwt({"chatgpt_account_id": "from-jwt", "exp": 4102444800})
            _write_auth(home, {"tokens": {"accessToken": token, "refreshToken": "r"}})
            auth = codex_accounts.read_auth_json(home)
            self.assertEqual(auth["mode"], "oauth")
            self.assertEqual(auth["account_id"], "from-jwt")
            self.assertEqual(auth["expires_at"], 4102444800000)
            self.assertEqual(auth["refresh_token"], "r")

    def test_api_key_pat_and_unknown_modes_are_distinguished(self) -> None:
        with tempfile_dir() as tmp:
            home = Path(tmp)
            _write_auth(home, {"OPENAI_API_KEY": "sk-secret"})
            self.assertEqual(codex_accounts.read_auth_json(home)["mode"], "api_key")
            _write_auth(home, {"personal_access_token": "pat-secret"})
            self.assertEqual(codex_accounts.read_auth_json(home)["mode"], "pat")
            _write_auth(home, {"personalAccessToken": "pat-secret"})
            self.assertEqual(codex_accounts.read_auth_json(home)["mode"], "pat")
            _write_auth(home, {"other": True})
            self.assertEqual(codex_accounts.read_auth_json(home)["mode"], "unknown")

    def test_errors_are_controlled_and_do_not_echo_credentials(self) -> None:
        with tempfile_dir() as tmp:
            home = Path(tmp)
            with self.assertRaisesRegex(ValueError, "not signed in"):
                codex_accounts.read_auth_json(home)
            (home / "auth.json").write_text('{"tokens": {"access_token": "secret-x"', encoding="utf-8")
            with self.assertRaises(ValueError) as caught:
                codex_accounts.read_auth_json(home)
            self.assertNotIn("secret-x", str(caught.exception))

    def test_non_oauth_modes_never_call_wham(self) -> None:
        with tempfile_dir() as tmp:
            homes = Path(tmp) / "codex-homes"
            with mock.patch.object(codex_accounts, "CODEX_HOMES_DIR", homes):
                created = codex_accounts.create_codex_account("Key")
                _write_auth(Path(created["home"]), {"OPENAI_API_KEY": "sk-secret"})
                accounts = codex_accounts.load_saved_accounts(homes)
                with mock.patch.object(
                    codex.requests, "Session", side_effect=AssertionError("no HTTP")
                ):
                    out = codex._fetch_codex_account_usages_uncached(accounts)
            self.assertIn("OpenAI API key", out[0]["_error"]["message"])
            self.assertIn("Only ChatGPT OAuth", out[0]["_error"]["message"])
            self.assertNotIn("sk-secret", json.dumps(out, default=str))


class CodexFetchTests(unittest.TestCase):
    def setUp(self) -> None:
        _clear_cache()
        import shutil
        for path in (
            codex_accounts.CODEX_HOMES_DIR,
            codex_accounts.CODEX_CONFIG_PATH.parent / "codex.conf",
            codex_accounts.AMBIENT_CODEX_DIR,
        ):
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            elif path.exists():
                path.unlink(missing_ok=True)

    def test_fetches_wham_usage_with_account_header(self) -> None:
        with tempfile_dir() as tmp:
            homes = Path(tmp) / "codex-homes"
            with mock.patch.object(codex_accounts, "CODEX_HOMES_DIR", homes):
                created = codex_accounts.create_codex_account("Work")
                _write_auth(Path(created["home"]), _oauth_auth(account_id="acc-9"))
                accounts = codex_accounts.load_saved_accounts(homes)
                log = []
                Session = lambda: FakeSession(
                    lambda url, headers: FakeResponse(
                        200,
                        {
                            "plan_type": "plus",
                            "rate_limit": {"primary_window": {
                                "used_percent": 25, "limit_window_seconds": 18000
                            }},
                        },
                    ),
                    log,
                )
                with mock.patch.object(codex.requests, "Session", Session):
                    out = codex._fetch_codex_account_usages_uncached(accounts)
        self.assertEqual(len(log), 1)
        url, headers, _timeout = log[0]
        self.assertEqual(url, "https://chatgpt.com/backend-api/wham/usage")
        self.assertEqual(headers["Authorization"], "Bearer " + _oauth_auth()["tokens"]["access_token"])
        self.assertEqual(headers["ChatGPT-Account-Id"], "acc-9")
        self.assertNotIn("_error", out[0])
        self.assertEqual(out[0]["identity"]["plan"], "Work")
        self.assertTrue(out[0]["identity"]["account"])
        self.assertEqual(out[0]["identity"]["workspace_id"], created["id"])
        self.assertNotIn(_oauth_auth()["tokens"]["access_token"], json.dumps(out, default=str))

    def test_one_failing_account_does_not_hide_healthy_account(self) -> None:
        with tempfile_dir() as tmp:
            homes = Path(tmp) / "codex-homes"
            with mock.patch.object(codex_accounts, "CODEX_HOMES_DIR", homes):
                good = codex_accounts.create_codex_account("Good")
                bad = codex_accounts.create_codex_account("Bad")
                _write_auth(Path(good["home"]), _oauth_auth())
                # Bad has no auth.json.
                accounts = codex_accounts.load_saved_accounts(homes)
                with mock.patch.object(
                    codex.requests, "Session",
                    lambda: FakeSession(lambda url, headers: FakeResponse(200, {"plan_type": "plus"})),
                ):
                    out = codex._fetch_codex_account_usages_uncached(accounts)
        self.assertEqual(len(out), 2)
        self.assertNotIn("_error", out[0])
        self.assertIn("_error", out[1])
        self.assertEqual(out[1]["identity"]["workspace_id"], bad["id"])

    def test_user_own_codex_is_read_only_on_expiry_and_401(self) -> None:
        ambient = codex_accounts.AMBIENT_CODEX_DIR
        ambient.mkdir(parents=True, exist_ok=True)
        _write_auth(ambient, _oauth_auth(expires_at=int(time.time() * 1000) - 1000))
        before = (ambient / "auth.json").read_bytes()
        accounts = codex.load_codex_accounts(homes_dir=Path(tempfile.mkdtemp()) / "empty")
        self.assertTrue(accounts[0]["read_only"])
        with mock.patch.object(
            codex.requests, "Session", side_effect=AssertionError("no HTTP")
        ), mock.patch.object(
            codex.requests, "post", side_effect=AssertionError("no refresh")
        ):
            out = codex._fetch_codex_account_usages_uncached(accounts)
        self.assertIn("sign in again with the CLI", out[0]["_error"]["message"])
        self.assertEqual((ambient / "auth.json").read_bytes(), before)
        # A valid-looking token rejected with 401 must also not be refreshed.
        _write_auth(ambient, _oauth_auth())
        with mock.patch.object(
            codex.requests, "Session",
            lambda: FakeSession(lambda url, headers: FakeResponse(401)),
        ), mock.patch.object(
            codex.requests, "post", side_effect=AssertionError("no refresh")
        ):
            out2 = codex._fetch_codex_account_usages_uncached(accounts)
        self.assertIn("sign in again with the CLI", out2[0]["_error"]["message"])
        self.assertEqual(
            json.loads((ambient / "auth.json").read_text())["tokens"]["access_token"],
            _oauth_auth()["tokens"]["access_token"],
        )

    def test_owned_account_refreshes_on_401_and_persists_under_lock(self) -> None:
        with tempfile_dir() as tmp:
            homes = Path(tmp) / "codex-homes"
            with mock.patch.object(codex_accounts, "CODEX_HOMES_DIR", homes):
                created = codex_accounts.create_codex_account("Work")
                home = Path(created["home"])
                initial = _oauth_auth(account_id="acc-r")
                initial["tokens"]["id_token"] = "old-id-token"
                _write_auth(home, initial)
                accounts = codex_accounts.load_saved_accounts(homes)
                auth_headers = []
                posts = []

                class ScriptSession:
                    def get(self, url, headers=None, timeout=None):
                        auth_headers.append(headers["Authorization"])
                        if headers["Authorization"] == "Bearer " + _oauth_auth()["tokens"]["access_token"]:
                            return FakeResponse(401)
                        return FakeResponse(200, {"plan_type": "plus"})

                def fake_post(url, json=None, timeout=None):
                    posts.append(json)
                    return FakeResponse(200, {
                        "access_token": "fresh-access",
                        "refresh_token": "fresh-refresh",
                        "id_token": "fresh-id-token",
                    })

                with mock.patch.object(codex.requests, "Session", lambda: ScriptSession()), \
                        mock.patch.object(codex.requests, "post", fake_post):
                    out = codex._fetch_codex_account_usages_uncached(accounts)
                saved = json.loads((home / "auth.json").read_text())
                mode = (home / "auth.json").stat().st_mode & 0o777
        self.assertEqual(len(posts), 1)
        self.assertEqual(auth_headers, ["Bearer " + _oauth_auth()["tokens"]["access_token"], "Bearer fresh-access"])
        self.assertNotIn("_error", out[0])
        self.assertEqual(saved["tokens"]["access_token"], "fresh-access")
        self.assertEqual(saved["tokens"]["refresh_token"], "fresh-refresh")
        self.assertEqual(saved["tokens"]["id_token"], "fresh-id-token")
        self.assertEqual(saved["tokens"]["account_id"], "acc-r")
        self.assertEqual(mode, 0o600)

    def test_two_threads_never_exchange_the_same_refresh_token_twice(self) -> None:
        with tempfile_dir() as tmp:
            homes = Path(tmp) / "codex-homes"
            with mock.patch.object(codex_accounts, "CODEX_HOMES_DIR", homes):
                created = codex_accounts.create_codex_account("Work")
                home = Path(created["home"])
                _write_auth(home, _oauth_auth(account_id="acc-r"))
                accounts = codex_accounts.load_saved_accounts(homes)
                calls = []
                entered = threading.Event()
                release = threading.Event()

                def exchange(token):
                    calls.append(token)
                    entered.set()
                    release.wait(2)
                    return "fresh-access", "fresh-refresh"

                snapshot1 = dict(accounts[0], access_token=_oauth_auth()["tokens"]["access_token"],
                                refresh_token=_oauth_auth()["tokens"]["refresh_token"])
                snapshot2 = dict(snapshot1)
                results = []
                t1 = threading.Thread(
                    target=lambda: results.append(codex_accounts.refresh_saved_account(snapshot1, exchange))
                )
                t1.start()
                self.assertTrue(entered.wait(2))
                t2 = threading.Thread(
                    target=lambda: results.append(codex_accounts.refresh_saved_account(snapshot2, exchange))
                )
                t2.start()
                time.sleep(0.1)
                release.set()
                t1.join(3)
                t2.join(3)
        self.assertEqual(calls, [_oauth_auth()["tokens"]["refresh_token"]])
        self.assertEqual(len(results), 2)
        self.assertTrue(all(result["access_token"] == "fresh-access" for result in results))

    def test_refresh_deferred_when_deadline_cannot_fit_without_exchange(self) -> None:
        with tempfile_dir() as tmp:
            homes = Path(tmp) / "codex-homes"
            with mock.patch.object(codex_accounts, "CODEX_HOMES_DIR", homes):
                created = codex_accounts.create_codex_account("Work")
                home = Path(created["home"])
                _write_auth(home, _oauth_auth())
                accounts = codex_accounts.load_saved_accounts(homes)
                snapshot = dict(accounts[0], access_token=_oauth_auth()["tokens"]["access_token"],
                                refresh_token=_oauth_auth()["tokens"]["refresh_token"])
                calls = []
                with self.assertRaises(codex_accounts.CodexRefreshDeferred):
                    codex_accounts.refresh_saved_account(
                        snapshot,
                        lambda token: (calls.append(token), ("a", "r"))[1],
                        deadline=time.monotonic() + 1.0,
                    )
        self.assertEqual(calls, [])

    def test_refresh_cas_does_not_overwrite_another_writer(self) -> None:
        with tempfile_dir() as tmp:
            homes = Path(tmp) / "codex-homes"
            with mock.patch.object(codex_accounts, "CODEX_HOMES_DIR", homes):
                created = codex_accounts.create_codex_account("Work")
                home = Path(created["home"])
                _write_auth(home, _oauth_auth())
                accounts = codex_accounts.load_saved_accounts(homes)
                snapshot = dict(accounts[0], access_token=_oauth_auth()["tokens"]["access_token"],
                                refresh_token=_oauth_auth()["tokens"]["refresh_token"])
                def exchange(token):
                    # Simulate an external CLI rewriting auth.json while the
                    # exchange is in flight (no lock held by it).
                    _write_auth(home, _oauth_auth(access="external-new", refresh="external-refresh"))
                    return "ours-access", "ours-refresh"
                result = codex_accounts.refresh_saved_account(snapshot, exchange)
                saved = json.loads((home / "auth.json").read_text())
        self.assertEqual(result["access_token"], "external-new")
        self.assertEqual(saved["tokens"]["access_token"], "external-new")

    def test_secret_bearing_exceptions_never_reach_cache_or_json(self) -> None:
        with tempfile_dir() as tmp:
            homes = Path(tmp) / "codex-homes"
            with mock.patch.object(codex_accounts, "CODEX_HOMES_DIR", homes):
                created = codex_accounts.create_codex_account("Work")
                _write_auth(Path(created["home"]), _oauth_auth())
                accounts = codex_accounts.load_saved_accounts(homes)
                class Boom(Exception):
                    pass
                def raising_session():
                    raise Boom("Bearer access-token-123 token=leak")
                with mock.patch.object(codex.requests, "Session", raising_session):
                    out = codex._fetch_codex_account_usages_uncached(accounts)
        encoded = json.dumps(out, default=str)
        self.assertNotIn(_oauth_auth()["tokens"]["access_token"], encoded)
        self.assertNotIn("leak", encoded)
        self.assertIn("_error", out[0])

    def test_unexpected_refresh_exception_does_not_leak_token(self) -> None:
        with tempfile_dir() as tmp:
            homes = Path(tmp) / "codex-homes"
            with mock.patch.object(codex_accounts, "CODEX_HOMES_DIR", homes):
                created = codex_accounts.create_codex_account("Work")
                home = Path(created["home"])
                _write_auth(home, _oauth_auth())
                accounts = codex_accounts.load_saved_accounts(homes)
                snapshot = dict(accounts[0], access_token=_oauth_auth()["tokens"]["access_token"],
                                refresh_token=_oauth_auth()["tokens"]["refresh_token"])
                with self.assertRaises(codex_accounts.CodexAccountError) as caught:
                    codex_accounts.refresh_saved_account(
                        snapshot, lambda token: (_ for _ in ()).throw(RuntimeError(f"refresh {token}"))
                    )
        self.assertNotIn(_oauth_auth()["tokens"]["refresh_token"], str(caught.exception))

    def test_cache_identity_is_per_directory_and_changes_with_credentials(self) -> None:
        with tempfile_dir() as tmp:
            homes = Path(tmp) / "codex-homes"
            with mock.patch.object(codex_accounts, "CODEX_HOMES_DIR", homes):
                a = codex_accounts.create_codex_account("A")
                b = codex_accounts.create_codex_account("B")
                _write_auth(Path(a["home"]), _oauth_auth())
                _write_auth(Path(b["home"]), _oauth_auth(account_id="acc-2"))
                accounts = codex_accounts.load_saved_accounts(homes)
                titles = codex.account_titles(accounts)
                ids = codex.account_ids(accounts)
                names = [
                    codex._account_cache_name(account, title, account_id)
                    for account, title, account_id in zip(accounts, titles, ids)
                ]
                self.assertEqual(len(set(names)), 2)
                self.assertNotIn("chrome", names[0])
                first_digest = codex._account_digest(accounts[0])
                _write_auth(Path(a["home"]), _oauth_auth(access="new-access"))
                accounts2 = codex_accounts.load_saved_accounts(homes)
                self.assertNotEqual(first_digest, codex._account_digest(accounts2[0]))
                cached = [{
                    "identity": {
                        "account_title": "A",
                        "workspace_id": ids[0],
                        "credential_digest": first_digest,
                    }
                }]
                self.assertFalse(
                    codex._cache_matches(cached, [("A", ids[0], codex._account_digest(accounts2[0]))])
                )


def _child_refresh_worker(home_str, token, started_path, release_path, queue):
    try:
        home = Path(home_str)
        account = {
            "id": home.name,
            "home": str(home),
            "path": str(home),
            "title": home.name,
            "access_token": "old-access",
            "refresh_token": token,
        }

        def exchange(refresh_token):
            Path(started_path).write_text("started", encoding="utf-8")
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not Path(release_path).exists():
                time.sleep(0.02)
            return "child-access", "child-refresh"

        updated = codex_accounts.refresh_saved_account(account, exchange)
        queue.put(("ok", updated["access_token"] if updated else None))
    except Exception as error:
        queue.put(("error", type(error).__name__))


class CodexFindingsRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        _clear_cache()
        import shutil
        for target in (
            codex_accounts.CODEX_HOMES_DIR,
            codex_accounts.CODEX_CONFIG_PATH.parent / "codex.conf",
            codex_accounts.AMBIENT_CODEX_DIR,
        ):
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            elif target.exists():
                target.unlink(missing_ok=True)
        reservations = codex_accounts.toml_edit.lock_dir().parent / "refresh-reservations"
        if reservations.is_dir():
            shutil.rmtree(reservations, ignore_errors=True)

    def _make_accounts(self, count: int, access="access-token", refresh="refresh-token", token_per_account=False):
        accounts = []
        for index in range(count):
            created = codex_accounts.create_codex_account(f"A{index + 1}")
            _write_auth(
                Path(created["home"]),
                _oauth_auth(
                    access=access if not token_per_account else f"{access}-{index}",
                    refresh=refresh if not token_per_account else f"{refresh}-{index}",
                    account_id=f"acc-{index}",
                ),
            )
        return codex_accounts.load_saved_accounts()

    def test_four_simultaneous_cache_misses_all_reach_requests(self) -> None:
        accounts = self._make_accounts(4)
        barrier = threading.Barrier(4, timeout=3)
        calls = []

        def fake_fetch(account, **kwargs):
            calls.append(account["id"])
            barrier.wait()
            return {"plan_type": "plus"}, {"digest": codex._account_digest(account)}

        with mock.patch.object(codex, "_fetch_codex_account_usage_uncached", side_effect=fake_fetch):
            out = codex.get_codex_account_usages(accounts)
        self.assertEqual(len(calls), 4)
        self.assertEqual(len(out), 4)
        self.assertTrue(all("_error" not in item for item in out))

    def test_one_slow_account_keeps_healthy_cards(self) -> None:
        accounts = self._make_accounts(4, token_per_account=True)
        release = threading.Event()
        entered = threading.Event()

        def fake_fetch(account, **kwargs):
            if account["id"] == accounts[2]["id"]:
                entered.set()
                release.wait(5)
            return {"plan_type": "plus"}, {"digest": codex._account_digest(account)}

        try:
            with mock.patch.object(codex, "_fetch_codex_account_usage_uncached", side_effect=fake_fetch):
                out = codex._fetch_codex_account_usages_uncached(accounts, deadline_seconds=0.3)
        finally:
            release.set()
        self.assertEqual(len(out), 4)
        healthy = [item for item in out if "_error" not in item]
        failed = [item for item in out if "_error" in item]
        self.assertEqual(len(healthy), 3)
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["identity"]["workspace_id"], accounts[2]["id"])
        self.assertIn("did not finish in time", failed[0]["_error"]["message"])

    def test_cross_directory_same_token_defers_second_exchange(self) -> None:
        accounts = self._make_accounts(2, access="old-access", refresh="shared-refresh")
        first, second = accounts[0], accounts[1]
        for account in accounts:
            snap = dict(account, access_token="old-access", refresh_token="shared-refresh")
            account.update(snap)
        entered = threading.Event()
        release = threading.Event()
        calls = []

        def exchange(token):
            calls.append(token)
            entered.set()
            release.wait(3)
            return "fresh-access", "fresh-refresh"

        results = []

        def run_first():
            results.append(codex_accounts.refresh_saved_account(first, exchange))

        thread = threading.Thread(target=run_first)
        thread.start()
        self.assertTrue(entered.wait(2))
        try:
            with self.assertRaises(codex_accounts.CodexRefreshDeferred):
                codex_accounts.refresh_saved_account(second, lambda token: calls.append("second"))
        finally:
            release.set()
            thread.join(3)
        self.assertEqual(calls, ["shared-refresh"])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["access_token"], "fresh-access")

    def test_cross_process_same_token_defers_second_exchange(self) -> None:
        if "fork" not in multiprocessing.get_all_start_methods():
            self.skipTest("fork not available")
        accounts = self._make_accounts(2, access="old-access", refresh="shared-refresh")
        first, second = accounts[0], accounts[1]
        for account in accounts:
            account.update(access_token="old-access", refresh_token="shared-refresh")
        with tempfile_dir() as tmp:
            root = Path(tmp)
            started = root / "started"
            release_flag = root / "release"
            ctx = multiprocessing.get_context("fork")
            queue = ctx.Queue()
            process = ctx.Process(
                target=_child_refresh_worker,
                args=(first["home"], "shared-refresh", str(started), str(release_flag), queue),
            )
            process.start()
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and not started.exists():
                time.sleep(0.02)
            self.assertTrue(started.exists())
            parent_calls = []
            try:
                with self.assertRaises(codex_accounts.CodexRefreshDeferred):
                    codex_accounts.refresh_saved_account(
                        second, lambda token: parent_calls.append(token)
                    )
            finally:
                release_flag.write_text("go", encoding="utf-8")
                process.join(5)
                if process.is_alive():
                    process.terminate()
                    process.join(2)
            self.assertEqual(parent_calls, [])
            self.assertEqual(process.exitcode, 0)
            self.assertEqual(queue.get(timeout=2), ("ok", "child-access"))

    def test_abandoned_reservation_is_reclaimed(self) -> None:
        accounts = self._make_accounts(1, access="old-access", refresh="shared-refresh")
        account = dict(accounts[0], access_token="old-access", refresh_token="shared-refresh")
        reservation = codex_accounts._reservation_path("shared-refresh")
        reservation.parent.mkdir(parents=True, exist_ok=True)
        reservation.write_text(json.dumps({
            "pid": 999999999, "started": time.time() - 3600, "owner": "dead",
        }), encoding="utf-8")
        calls = []
        updated = codex_accounts.refresh_saved_account(
            account, lambda token: (calls.append(token), ("fresh", "rotated"))[1]
        )
        self.assertEqual(calls, ["shared-refresh"])
        self.assertEqual(updated["access_token"], "fresh")
        self.assertFalse(reservation.exists())

    def test_refresh_refuses_when_account_id_changes_during_exchange(self) -> None:
        accounts = self._make_accounts(1, access="old-access", refresh="shared-refresh")
        account = dict(accounts[0], access_token="old-access", refresh_token="shared-refresh")
        home = Path(account["home"])
        before = (home / "auth.json").read_bytes()

        def exchange(token):
            meta = codex_accounts.cli_accounts.read_metadata(home)
            meta["id"] = "replaced-id"
            codex_accounts.cli_accounts.write_metadata(home, meta, root=codex_accounts.CODEX_HOMES_DIR)
            return "fresh", "rotated"

        result = codex_accounts.refresh_saved_account(account, exchange)
        self.assertIsNone(result)
        self.assertEqual((home / "auth.json").read_bytes(), before)

    def test_successful_response_token_echo_is_redacted_before_cache(self) -> None:
        accounts = self._make_accounts(1, access="echo-access-secret", refresh="echo-refresh-secret")
        account = accounts[0]
        token = _oauth_auth(access="echo-access-secret")["tokens"]["access_token"]
        payload = {
            "plan_type": "plus",
            "email": token,
            "rate_limit": {"primary_window": {"used_percent": 5}},
            "debug": token,
        }
        with mock.patch.object(
            codex.requests, "Session",
            lambda: FakeSession(lambda url, headers: FakeResponse(200, payload)),
        ):
            out = codex.get_codex_account_usages(accounts)
        cache_text = "".join(
            path.read_text(encoding="utf-8") for path in common.CACHE_DIR.glob("codex-home-*.json")
        )
        self.assertNotIn(token, json.dumps(out, default=str))
        self.assertNotIn(token, cache_text)
        self.assertNotIn("debug", out[0])

    def test_symlinked_ambient_auth_is_rejected_without_exchange(self) -> None:
        ambient = codex_accounts.AMBIENT_CODEX_DIR
        ambient.mkdir(parents=True, exist_ok=True)
        _write_auth(ambient, _oauth_auth(access="ambient-access", refresh="ambient-refresh", account_id="ambient"))
        before = (ambient / "auth.json").read_bytes()
        created = codex_accounts.create_codex_account("Owned")
        home = Path(created["home"])
        (home / "auth.json").unlink(missing_ok=True)
        (home / "auth.json").symlink_to(ambient / "auth.json")
        accounts = codex_accounts.load_saved_accounts()
        with mock.patch.object(codex.requests, "Session", side_effect=AssertionError("no HTTP")), \
                mock.patch.object(codex.requests, "post", side_effect=AssertionError("no refresh")):
            out = codex._fetch_codex_account_usages_uncached(accounts)
        self.assertIn("_error", out[0])
        self.assertNotIn("ambient-access", json.dumps(out, default=str))
        self.assertEqual((ambient / "auth.json").read_bytes(), before)
        with self.assertRaises(codex_accounts.CodexAccountError):
            codex_accounts.refresh_saved_account(
                dict(accounts[0], access_token="ambient-access", refresh_token="ambient-refresh"),
                lambda token: (_ for _ in ()).throw(AssertionError("must not exchange")),
            )
        self.assertEqual((ambient / "auth.json").read_bytes(), before)

    def test_symlinked_owned_home_is_skipped_and_not_written(self) -> None:
        ambient = codex_accounts.AMBIENT_CODEX_DIR
        ambient.mkdir(parents=True, exist_ok=True)
        _write_auth(ambient, _oauth_auth(access="ambient-access", refresh="ambient-refresh"))
        homes = codex_accounts.CODEX_HOMES_DIR
        homes.mkdir(parents=True, exist_ok=True)
        (homes / "linked").symlink_to(ambient, target_is_directory=True)
        self.assertEqual(codex_accounts.load_saved_accounts(homes), [])
        with self.assertRaisesRegex(ValueError, "symbolic link"):
            codex_accounts.cli_accounts.write_metadata(homes / "linked", {"title": "x"}, root=homes)
        self.assertFalse((ambient / "account.json").exists())

    def test_refresh_refuses_when_metadata_is_removed_during_exchange(self) -> None:
        accounts = self._make_accounts(1, access="old-access", refresh="shared-refresh")
        account = dict(accounts[0], access_token="old-access", refresh_token="shared-refresh")
        home = Path(account["home"])
        before = (home / "auth.json").read_bytes()

        def exchange(token):
            (home / "account.json").unlink()
            return "fresh", "rotated"

        result = codex_accounts.refresh_saved_account(account, exchange)
        self.assertIsNone(result)
        self.assertEqual((home / "auth.json").read_bytes(), before)

    def test_nested_unrecognized_response_fields_are_dropped_from_cache(self) -> None:
        accounts = self._make_accounts(1, access="active-access", refresh="active-refresh")
        payload = {
            "plan_type": "plus",
            "email": "user@example.com",
            "rate_limit": {
                "primary_window": {
                    "used_percent": 5,
                    "limit_window_seconds": 18000,
                    "debug": "unrelated-synthetic-secret",
                },
                "secondary_window": {
                    "used_percent": 6,
                    "limit_window_seconds": 604800,
                    "debug": "unrelated-synthetic-secret-2",
                },
                "debug": "unrelated-synthetic-secret-3",
            },
            "credits": {"has_credits": True, "balance": "3", "debug": "unrelated-synthetic-secret-4"},
            "spend_control": {
                "individual_limit": {
                    "limit": "10", "remaining": "5", "remaining_percent": 50,
                    "debug": "unrelated-synthetic-secret-5",
                },
                "debug": "unrelated-synthetic-secret-6",
            },
            "additional_rate_limits": [{
                "limit_name": "Codex",
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 1,
                        "debug": "unrelated-synthetic-secret-7",
                    }
                },
                "debug": "unrelated-synthetic-secret-8",
            }],
        }
        with mock.patch.object(
            codex.requests, "Session",
            lambda: FakeSession(lambda url, headers: FakeResponse(200, payload)),
        ):
            out = codex.get_codex_account_usages(accounts)
        cache_text = "".join(
            path.read_text(encoding="utf-8") for path in common.CACHE_DIR.glob("codex-home-*.json")
        )
        encoded = json.dumps(out, default=str) + cache_text
        self.assertNotIn("unrelated-synthetic-secret", encoded)
        self.assertEqual(out[0]["rate_limit"]["primary_window"]["used_percent"], 5)
        self.assertEqual(out[0]["plan_type"], "plus")

    def test_linked_credential_and_home_are_rejected_for_cache_identity(self) -> None:
        accounts = self._make_accounts(1, access="cached-access", refresh="cached-refresh")
        account = accounts[0]
        home = Path(account["home"])
        with mock.patch.object(
            codex.requests, "Session",
            lambda: FakeSession(lambda url, headers: FakeResponse(
                200, {"plan_type": "plus", "rate_limit": {"primary_window": {"used_percent": 32}}}
            )),
        ):
            warm = codex.get_codex_account_usages(accounts)
        self.assertEqual(warm[0]["rate_limit"]["primary_window"]["used_percent"], 32)
        previous = home.parent.parent / "previous-auth.json"
        previous.write_bytes((home / "auth.json").read_bytes())
        (home / "auth.json").unlink()
        (home / "auth.json").symlink_to(previous)
        with mock.patch.object(
            codex.requests, "Session", side_effect=AssertionError("must not use HTTP")
        ):
            out = codex.get_codex_account_usages(accounts)
        self.assertIn("_error", out[0])
        self.assertNotIn("rate_limit", out[0])
        self.assertEqual(codex._account_digest(account), "")
        self.assertNotIn(hashlib.sha256(previous.read_bytes()).hexdigest()[:16], json.dumps(out, default=str))

        # Cold identity: a fresh linked file must never expose its target hash.
        _clear_cache()
        target = home.parent.parent / "unique-target.json"
        target.write_text(json.dumps(_oauth_auth(access="unique-target-token", refresh="unique-target-refresh")), encoding="utf-8")
        (home / "auth.json").unlink()
        (home / "auth.json").symlink_to(target)
        self.assertEqual(codex._account_digest(account), "")
        with mock.patch.object(
            codex.requests, "Session", side_effect=AssertionError("must not use HTTP")
        ):
            cold = codex._fetch_codex_account_usages_uncached([account])
        self.assertIn("_error", cold[0])
        self.assertEqual(cold[0]["identity"]["credential_digest"], "")
        self.assertNotIn(
            hashlib.sha256(target.read_bytes()).hexdigest()[:16], json.dumps(cold)
        )

        # A symlinked home is skipped and cannot contribute an identity digest.
        outside = home.parent.parent / "outside-home"
        outside.mkdir()
        _write_auth(outside, _oauth_auth(access="outside-token", refresh="outside-refresh"))
        linked_home = codex_accounts.CODEX_HOMES_DIR / "linked-home"
        linked_home.symlink_to(outside, target_is_directory=True)
        self.assertNotIn(
            "linked-home", [item["id"] for item in codex_accounts.load_saved_accounts()]
        )
        linked_account = {"id": "linked-home", "home": str(linked_home), "path": str(linked_home), "title": "Linked"}
        self.assertEqual(codex._account_digest(linked_account), "")
        with mock.patch.object(
            codex.requests, "Session", side_effect=AssertionError("must not use HTTP")
        ):
            failed = codex._fetch_codex_account_usages_uncached([linked_account])
        self.assertIn("_error", failed[0])
        self.assertEqual(failed[0]["identity"]["credential_digest"], "")

    def test_past_deadline_and_retry_budget(self) -> None:
        accounts = self._make_accounts(1, access="old-access", refresh="refresh-token")
        account = accounts[0]
        with mock.patch.object(codex.requests, "Session", side_effect=AssertionError("no HTTP")):
            with self.assertRaises(codex._DeadlineReached):
                codex._fetch_codex_account_usage_uncached(
                    account, deadline=time.monotonic() - 1.0
                )
        with mock.patch.object(codex.time, "sleep") as sleep:
            with self.assertRaises(codex._DeadlineReached):
                codex._sleep_within_budget(time.monotonic() + 0.05, 1.0)
        sleep.assert_not_called()

    def test_queued_accounts_never_start_after_deadline(self) -> None:
        accounts = self._make_accounts(6, token_per_account=True)
        started = []
        release = threading.Event()

        def fake_fetch(account, **kwargs):
            started.append(account["id"])
            release.wait(5)
            return {"plan_type": "plus"}, {"digest": "d"}

        try:
            with mock.patch.object(codex, "_fetch_codex_account_usage_uncached", side_effect=fake_fetch):
                out = codex._fetch_codex_account_usages_uncached(accounts, deadline_seconds=0.25)
                self.assertEqual(len(out), 6)
                self.assertLessEqual(len(started), codex.ACCOUNTS_FETCH_WORKERS)
                time.sleep(0.15)
                self.assertLessEqual(len(started), codex.ACCOUNTS_FETCH_WORKERS)
        finally:
            release.set()


class CodexStatusTests(unittest.TestCase):
    def test_account_cards_carry_account_flag_and_title(self) -> None:
        raw = [{
            "identity": {
                "plan": "Work", "workspace_id": "fp1", "account": True,
                "account_title": "Work",
            },
            "plan_type": "plus",
        }]
        provider = _Provider(
            name="Codex", mode="usage", fetch=lambda browsers: raw,
            adapt=lambda item: [], plan=_plan_codex, user=_user_codex,
        )
        statuses = fetch_one("codex", provider, None)
        self.assertTrue(statuses[0].account)
        self.assertEqual(statuses[0].plan, "Work")
        self.assertEqual(statuses[0].workspace_id, "fp1")


class _TempDir:
    def __enter__(self):
        import tempfile
        self._td = tempfile.TemporaryDirectory()
        return self._td.name

    def __exit__(self, *_exc):
        self._td.cleanup()


def tempfile_dir():
    return _TempDir()


if __name__ == "__main__":
    unittest.main()
