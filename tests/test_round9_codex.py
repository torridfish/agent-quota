"""Round 9 regressions for Codex refresh persistence."""

import json
import time
import unittest
from pathlib import Path
from unittest import mock

import codex_accounts
import common
import providers.codex as codex
from tests.isolated_home import IsolatedHome
from tests.round9_helpers import FakeResponse, FakeSession, jwt, remove_tree_or_link, write_codex

_HOME = IsolatedHome()
setUpModule = _HOME.start
tearDownModule = _HOME.stop


class Round9CodexTests(unittest.TestCase):
    def setUp(self) -> None:
        if common.CACHE_DIR.exists():
            for item in list(common.CACHE_DIR.iterdir()):
                if item.is_file():
                    item.unlink(missing_ok=True)
        for target in (codex_accounts.CODEX_HOMES_DIR, codex_accounts.AMBIENT_CODEX_DIR):
            remove_tree_or_link(target)

    def test_codex_refresh_persists_rotated_id_token(self) -> None:
        account = codex_accounts.create_codex_account("Work")
        home = Path(account["home"])
        expired_access = jwt({"exp": 1, "chatgpt_account_id": "acc-r9"})
        write_codex(home, access=expired_access, refresh="old-refresh", id_token="old-id")
        accounts = codex_accounts.load_saved_accounts(codex_accounts.CODEX_HOMES_DIR)

        def post(url, json=None, timeout=None):
            return FakeResponse(200, {
                "access_token": jwt({
                    "exp": int(time.time()) + 3600,
                    "chatgpt_account_id": "acc-r9",
                }),
                "refresh_token": "rotated-refresh",
                "id_token": "rotated-id-token",
            })

        with mock.patch.object(codex.requests, "post", side_effect=post), \
                mock.patch.object(
                    codex.requests,
                    "Session",
                    lambda: FakeSession(lambda url, headers: FakeResponse(200, {
                        "plan_type": "plus",
                        "rate_limit": {"primary_window": {"used_percent": 12}},
                    })),
                ):
            out = codex._fetch_codex_account_usages_uncached(accounts)
        self.assertNotIn("_error", out[0])
        saved = json.loads((home / "auth.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["tokens"]["id_token"], "rotated-id-token")
        self.assertEqual(saved["tokens"]["refresh_token"], "rotated-refresh")
