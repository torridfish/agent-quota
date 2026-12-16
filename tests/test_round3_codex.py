"""Regression tests for the issue #67 review round 3 Codex findings."""

import json
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import codex_accounts
import common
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


def _write_codex_auth(home: Path, access="old-access-token", refresh="old-refresh-token"):
    (home / "auth.json").write_text(
        json.dumps({"tokens": {
            "access_token": access,
            "refresh_token": refresh,
            "account_id": "acc-round3",
        }}),
        encoding="utf-8",
    )


class CodexRound3Tests(unittest.TestCase):
    def setUp(self) -> None:
        _clear_cache()
        import shutil
        for target in (codex_accounts.CODEX_HOMES_DIR, codex_accounts.AMBIENT_CODEX_DIR):
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)
            elif target.exists():
                target.unlink(missing_ok=True)

    def test_cache_events_and_orphan_cache_cleanup(self) -> None:
        created = codex_accounts.create_codex_account("Work")
        _write_codex_auth(Path(created["home"]))
        accounts = codex_accounts.load_saved_accounts(codex_accounts.CODEX_HOMES_DIR)
        with mock.patch.object(
            codex.requests, "Session",
            lambda: FakeSession(lambda url, headers: FakeResponse(200, {
                "plan_type": "plus",
                "rate_limit": {"primary_window": {"used_percent": 5}},
            })),
        ):
            first = codex.get_codex_account_usages(accounts)
        self.assertIsInstance(first[0].get("_cache_event"), common.CacheEvent)
        with mock.patch.object(codex.requests, "Session", side_effect=AssertionError("cache hit must not use HTTP")):
            second = codex.get_codex_account_usages(accounts)
        self.assertIsInstance(second[0].get("_cache_event"), common.CacheEvent)
        self.assertEqual(len(list(common.CACHE_DIR.glob("codex-home-*.json"))), 1)
        first_layout = codex_accounts.layout_accounts(accounts)
        renamed = codex_accounts.update_codex_accounts(
            [{"index": 1, "title": "Office"}], first_layout,
            homes_dir=codex_accounts.CODEX_HOMES_DIR,
        )
        self.assertEqual(list(common.CACHE_DIR.glob("codex-home-*.json")), [])
        renamed_again = codex_accounts.update_codex_accounts(
            [{"index": 1, "title": "Home"}], renamed,
            homes_dir=codex_accounts.CODEX_HOMES_DIR,
        )
        codex_accounts.update_codex_accounts(
            [], renamed_again, homes_dir=codex_accounts.CODEX_HOMES_DIR
        )
        self.assertEqual(list(common.CACHE_DIR.glob("codex-home-*")), [])

    def test_in_flight_auth_change_refetches_and_discards_stale_generation(self) -> None:
        created = codex_accounts.create_codex_account("Work")
        home = Path(created["home"])
        _write_codex_auth(home, access="generation-n-access", refresh="generation-n-refresh")
        accounts = codex_accounts.load_saved_accounts(codex_accounts.CODEX_HOMES_DIR)
        initial_digest = codex_accounts.read_auth_json(home)["digest"]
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
                    return FakeResponse(200, {
                        "plan_type": "plus",
                        "rate_limit": {"primary_window": {"used_percent": 11}},
                    })
                if auth == "Bearer generation-n-access-2":
                    return FakeResponse(200, {
                        "plan_type": "plus",
                        "rate_limit": {"primary_window": {"used_percent": 22}},
                    })
                return FakeResponse(500)

        result: dict[str, object] = {}

        def run() -> None:
            result["out"] = codex.get_codex_account_usages(accounts)

        with mock.patch.object(codex.requests, "Session", lambda: SlowSession()):
            thread = threading.Thread(target=run)
            thread.start()
            self.assertTrue(first_started.wait(5))
            _write_codex_auth(home, access="generation-n-access-2", refresh="generation-n-refresh-2")
            live_digest = codex_accounts.read_auth_json(home)["digest"]
            self.assertNotEqual(live_digest, initial_digest)
            release_first.set()
            thread.join(10)
        self.assertFalse(thread.is_alive())
        out = result["out"]
        self.assertNotIn("_error", out[0])
        self.assertEqual(out[0]["rate_limit"]["primary_window"]["used_percent"], 22)
        self.assertEqual(out[0]["identity"]["credential_digest"], live_digest)
        self.assertNotEqual(out[0]["identity"]["credential_digest"], initial_digest)
        self.assertEqual(seen_headers, [
            "Bearer generation-n-access",
            "Bearer generation-n-access-2",
        ])
        cache_files = list(common.CACHE_DIR.glob("codex-home-*.json"))
        self.assertEqual(len(cache_files), 1)
        cache_text = cache_files[0].read_text(encoding="utf-8")
        cached = json.loads(cache_text)
        self.assertEqual(cached[0]["rate_limit"]["primary_window"]["used_percent"], 22)
        self.assertEqual(cached[0]["identity"]["credential_digest"], live_digest)
        self.assertNotIn('"used_percent": 11', cache_text)

    def test_ambient_codex_sole_account_has_empty_workspace_id(self) -> None:
        ambient = codex_accounts.AMBIENT_CODEX_DIR
        ambient.mkdir(parents=True, exist_ok=True)
        _write_codex_auth(ambient)
        accounts = codex.load_codex_accounts(homes_dir=Path(created_dir()) / "empty")
        self.assertEqual(len(accounts), 1)
        self.assertTrue(accounts[0]["read_only"])
        self.assertEqual(codex_accounts.account_ids(accounts), [""])
        self.assertEqual(codex_accounts.layout_accounts(accounts)[0]["workspaceId"], "")


def created_dir() -> Path:
    import tempfile
    return Path(tempfile.mkdtemp())
