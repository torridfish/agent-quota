"""Regression tests for round 5 transient refresh classification."""

import json
import unittest
from pathlib import Path
from unittest import mock

import agent_quota
import claude_accounts
import codex_accounts
import providers.claude as claude
import providers.codex as codex
from tests.isolated_home import IsolatedHome
from tests.test_round5_claude import (
    _clear_cache,
    _remove_tree_or_link,
    _write_claude_creds,
    _write_codex_auth,
    _jwt,
)


_HOME = IsolatedHome()
setUpModule = _HOME.start
tearDownModule = _HOME.stop


class Round5NetworkClassificationTests(unittest.TestCase):
    def setUp(self) -> None:
        _clear_cache()
        for target in (
            claude_accounts.CLAUDE_HOMES_DIR,
            codex_accounts.CODEX_HOMES_DIR,
        ):
            _remove_tree_or_link(target)

    def test_claude_transient_refresh_failure_classifies_as_net_err(self) -> None:
        created = claude_accounts.create_claude_account("Work")
        home = Path(created["home"])
        _write_claude_creds(home, accessToken="expired-access", refreshToken="refresh-round5", expiresAt=1)
        accounts = claude_accounts.load_saved_accounts(claude_accounts.CLAUDE_HOMES_DIR)
        with mock.patch.object(claude.requests, "post", side_effect=OSError("network down")), \
                mock.patch.object(claude.requests, "Session", side_effect=AssertionError("no HTTP")), \
                mock.patch.object(claude, "_sleep_within_budget", lambda deadline, seconds: None):
            out = claude._fetch_session_usages_uncached(accounts)
        self.assertIn("_error", out[0])
        message = out[0]["_error"]["message"]
        self.assertIn("Could not reach", message)
        self.assertNotIn("sign in again", message.lower())
        self.assertEqual(agent_quota._classify(RuntimeError(message)), "net_err")

    def test_codex_transient_refresh_failure_classifies_as_net_err(self) -> None:
        created = codex_accounts.create_codex_account("Work")
        home = Path(created["home"])
        auth = {
            "tokens": {
                "access_token": _jwt(1),
                "refresh_token": "refresh-round5",
                "account_id": "acc-round5",
            }
        }
        (home / "auth.json").write_text(json.dumps(auth), encoding="utf-8")
        accounts = codex_accounts.load_saved_accounts(codex_accounts.CODEX_HOMES_DIR)
        with mock.patch.object(codex.requests, "post", side_effect=OSError("network down")), \
                mock.patch.object(codex.requests, "Session", side_effect=AssertionError("no HTTP")), \
                mock.patch.object(codex, "_sleep_within_budget", lambda deadline, seconds: None):
            out = codex.get_codex_account_usages(accounts)
        self.assertIn("_error", out[0])
        message = out[0]["_error"]["message"]
        self.assertIn("Could not reach", message)
        self.assertNotIn("sign in again", message.lower())
        self.assertEqual(agent_quota._classify(RuntimeError(message)), "net_err")
