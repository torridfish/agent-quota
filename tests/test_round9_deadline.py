"""Round 9 regressions for near-deadline multi-account fetch results."""

import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import claude_accounts
import codex_accounts
import common
import providers.claude as claude
import providers.codex as codex
from tests.isolated_home import IsolatedHome
from tests.round9_helpers import FakeResponse, FakeSession, remove_tree_or_link, write_claude, write_codex

_HOME = IsolatedHome()
setUpModule = _HOME.start
tearDownModule = _HOME.stop


class Round9DeadlineTests(unittest.TestCase):
    def setUp(self) -> None:
        if common.CACHE_DIR.exists():
            for item in list(common.CACHE_DIR.iterdir()):
                if item.is_file():
                    item.unlink(missing_ok=True)
        for target in (
            claude_accounts.CLAUDE_HOMES_DIR,
            claude_accounts.AMBIENT_CLAUDE_DIR,
            codex_accounts.CODEX_HOMES_DIR,
            codex_accounts.AMBIENT_CODEX_DIR,
        ):
            remove_tree_or_link(target)

    def test_account_that_finishes_near_deadline_survives_other_refresh(self) -> None:
        first_claude = claude_accounts.create_claude_account("Fast")
        second_claude = claude_accounts.create_claude_account("Refreshing")
        for account in (first_claude, second_claude):
            write_claude(Path(account["home"]))
        loaded_claude = claude_accounts.load_saved_accounts(claude_accounts.CLAUDE_HOMES_DIR)
        release_claude = threading.Event()
        claude_refreshing = threading.Event()
        claude._ACTIVE_REFRESHES.begin()
        claude_release_lock = threading.Lock()
        claude_released = False

        def release_claude_refresh():
            nonlocal claude_released
            with claude_release_lock:
                if claude_released:
                    return
                claude_released = True
            release_claude.set()
            claude._ACTIVE_REFRESHES.end()

        claude_release_timer = threading.Timer(0.75, release_claude_refresh)

        def fake_claude_fetch(account, deadline):
            if account["title"] == "Fast":
                time.sleep(0.12)
            else:
                claude_refreshing.set()
                release_claude.wait(2)
            return {"five_hour": {"utilization": 5}}, claude_accounts.read_credentials(Path(account["home"]))

        try:
            with mock.patch.object(claude, "ACCOUNT_FETCH_DEADLINE", 0.5), \
                    mock.patch.object(claude, "_fetch_session_account_usage", side_effect=fake_claude_fetch):
                claude_release_timer.start()
                claude_out = claude._get_session_usages(loaded_claude)
            self.assertNotIn("_error", claude_out[0])
            self.assertEqual(claude_out[0]["five_hour"]["utilization"], 5)
        finally:
            release_claude_refresh()
            if claude_release_timer.is_alive():
                claude_release_timer.join(2)

        first_codex = codex_accounts.create_codex_account("Fast")
        second_codex = codex_accounts.create_codex_account("Refreshing")
        for account in (first_codex, second_codex):
            write_codex(Path(account["home"]))
        loaded_codex = codex_accounts.load_saved_accounts(codex_accounts.CODEX_HOMES_DIR)
        release_codex = threading.Event()
        codex_refreshing = threading.Event()
        codex._ACTIVE_REFRESHES.begin()
        codex_release_lock = threading.Lock()
        codex_released = False

        def release_codex_refresh():
            nonlocal codex_released
            with codex_release_lock:
                if codex_released:
                    return
                codex_released = True
            release_codex.set()
            codex._ACTIVE_REFRESHES.end()

        codex_release_timer = threading.Timer(0.75, release_codex_refresh)

        def fake_codex_fetch(account, **kwargs):
            if account["title"] == "Fast":
                time.sleep(0.12)
            else:
                codex_refreshing.set()
                release_codex.wait(2)
            return {
                "plan_type": "plus",
                "rate_limit": {"primary_window": {"used_percent": 5}},
            }, codex_accounts.read_auth_json(Path(account["home"]))

        try:
            with mock.patch.object(codex, "ACCOUNTS_DEADLINE_SECONDS", 0.5), \
                    mock.patch.object(codex, "_fetch_codex_account_usage_uncached", side_effect=fake_codex_fetch):
                codex_release_timer.start()
                codex_out = codex.get_codex_account_usages(loaded_codex)
            self.assertNotIn("_error", codex_out[0])
            self.assertEqual(codex_out[0]["plan_type"], "plus")
        finally:
            release_codex_refresh()
            if codex_release_timer.is_alive():
                codex_release_timer.join(2)
