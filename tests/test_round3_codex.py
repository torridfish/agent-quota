"""Regression tests for the issue #67 review round 3 Codex findings."""

import json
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
