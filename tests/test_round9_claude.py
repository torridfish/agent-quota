"""Round 9 regressions for Claude refresh persistence."""

import json
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import claude_accounts
import common
import providers.claude as claude
from tests.isolated_home import IsolatedHome
from tests.round9_helpers import FakeResponse, FakeSession, remove_tree_or_link, write_claude

_HOME = IsolatedHome()
setUpModule = _HOME.start
tearDownModule = _HOME.stop


class Round9ClaudeTests(unittest.TestCase):
    def setUp(self) -> None:
        if common.CACHE_DIR.exists():
            for item in list(common.CACHE_DIR.iterdir()):
                if item.is_file():
                    item.unlink(missing_ok=True)
        for target in (claude_accounts.CLAUDE_HOMES_DIR, claude_accounts.AMBIENT_CLAUDE_DIR):
            remove_tree_or_link(target)

    def test_get_session_usages_waits_for_near_deadline_token_persistence(self) -> None:
        account = claude_accounts.create_claude_account("Work")
        home = Path(account["home"])
        write_claude(home, access="expired-access", refresh="old-refresh", expires_at=1)
        accounts = claude_accounts.load_saved_accounts(claude_accounts.CLAUDE_HOMES_DIR)
        exchange_started = threading.Event()

        def post(url, data=None, timeout=None, **kwargs):
            exchange_started.set()
            time.sleep(0.45)
            return FakeResponse(200, {
                "access_token": "persisted-access",
                "refresh_token": "persisted-refresh",
                "expires_in": 3600,
            })

        with mock.patch.object(claude, "ACCOUNT_FETCH_DEADLINE", 0.3), \
                mock.patch.object(claude_accounts, "REFRESH_RESERVE_SECONDS", 0.01), \
                mock.patch.object(claude.requests, "post", side_effect=post), \
                mock.patch.object(
                    claude.requests,
                    "Session",
                    lambda: FakeSession(lambda url, headers: FakeResponse(200, {
                        "five_hour": {"utilization": 8},
                    })),
                ):
            started_at = time.monotonic()
            results = claude._get_session_usages(accounts)
            elapsed = time.monotonic() - started_at
            credentials_at_return = claude_accounts.read_credentials(home)
            self.assertTrue(claude._ACTIVE_REFRESHES.wait(2))
        self.assertTrue(exchange_started.is_set())
        self.assertEqual(credentials_at_return["accessToken"], "persisted-access")
        self.assertEqual(credentials_at_return["refreshToken"], "persisted-refresh")
        self.assertGreaterEqual(elapsed, 0.4)
        self.assertEqual(len(results), 1)

    def test_claude_rotated_tokens_persist_when_expires_in_is_null(self) -> None:
        account = claude_accounts.create_claude_account("Work")
        home = Path(account["home"])
        write_claude(home, access="expired-access", refresh="old-refresh", expires_at=1)
        accounts = claude_accounts.load_saved_accounts(claude_accounts.CLAUDE_HOMES_DIR)
        calls = []

        def post(url, data=None, timeout=None, **kwargs):
            calls.append((url, data))
            return FakeResponse(200, {
                "access_token": "rotated-access\u2028token",
                "refresh_token": "rotated-refresh\u2028token",
                "expires_in": None,
            })

        with mock.patch.object(claude.requests, "post", side_effect=post), \
                mock.patch.object(
                    claude.requests,
                    "Session",
                    lambda: FakeSession(lambda url, headers: FakeResponse(200, {
                        "five_hour": {"utilization": 12},
                    })),
                ):
            out = claude._fetch_session_usages_uncached(accounts)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("_error", out[0])
        saved = claude_accounts.read_credentials(home)
        self.assertEqual(saved["accessToken"], "rotated-access\u2028token")
        self.assertEqual(saved["refreshToken"], "rotated-refresh\u2028token")
        self.assertGreater(saved["expiresAt"], int(time.time() * 1000))
