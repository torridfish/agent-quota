"""Multi-account Claude: config store, stable layout ids, fetch wiring, fallback."""

import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import agent_quota
import claude_accounts
import common
import providers.claude as claude
from agent_quota import Metric, _Provider, _plan_claude, _status_json, fetch_one
from tests.isolated_home import IsolatedHome


_HOME = IsolatedHome()
setUpModule = _HOME.start
tearDownModule = _HOME.stop


def write_conf(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


def usage_with(percent: float) -> dict:
    return {
        "limits": [
            {"kind": "session", "percent": percent},
        ]
    }


class ClaudeAccountConfigTests(unittest.TestCase):
    def test_reads_numbered_accounts_in_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "claude.conf"
            write_conf(
                path,
                "# comment\n"
                "CLAUDE_SESSION_KEY_2=second\n"
                "CLAUDE_TITLE_2=Work\n"
                "CLAUDE_SESSION_KEY_1=first\n"
                "CLAUDE_TITLE_1=Personal\n"
                "CLAUDE_SESSION_KEY_1=winner\n",
            )
            accounts = claude.load_claude_accounts(path, fallback_to_browser=False)
        self.assertEqual(
            accounts,
            [
                {"key": "winner", "title": "Personal", "index": 1},
                {"key": "second", "title": "Work", "index": 2},
            ],
        )

    def test_empty_keys_are_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "claude.conf"
            write_conf(path, "CLAUDE_SESSION_KEY_1=\nCLAUDE_SESSION_KEY_2=kept\n")
            accounts = claude.load_claude_accounts(path, fallback_to_browser=False)
        self.assertEqual([account["key"] for account in accounts], ["kept"])

    def test_falls_back_to_the_single_browser_account(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "missing.conf"
            accounts = claude.load_claude_accounts(path)
        self.assertEqual(
            accounts,
            [{"key": "", "title": "", "index": 1, "source": "browser"}],
        )

    def test_save_prunes_trailing_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "claude.conf"
            claude_accounts.save_claude_accounts(
                [
                    {"key": "a", "title": "A"},
                    {"key": "b", "title": "B"},
                ],
                path,
            )
            claude_accounts.save_claude_accounts([{"key": "a", "title": "A"}], path)
            accounts = claude.load_claude_accounts(path, fallback_to_browser=False)
            text = path.read_text(encoding="utf-8")
            mode = path.stat().st_mode
        self.assertEqual(accounts, [{"key": "a", "title": "A", "index": 1}])
        self.assertNotIn("CLAUDE_SESSION_KEY_2", text)
        self.assertEqual(mode & 0o777, 0o600)

    def test_duplicate_titles_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "claude.conf"
            with self.assertRaisesRegex(ValueError, "must be unique"):
                claude_accounts.save_claude_accounts(
                    [
                        {"key": "a", "title": "Work"},
                        {"key": "b", "title": "Work"},
                    ],
                    path,
                )
            self.assertFalse(path.exists())

    def test_a_rejected_title_leaves_the_file_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "claude.conf"
            claude_accounts.save_claude_accounts([{"key": "a", "title": "ok"}], path)
            before = path.read_text(encoding="utf-8")
            with self.assertRaises(ValueError):
                claude_accounts.save_claude_accounts(
                    [
                        {"key": "a", "title": "ok"},
                        {"key": "b", "title": "a\u2028b"},
                    ],
                    path,
                )
            self.assertEqual(path.read_text(encoding="utf-8"), before)

    def test_legacy_unnumbered_key_is_cleared(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "claude.conf"
            write_conf(path, "CLAUDE_SESSION_KEY=legacy\nCLAUDE_TITLE=Old\n")
            claude_accounts.save_claude_accounts([{"key": "new", "title": "New"}], path)
            text = path.read_text(encoding="utf-8")
        self.assertNotIn("legacy", text)
        self.assertNotIn("CLAUDE_SESSION_KEY=", text)
        self.assertNotIn("CLAUDE_TITLE=", text)

    def test_stale_index_spellings_are_ignored_and_cleared(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "claude.conf"
            write_conf(
                path,
                "CLAUDE_SESSION_KEY_0=zero\nCLAUDE_SESSION_KEY_01=leading\n"
                "CLAUDE_SESSION_KEY_1=one\n",
            )
            accounts = claude.load_claude_accounts(path, fallback_to_browser=False)
            self.assertEqual([account["key"] for account in accounts], ["one"])
            claude_accounts.save_claude_accounts([{"key": "new", "title": "New"}], path)
            text = path.read_text(encoding="utf-8")
        self.assertNotIn("zero", text)
        self.assertNotIn("leading", text)

    def test_the_same_key_twice_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "claude.conf"
            with self.assertRaisesRegex(ValueError, "listed twice"):
                claude_accounts.save_claude_accounts(
                    [{"key": "a", "title": "A"}, {"key": "a", "title": "B"}],
                    path,
                )


class ClaudeAccountTitleTests(unittest.TestCase):
    def test_defaults_to_provider_name_then_numbered(self) -> None:
        accounts = [
            {"key": "a", "title": "", "index": 1},
            {"key": "b", "title": "", "index": 2},
        ]
        self.assertEqual(claude_accounts.account_titles(accounts), ["Claude", "Claude 2"])

    def test_saved_title_wins(self) -> None:
        accounts = [{"key": "a", "title": "Personal", "index": 1}]
        self.assertEqual(claude_accounts.account_titles(accounts), ["Personal"])

    def test_default_avoids_titles_in_use(self) -> None:
        accounts = [
            {"key": "a", "title": "Claude 2", "index": 1},
            {"key": "b", "title": "", "index": 2},
        ]
        self.assertEqual(claude_accounts.account_titles(accounts), ["Claude 2", "Claude"])

    def test_single_browser_account_keeps_bare_workspace(self) -> None:
        accounts = [{"key": "", "title": "", "index": 1, "source": "browser"}]
        self.assertEqual(claude_accounts.workspace_ids(accounts), [""])

    def test_workspace_ids_come_from_keys_not_titles(self) -> None:
        accounts = [
            {"key": "k1", "title": "Work", "index": 1},
            {"key": "k2", "title": "Home lab", "index": 2},
        ]
        self.assertEqual(
            claude_accounts.workspace_ids(accounts),
            [
                claude_accounts.key_fingerprint("k1"),
                claude_accounts.key_fingerprint("k2"),
            ],
        )

    def test_workspace_ids_survive_a_title_rename(self) -> None:
        before = [
            {"key": "k1", "title": "Work", "index": 1},
            {"key": "k2", "title": "Home lab", "index": 2},
        ]
        after = [
            {"key": "k1", "title": "Office", "index": 1},
            {"key": "k2", "title": "Home lab", "index": 2},
        ]
        self.assertEqual(
            claude_accounts.workspace_ids(before), claude_accounts.workspace_ids(after)
        )

    def test_a_duplicate_key_in_a_hand_edited_file_gets_distinct_workspaces(self) -> None:
        accounts = [
            {"key": "k1", "title": "Work", "index": 1},
            {"key": "k1", "title": "Copy", "index": 2},
        ]
        ids = claude_accounts.workspace_ids(accounts)
        self.assertEqual(ids[0], claude_accounts.key_fingerprint("k1"))
        self.assertEqual(ids[1], f"{claude_accounts.key_fingerprint('k1')}#2")


class ClaudeLayoutIdTests(unittest.TestCase):
    def test_renaming_an_account_keeps_its_layout_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "claude.conf"
            claude_accounts.save_claude_accounts(
                [
                    {"key": "k1", "title": "Work"},
                    {"key": "k2", "title": "Home lab"},
                ],
                path,
            )
            before = claude_accounts.layout_accounts(
                claude_accounts.load_saved_accounts(path)
            )
            after = claude_accounts.update_claude_accounts(
                [
                    {"index": 1, "title": "Office"},
                    {"index": 2, "title": "Home lab"},
                ],
                [
                    {
                        "index": 1,
                        "title": "Work",
                        "workspaceId": claude_accounts.key_fingerprint("k1"),
                    },
                    {
                        "index": 2,
                        "title": "Home lab",
                        "workspaceId": claude_accounts.key_fingerprint("k2"),
                    },
                ],
                path,
            )
            reloaded = claude_accounts.layout_accounts(
                claude_accounts.load_saved_accounts(path)
            )
        self.assertEqual(after[0]["title"], "Office")
        self.assertEqual(
            [account["workspaceId"] for account in after],
            [account["workspaceId"] for account in before],
        )
        self.assertEqual(reloaded, after)

    def test_a_stale_snapshot_cannot_delete_a_replaced_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "claude.conf"
            claude_accounts.save_claude_accounts(
                [{"key": "old", "title": "Claude"}], path
            )
            # What the reviewed settings page sent: only index and title.
            stale_page = [{"index": 1, "title": "Claude"}]
            # Another session replaces the credential; index and title stay.
            write_conf(path, "CLAUDE_SESSION_KEY_1=new\nCLAUDE_TITLE_1=Claude\n")
            with self.assertRaisesRegex(ValueError, "changed since"):
                claude_accounts.update_claude_accounts([], stale_page, path)
            with self.assertRaisesRegex(ValueError, "changed since"):
                claude_accounts.update_claude_accounts(
                    [{"index": 1, "title": "Renamed"}], stale_page, path
                )
            # The current page's snapshot names the identity, so a replaced
            # key is refused with that shape too.
            stale_full = [
                {
                    "index": 1,
                    "title": "Claude",
                    "workspaceId": claude_accounts.key_fingerprint("old"),
                }
            ]
            with self.assertRaisesRegex(ValueError, "changed since"):
                claude_accounts.update_claude_accounts([], stale_full, path)
            self.assertEqual(
                claude_accounts.load_saved_accounts(path)[0]["key"], "new"
            )

    def test_layout_accounts_never_expose_keys(self) -> None:
        accounts = [{"key": "secret", "title": "Work", "index": 1}]
        for account in claude_accounts.layout_accounts(accounts):
            self.assertNotIn("key", account)
            self.assertNotIn("secret", str(account))


class ClaudeFetchTests(unittest.TestCase):
    def _accounts(self):
        return [
            {"key": "k1", "title": "Personal", "index": 1},
            {"key": "k2", "title": "Work", "index": 2},
        ]

    def test_returns_one_usage_per_account(self) -> None:
        with mock.patch.object(
            claude, "_fetch_session_account_usage", return_value={
                "organizations": [],
                "account": {},
                "organization_id": "",
                "usage": usage_with(10),
            }
        ) as fetch:
            usages = claude._fetch_session_usages_uncached(self._accounts())
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual([u["identity"]["plan"] for u in usages], ["Personal", "Work"])
        self.assertEqual(
            [u["identity"]["workspace_id"] for u in usages],
            [
                claude.key_fingerprint("k1"),
                claude.key_fingerprint("k2"),
            ],
        )
        self.assertTrue(all(u["source"] == "session key" for u in usages))

    def test_one_failed_account_does_not_hide_the_other(self) -> None:
        with mock.patch.object(
            claude, "_fetch_session_account_usage",
            side_effect=[
                {
                    "organizations": [],
                    "account": {},
                    "organization_id": "",
                    "usage": usage_with(10),
                },
                RuntimeError("session key rejected"),
            ],
        ):
            usages = claude._fetch_session_usages_uncached(self._accounts())
        self.assertEqual([u["identity"]["plan"] for u in usages], ["Personal", "Work"])
        self.assertNotIn("_error", usages[0])
        self.assertIn("session key rejected", usages[1]["_error"]["message"])
        self.assertEqual(
            usages[1]["identity"]["workspace_id"], claude.key_fingerprint("k2")
        )

    def test_a_failed_account_does_not_invalidate_the_cache(self) -> None:
        accounts = self._accounts()
        with mock.patch.object(
            claude, "_fetch_session_account_usage",
            side_effect=[
                RuntimeError("bad key"),
                {
                    "organizations": [],
                    "account": {},
                    "organization_id": "",
                    "usage": usage_with(10),
                },
            ],
        ):
            usages = claude._fetch_session_usages_uncached(accounts)
        titles = claude.claude_account_titles(accounts)
        expected = [
            (title, workspace_id, claude.key_fingerprint(str(account["key"])))
            for account, title, workspace_id in zip(
                accounts, titles, claude._claude_workspace_ids(accounts)
            )
        ]
        self.assertTrue(claude._cache_matches(usages, expected))

    def test_error_results_get_a_shorter_ttl(self) -> None:
        self.assertEqual(claude._ttl_for([{"limits": []}]), claude.CACHE_TTL)
        self.assertEqual(
            claude._ttl_for([{"limits": [], "_error": {"message": "x"}}]),
            claude.ERROR_TTL,
        )

    def test_cache_mismatch_triggers_refetch(self) -> None:
        accounts = self._accounts()[:1]
        fingerprint = claude.key_fingerprint("k1")
        cached = [{"identity": {"plan": "Old", "workspace_id": "Old"}}]
        fresh = [
            {
                "identity": {
                    "plan": "Personal",
                    "workspace_id": fingerprint,
                    "key_fingerprint": fingerprint,
                }
            }
        ]
        with mock.patch.object(
            claude, "load_claude_accounts", return_value=accounts
        ), mock.patch.object(
            claude, "get_cached_or_fetch", side_effect=[cached, fresh]
        ) as fetch:
            self.assertEqual(claude.get_claude_usage(), fresh)
        self.assertEqual(
            [
                (call.kwargs["ttl"], call.kwargs.get("policy_ttl"))
                for call in fetch.call_args_list
            ],
            [(claude.CACHE_TTL, None), (0, claude.CACHE_TTL)],
        )

    def test_replaced_key_invalidates_the_cache(self) -> None:
        accounts = self._accounts()[:1]
        old = [
            {
                "identity": {
                    "plan": "Personal",
                    "workspace_id": "Old",
                    "key_fingerprint": "old",
                }
            }
        ]
        with mock.patch.object(
            claude, "load_claude_accounts", return_value=accounts
        ), mock.patch.object(
            claude, "get_cached_or_fetch", side_effect=[old, old]
        ) as fetch:
            claude.get_claude_usage()
        self.assertEqual(
            [
                (call.kwargs["ttl"], call.kwargs.get("policy_ttl"))
                for call in fetch.call_args_list
            ],
            [(claude.CACHE_TTL, None), (0, claude.CACHE_TTL)],
        )


class ClaudeSingleAccountFallbackTests(unittest.TestCase):
    def test_no_saved_accounts_keeps_the_browser_path(self) -> None:
        browser_usage = {"identity": {"user_name": "Alice"}, "source": "chrome"}
        with mock.patch.object(
            claude, "load_claude_accounts",
            return_value=[{"key": "", "title": "", "index": 1, "source": "browser"}],
        ), mock.patch.object(
            claude, "get_cached_or_fetch",
            side_effect=lambda name, fetch, ttl=60, ttl_for=None: fetch(),
        ), mock.patch.object(
            claude, "_fetch_claude_usage_uncached", return_value=browser_usage
        ) as fetch:
            data = claude.get_claude_usage(["chrome"])
        fetch.assert_called_once_with(["chrome"])
        self.assertEqual(data, browser_usage)

    def test_browser_fallback_reports_the_bare_workspace_id(self) -> None:
        accounts = claude.load_claude_accounts(Path("/nonexistent/claude.conf"))
        self.assertEqual(claude._claude_workspace_ids(accounts), [""])

    def test_saved_accounts_replace_the_browser_account(self) -> None:
        accounts = [{"key": "k1", "title": "Work", "index": 1}]
        session = [{"identity": {"plan": "Work", "workspace_id": "fp"}}]
        with mock.patch.object(
            claude, "load_claude_accounts", return_value=accounts
        ), mock.patch.object(
            claude, "_get_session_usages", return_value=session
        ) as session_path, mock.patch.object(
            claude, "_fetch_claude_usage_uncached"
        ) as browser_path:
            self.assertEqual(claude.get_claude_usage(["chrome"]), session)
        session_path.assert_called_once_with(accounts)
        browser_path.assert_not_called()


class ClaudePlanLabelTests(unittest.TestCase):
    def test_a_saved_account_title_is_shown_verbatim(self) -> None:
        raw = {"identity": {"plan": "work laptop", "workspace_id": "fp1"}}
        self.assertEqual(_plan_claude(raw), "work laptop")

    def test_the_single_browser_account_keeps_the_formatted_plan(self) -> None:
        raw = {"identity": {"plan": "team", "team_name": "Acme", "workspace_id": ""}}
        self.assertEqual(_plan_claude(raw), "Team (Acme)")

    def test_a_failed_saved_account_keeps_its_title(self) -> None:
        raw = {
            "identity": {"plan": "Work", "workspace_id": "fp2"},
            "_error": {"message": "403 Forbidden"},
        }
        self.assertEqual(_plan_claude(raw), "Work")


class ClaudeStatusTests(unittest.TestCase):
    def test_two_accounts_become_two_cards(self) -> None:
        raw = [
            {
                "identity": {"plan": "Personal", "workspace_id": "fp1"},
                **usage_with(10),
            },
            {
                "identity": {"plan": "Work", "workspace_id": "fp2"},
                **usage_with(40),
            },
        ]
        provider = _Provider(
            name="Claude",
            mode="usage",
            fetch=lambda browsers: raw,
            adapt=lambda item: [Metric("5h", "90%", 90, is_remaining=True)],
            plan=lambda item: item["identity"]["plan"],
            user=lambda item: "Unknown",
        )
        statuses = fetch_one("claude", provider, None)
        self.assertEqual(len(statuses), 2)
        self.assertEqual(
            [status.workspace_id for status in statuses], ["fp1", "fp2"]
        )
        self.assertEqual([status.plan for status in statuses], ["Personal", "Work"])

    def test_a_failed_account_keeps_its_card(self) -> None:
        raw = [
            {
                "identity": {"plan": "Personal", "workspace_id": "fp1"},
                **usage_with(10),
            },
            {
                "identity": {"plan": "Work", "workspace_id": "fp2"},
                "_error": {"message": "403 Forbidden from Claude usage"},
            },
        ]
        provider = _Provider(
            name="Claude",
            mode="usage",
            fetch=lambda browsers: raw,
            adapt=lambda item: [Metric("5h", "90%", 90, is_remaining=True)],
            plan=lambda item: item["identity"]["plan"],
            user=lambda item: "Unknown",
        )
        statuses = fetch_one("claude", provider, None)
        self.assertEqual([status.workspace_id for status in statuses], ["fp1", "fp2"])
        self.assertEqual(statuses[0].state, "ok")
        self.assertEqual(statuses[1].state, "auth_err")
        self.assertIn("403", statuses[1].error)


class ClaudeErrorRedactionTests(unittest.TestCase):
    SECRET = "sk-ant-sid01-TESTKEY0001"

    def _accounts(self):
        return [{"key": self.SECRET, "title": "Work", "index": 1}]

    def test_credential_bearing_errors_never_reach_the_cache(self) -> None:
        error = RuntimeError(f"cookie sessionKey={self.SECRET} rejected")
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            with mock.patch.object(common, "CACHE_DIR", cache_dir), \
                    mock.patch.object(
                        claude, "load_claude_accounts", return_value=self._accounts()
                    ), mock.patch.object(
                        claude, "_fetch_session_account_usage", side_effect=error
                    ):
                usages = claude.get_claude_usage()
            cached = (cache_dir / "claude-accounts.json").read_text(encoding="utf-8")
            mode = (cache_dir / "claude-accounts.json").stat().st_mode
        self.assertEqual(len(usages), 1)
        self.assertEqual(mode & 0o777, 0o600)
        self.assertNotIn(self.SECRET, cached)
        self.assertNotIn("sk-ant-sid01", cached)
        self.assertIn("***", cached)
        self.assertEqual(
            usages[0]["identity"]["workspace_id"],
            claude.key_fingerprint(self.SECRET),
        )

    def test_credential_bearing_errors_never_reach_json_output(self) -> None:
        with mock.patch.object(
            claude,
            "_fetch_session_account_usage",
            side_effect=RuntimeError(f"request failed for {self.SECRET}"),
        ):
            usages = claude._fetch_session_usages_uncached(self._accounts())
        provider = _Provider(
            name="Claude",
            mode="usage",
            fetch=lambda browsers: usages,
            adapt=lambda item: [],
            plan=lambda item: item["identity"]["plan"],
            user=lambda item: "Unknown",
        )
        payload = json.dumps(_status_json(fetch_one("claude", provider, None)))
        self.assertNotIn(self.SECRET, payload)
        self.assertNotIn("sk-ant-sid01", payload)
        self.assertIn("***", payload)

    def test_redact_secret_removes_any_session_key_shape(self) -> None:
        self.assertEqual(
            claude.redact_secret("failed with sk-ant-sid01-OTHER and EU-123"),
            "failed with sk-ant-*** and EU-123",
        )
        self.assertEqual(claude.redact_secret("", ""), "fetch failed")
        self.assertLessEqual(
            len(claude.redact_secret("x" * 1000)), claude.MAX_ERROR_LENGTH
        )


class ClaudeConcurrencyTests(unittest.TestCase):
    def tearDown(self) -> None:
        # Account fetches are shared across calls.  Wait for workers a test
        # released, so the next test neither reuses one nor misses a slot.
        lock = getattr(claude, "_ACCOUNT_FETCHES_LOCK", None)
        fetches = getattr(claude, "_ACCOUNT_FETCHES", None)
        if lock is None or fetches is None:
            return
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with lock:
                if not fetches:
                    break
            time.sleep(0.01)

    def _accounts(self, prefix: str = "k") -> list[dict]:
        return [
            {"key": f"{prefix}1", "title": "One", "index": 1},
            {"key": f"{prefix}2", "title": "Two", "index": 2},
        ]

    def _usage(self, percent: float = 10) -> dict:
        return {
            "organizations": [],
            "account": {},
            "organization_id": "",
            "usage": {"limits": [{"kind": "session", "percent": percent}]},
        }

    def test_a_stalled_account_does_not_hide_a_finished_one(self) -> None:
        accounts = self._accounts("stalled-")
        release = threading.Event()

        def fetch(key: str, _deadline_at=None) -> dict:
            if key == "stalled-2":
                release.wait(5)
            return self._usage()

        started = time.monotonic()
        try:
            with mock.patch.object(
                claude, "_fetch_session_account_usage", side_effect=fetch
            ), mock.patch.object(claude, "ACCOUNT_FETCH_DEADLINE", 0.5):
                usages = claude._fetch_session_usages_uncached(accounts)
        finally:
            release.set()
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertEqual(len(usages), 2)
        self.assertNotIn("_error", usages[0])
        self.assertIn("timed out", usages[1]["_error"]["message"])
        self.assertEqual(
            usages[1]["identity"]["workspace_id"],
            claude.key_fingerprint("stalled-2"),
        )
        self.assertEqual(
            usages[1]["identity"]["key_fingerprint"],
            claude.key_fingerprint("stalled-2"),
        )

    def test_accounts_are_fetched_concurrently(self) -> None:
        accounts = self._accounts("concurrent-")
        # The barrier deadlocks into errors if the fetches run one by one.
        barrier = threading.Barrier(2, timeout=5)

        def fetch(_key: str, _deadline_at=None) -> dict:
            barrier.wait()
            return self._usage()

        with mock.patch.object(
            claude, "_fetch_session_account_usage", side_effect=fetch
        ):
            usages = claude._fetch_session_usages_uncached(accounts)
        self.assertEqual(len(usages), 2)
        self.assertTrue(all("_error" not in usage for usage in usages))

    def test_the_internal_deadline_stays_below_the_provider_deadline(self) -> None:
        from agent_quota import PROVIDER_FETCH_TIMEOUT

        self.assertLess(claude.ACCOUNT_FETCH_DEADLINE, PROVIDER_FETCH_TIMEOUT)
        self.assertGreater(claude.MAX_CONCURRENT_ACCOUNT_FETCHES, 1)

    def test_the_internal_deadline_follows_a_shorter_outer_deadline(self) -> None:
        with mock.patch.object(common, "ACTIVE_PROVIDER_TIMEOUT", 2.0):
            self.assertEqual(claude._account_deadline(), 1.0)
        # The original 50 ms reproduction: the internal deadline stays
        # strictly below even a sub-100 ms outer timeout.
        with mock.patch.object(common, "ACTIVE_PROVIDER_TIMEOUT", 0.05):
            self.assertEqual(claude._account_deadline(), 0.025)
            self.assertLess(claude._account_deadline(), 0.05)
        with mock.patch.object(common, "ACTIVE_PROVIDER_TIMEOUT", None):
            self.assertEqual(claude._account_deadline(), claude.ACCOUNT_FETCH_DEADLINE)
        with mock.patch.object(common, "ACTIVE_PROVIDER_TIMEOUT", 60.0):
            # Never longer than the fixed default.
            self.assertEqual(claude._account_deadline(), claude.ACCOUNT_FETCH_DEADLINE)

    def test_a_positive_sub_millisecond_budget_never_starts_a_request(self) -> None:
        # curl_cffi sends int(timeout * 1000) to libcurl, so 0.5 ms becomes
        # TIMEOUT_MS=0, and libcurl treats zero as no timeout at all.
        now = 1000.0
        with mock.patch.object(claude.time, "monotonic", return_value=now):
            for remaining in (0.0001, 0.0005, 0.000999):
                with self.assertRaises(claude._AccountTimeout, msg=str(remaining)):
                    claude._budget_timeout(now + remaining)
            # Above the truncation boundary is still a usable bounded timeout.
            self.assertAlmostEqual(claude._budget_timeout(now + 0.0015), 0.0015)
            self.assertEqual(claude._budget_timeout(now + 5.0), 5.0)

    def test_a_short_outer_deadline_keeps_both_fingerprint_cards(self) -> None:
        import agent_quota

        accounts = self._accounts("outer-")
        release = threading.Event()

        def fetch(key: str, _deadline_at=None) -> dict:
            if key == "outer-2":
                release.wait(10)
            return self._usage()

        provider = _Provider(
            name="Claude",
            mode="usage",
            fetch=agent_quota._fetch_claude,
            adapt=lambda item: [Metric("5h", "90%", 90, is_remaining=True)],
            plan=lambda item: item["identity"]["plan"],
            user=lambda item: "Unknown",
        )
        try:
            with tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.object(common, "CACHE_DIR", Path(tmp)), \
                    mock.patch.object(
                        claude, "load_claude_accounts", return_value=accounts
                    ), mock.patch.object(
                        claude, "_fetch_session_account_usage", side_effect=fetch
                    ):
                statuses = agent_quota.fetch_all(
                    {"claude": provider}, None, timeout=2.0
                )
        finally:
            release.set()
        self.assertEqual(
            [status.workspace_id for status in statuses],
            [claude.key_fingerprint("outer-1"), claude.key_fingerprint("outer-2")],
        )
        self.assertEqual(statuses[0].state, "ok")
        self.assertEqual(statuses[1].state, "net_err")
        self.assertIn("timed out", statuses[1].error)

    def test_a_held_cache_lock_keeps_the_healthy_card(self) -> None:
        import agent_quota

        accounts = self._accounts("locked-")
        release = threading.Event()

        def fetch(key: str, _deadline_at=None) -> dict:
            if key == "locked-2":
                release.wait(10)
            return self._usage()

        provider = _Provider(
            name="Claude",
            mode="usage",
            fetch=agent_quota._fetch_claude,
            adapt=lambda item: [Metric("5h", "90%", 90, is_remaining=True)],
            plan=lambda item: item["identity"]["plan"],
            user=lambda item: "Unknown",
        )
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            # Another process is updating the account cache right now.
            (cache_dir / "claude-accounts.updating").write_text("", encoding="utf-8")
            try:
                with mock.patch.object(common, "CACHE_DIR", cache_dir), \
                        mock.patch.object(
                            claude, "load_claude_accounts", return_value=accounts
                        ), mock.patch.object(
                            claude, "_fetch_session_account_usage", side_effect=fetch
                        ):
                    statuses = agent_quota.fetch_all(
                        {"claude": provider}, None, timeout=0.05
                    )
                    release.set()
                    if len(statuses) == 1 and not statuses[0].workspace_id:
                        # Pre-fix the provider is still waiting on the cache
                        # marker after the outer timeout.  Let it finish under
                        # the mock, so this probe never makes real requests.
                        time.sleep(3.5)
            finally:
                release.set()
        self.assertEqual(
            [(status.workspace_id, status.state) for status in statuses],
            [
                (claude.key_fingerprint("locked-1"), "ok"),
                (claude.key_fingerprint("locked-2"), "net_err"),
            ],
        )

    def test_a_stale_mismatched_cache_and_held_marker_keep_the_healthy_card(self) -> None:
        import agent_quota

        accounts = self._accounts("stale-")
        release = threading.Event()

        def fetch(key: str, _deadline_at=None) -> dict:
            if key == "stale-2":
                release.wait(10)
            return self._usage()

        provider = _Provider(
            name="Claude",
            mode="usage",
            fetch=agent_quota._fetch_claude,
            adapt=lambda item: [Metric("5h", "90%", 90, is_remaining=True)],
            plan=lambda item: item["identity"]["plan"],
            user=lambda item: "Unknown",
        )
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            cache = cache_dir / "claude-accounts.json"
            cache.write_text(
                json.dumps([
                    {
                        "identity": {
                            "plan": "Other",
                            "workspace_id": "other",
                            "key_fingerprint": "other",
                        }
                    }
                ]),
                encoding="utf-8",
            )
            old = time.time() - 121
            os.utime(cache, (old, old))
            (cache_dir / "claude-accounts.updating").write_text("", encoding="utf-8")
            try:
                with mock.patch.object(common, "CACHE_DIR", cache_dir), \
                        mock.patch.object(
                            claude, "load_claude_accounts", return_value=accounts
                        ), mock.patch.object(
                            claude, "_fetch_session_account_usage", side_effect=fetch
                        ):
                    statuses = agent_quota.fetch_all(
                        {"claude": provider}, None, timeout=0.05
                    )
                    release.set()
                    if len(statuses) == 1 and not statuses[0].workspace_id:
                        # Pre-fix the provider is still waiting on the marker.
                        time.sleep(3.5)
            finally:
                release.set()
        self.assertEqual(
            [(status.workspace_id, status.state) for status in statuses],
            [
                (claude.key_fingerprint("stale-1"), "ok"),
                (claude.key_fingerprint("stale-2"), "net_err"),
            ],
        )

    def test_the_original_50ms_deadline_keeps_the_healthy_card(self) -> None:
        import agent_quota

        accounts = self._accounts("tiny-")
        release = threading.Event()

        def fetch(key: str, _deadline_at=None) -> dict:
            if key == "tiny-2":
                release.wait(10)
            return self._usage()

        provider = _Provider(
            name="Claude",
            mode="usage",
            fetch=agent_quota._fetch_claude,
            adapt=lambda item: [Metric("5h", "90%", 90, is_remaining=True)],
            plan=lambda item: item["identity"]["plan"],
            user=lambda item: "Unknown",
        )
        try:
            with tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.object(common, "CACHE_DIR", Path(tmp)), \
                    mock.patch.object(
                        claude, "load_claude_accounts", return_value=accounts
                    ), mock.patch.object(
                        claude, "_fetch_session_account_usage", side_effect=fetch
                    ):
                statuses = agent_quota.fetch_all(
                    {"claude": provider}, None, timeout=0.05
                )
        finally:
            release.set()
        self.assertEqual(
            [(status.workspace_id, status.state) for status in statuses],
            [
                (claude.key_fingerprint("tiny-1"), "ok"),
                (claude.key_fingerprint("tiny-2"), "net_err"),
            ],
        )

    def test_queued_accounts_never_start_after_the_deadline(self) -> None:
        accounts = [
            {"key": f"queued-{index}", "title": f"Q{index}", "index": index + 1}
            for index in range(6)
        ]
        started: list[str] = []
        release = threading.Event()

        def fetch(key: str, _deadline_at=None) -> dict:
            started.append(key)
            release.wait(5)
            return self._usage()

        try:
            # Keep the mock active while the released slots open: a queued
            # account must not use them after its deadline.
            with mock.patch.object(
                claude, "_fetch_session_account_usage", side_effect=fetch
            ), mock.patch.object(claude, "ACCOUNT_FETCH_DEADLINE", 0.2):
                usages = claude._fetch_session_usages_uncached(accounts)
                self.assertEqual(len(usages), 6)
                self.assertEqual(
                    len(started), claude.MAX_CONCURRENT_ACCOUNT_FETCHES
                )
                release.set()
                time.sleep(0.2)
                self.assertEqual(
                    len(started), claude.MAX_CONCURRENT_ACCOUNT_FETCHES
                )
        finally:
            release.set()

    def test_repeated_refreshes_do_not_accumulate_requests(self) -> None:
        accounts = [
            {"key": f"refresh-{index}", "title": f"R{index}", "index": index + 1}
            for index in range(6)
        ]
        started: list[str] = []
        release = threading.Event()

        def fetch(key: str, _deadline_at=None) -> dict:
            started.append(key)
            release.wait(5)
            return self._usage()

        try:
            with mock.patch.object(
                claude, "_fetch_session_account_usage", side_effect=fetch
            ), mock.patch.object(claude, "ACCOUNT_FETCH_DEADLINE", 0.2):
                first = claude._fetch_session_usages_uncached(accounts)
                second = claude._fetch_session_usages_uncached(accounts)
            self.assertEqual(len(first), 6)
            self.assertEqual(len(second), 6)
            # The second refresh reuses the outstanding fetches and shares the
            # slot limit; it cannot add another wave of blocked requests.
            self.assertEqual(len(started), claude.MAX_CONCURRENT_ACCOUNT_FETCHES)
        finally:
            release.set()

    def test_a_rejected_key_is_not_retried_for_every_impersonation(self) -> None:
        calls: list[str] = []

        class Response:
            def __init__(self, status: int) -> None:
                self.status_code = status

            def raise_for_status(self) -> None:
                return None

            def json(self) -> dict:
                return {}

        class Session:
            def __init__(self, impersonate=None) -> None:
                self.impersonate = impersonate
                self.cookies: dict = {}

            def get(self, url: str, **_kwargs) -> Response:
                calls.append(url)
                return Response(401 if url == claude.ORGANIZATIONS_URL else 200)

        with mock.patch.object(
            claude, "requests", SimpleNamespace(Session=Session)
        ):
            with self.assertRaisesRegex(RuntimeError, "401"):
                claude._fetch_session_account_usage("k1")
        self.assertEqual(calls.count(claude.ORGANIZATIONS_URL), 1)


class ClaudeMalformedResponseTests(unittest.TestCase):
    def _session(
        self, usage_body: object, account_body: object = None
    ) -> SimpleNamespace:
        if account_body is None:
            account_body = {"full_name": "Ada"}
        class Response:
            status_code = 200

            def __init__(self, body: object) -> None:
                self._body = body

            def raise_for_status(self) -> None:
                return None

            def json(self) -> object:
                return self._body

        class Session:
            def __init__(self, impersonate=None) -> None:
                self.impersonate = impersonate
                self.cookies: dict = {}

            def get(self, url: str, **_kwargs) -> Response:
                if url == claude.ORGANIZATIONS_URL:
                    return Response([{"uuid": "org-1"}])
                if url == claude.ACCOUNT_URL:
                    return Response(account_body)
                if url.endswith("/usage"):
                    return Response(usage_body)
                return Response({})

        return SimpleNamespace(Session=Session)

    def test_a_null_limit_value_is_an_error(self) -> None:
        with mock.patch.object(
            claude, "requests", self._session({"limits": [{"percent": None}]})
        ):
            with self.assertRaisesRegex(RuntimeError, "invalid response"):
                claude._fetch_session_account_usage("k1")

    def test_a_nonnumeric_legacy_limit_value_is_an_error(self) -> None:
        with mock.patch.object(
            claude,
            "requests",
            self._session({"five_hour": {"utilization": "unavailable"}}),
        ):
            with self.assertRaisesRegex(RuntimeError, "invalid response"):
                claude._fetch_session_account_usage("k1")

    def test_a_nonfinite_limit_value_is_an_error(self) -> None:
        for body in (
            {"limits": [{"percent": float("nan")}]},
            {"limits": [{"percent": float("inf")}]},
            {"five_hour": {"utilization": float("nan")}},
        ):
            with self.subTest(body=body), mock.patch.object(
                claude, "requests", self._session(body)
            ):
                with self.assertRaisesRegex(RuntimeError, "invalid response"):
                    claude._fetch_session_account_usage("k1")

    def test_a_boole_limit_value_is_an_error(self) -> None:
        with mock.patch.object(
            claude, "requests", self._session({"limits": [{"percent": True}]})
        ):
            with self.assertRaisesRegex(RuntimeError, "invalid response"):
                claude._fetch_session_account_usage("k1")

    def test_a_valid_zero_utilization_is_preserved(self) -> None:
        body = {"limits": [{"kind": "session", "percent": 0}]}
        with mock.patch.object(claude, "requests", self._session(body)):
            fetched = claude._fetch_session_account_usage("k1")
        self.assertEqual(fetched["usage"], body)

    def test_malformed_windows_are_excluded_when_one_usable_remains(self) -> None:
        body = {
            "limits": [
                {"kind": "session", "percent": None},
                {"kind": "weekly_all", "percent": 10},
            ]
        }
        with mock.patch.object(claude, "requests", self._session(body)):
            fetched = claude._fetch_session_account_usage("k1")
        windows = claude.claude_limit_windows(fetched["usage"])
        self.assertEqual([label for label, _window in windows], ["7d"])

    def test_an_invalid_limit_value_exits_non_zero(self) -> None:
        accounts = [{"key": "bad-limit", "title": "Bad", "index": 1}]
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(
                    claude,
                    "requests",
                    self._session({"limits": [{"percent": None}]}),
                ), mock.patch.object(
                    claude, "load_claude_accounts", return_value=accounts
                ), mock.patch.object(common, "CACHE_DIR", Path(tmp)), \
                mock.patch.object(sys, "argv", ["claude"]), \
                mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                claude.main()
        self.assertNotEqual(raised.exception.code, 0)

    def test_an_empty_error_object_is_an_error(self) -> None:
        usage = {"error": {}, "five_hour": {"utilization": 10}}
        with mock.patch.object(claude, "requests", self._session(usage)):
            with self.assertRaisesRegex(RuntimeError, "error response"):
                claude._fetch_session_account_usage("k1")

    def test_an_empty_error_object_in_an_account_is_an_error(self) -> None:
        usage = {"limits": [{"kind": "session", "percent": 10}]}
        account = {"error": {}, "full_name": "Ada"}
        with mock.patch.object(
            claude, "requests", self._session(usage, account_body=account)
        ):
            with self.assertRaisesRegex(RuntimeError, "error response"):
                claude._fetch_session_account_usage("k1")

    def test_a_none_error_key_is_an_error(self) -> None:
        usage = {"error": None, "five_hour": {"utilization": 10}}
        with mock.patch.object(claude, "requests", self._session(usage)):
            with self.assertRaisesRegex(RuntimeError, "error response"):
                claude._fetch_session_account_usage("k1")

    def test_an_error_payload_is_a_controlled_error(self) -> None:
        with mock.patch.object(
            claude, "requests", self._session({"error": "unavailable"})
        ):
            with self.assertRaisesRegex(RuntimeError, "error response") as raised:
                claude._fetch_session_account_usage("k1")
        # The raw payload must not be echoed into the cached error text.
        self.assertNotIn("unavailable", str(raised.exception))

    def test_an_empty_limits_list_is_an_error(self) -> None:
        with mock.patch.object(
            claude, "requests", self._session({"limits": []})
        ):
            with self.assertRaisesRegex(RuntimeError, "invalid response"):
                claude._fetch_session_account_usage("k1")

    def test_an_account_without_identity_fields_is_an_error(self) -> None:
        usage = {"limits": [{"kind": "session", "percent": 1}]}
        with mock.patch.object(
            claude, "requests", self._session(usage, account_body={"foo": "bar"})
        ):
            with self.assertRaisesRegex(RuntimeError, "invalid response"):
                claude._fetch_session_account_usage("k1")

    def test_an_error_payload_exits_non_zero(self) -> None:
        accounts = [{"key": "error-payload", "title": "Bad", "index": 1}]
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(
                    claude, "requests", self._session({"error": "unavailable"})
                ), mock.patch.object(
                    claude, "load_claude_accounts", return_value=accounts
                ), mock.patch.object(common, "CACHE_DIR", Path(tmp)), \
                mock.patch.object(sys, "argv", ["claude"]), \
                mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                claude.main()
        self.assertNotEqual(raised.exception.code, 0)

    def test_a_null_usage_body_is_an_error(self) -> None:
        with mock.patch.object(claude, "requests", self._session(None)):
            with self.assertRaisesRegex(RuntimeError, "invalid response"):
                claude._fetch_session_account_usage("k1")

    def test_a_null_usage_body_exits_non_zero(self) -> None:
        accounts = [{"key": "null-exit", "title": "Bad", "index": 1}]
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(claude, "requests", self._session(None)), \
                mock.patch.object(
                    claude, "load_claude_accounts", return_value=accounts
                ), mock.patch.object(common, "CACHE_DIR", Path(tmp)), \
                mock.patch.object(sys, "argv", ["claude"]), \
                mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                claude.main()
        self.assertNotEqual(raised.exception.code, 0)

    def test_an_empty_account_body_is_an_error(self) -> None:
        usage = {"limits": [{"kind": "session", "percent": 1}]}
        with mock.patch.object(
            claude, "requests", self._session(usage, account_body={})
        ):
            with self.assertRaisesRegex(RuntimeError, "invalid response"):
                claude._fetch_session_account_usage("k1")

    def test_an_empty_usage_body_is_an_error(self) -> None:
        with mock.patch.object(
            claude, "requests", self._session({}, account_body={"full_name": "Ada"})
        ):
            with self.assertRaisesRegex(RuntimeError, "invalid response"):
                claude._fetch_session_account_usage("k1")

    def test_an_empty_account_body_exits_non_zero(self) -> None:
        accounts = [{"key": "empty-account", "title": "Bad", "index": 1}]
        usage = {"limits": [{"kind": "session", "percent": 1}]}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(
                    claude, "requests", self._session(usage, account_body={})
                ), mock.patch.object(
                    claude, "load_claude_accounts", return_value=accounts
                ), mock.patch.object(common, "CACHE_DIR", Path(tmp)), \
                mock.patch.object(sys, "argv", ["claude"]), \
                mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                claude.main()
        self.assertNotEqual(raised.exception.code, 0)

    def test_a_null_usage_body_fails_the_cli(self) -> None:
        accounts = [{"key": "null-usage", "title": "Bad", "index": 1}]
        with mock.patch.object(claude, "requests", self._session(None)):
            usages = claude._fetch_session_usages_uncached(accounts)
        output = io.StringIO()
        with mock.patch("sys.stdout", output):
            self.assertFalse(claude.print_cli(usages))
        self.assertIn("invalid response", output.getvalue())


class ClaudeCachePermissionTests(unittest.TestCase):
    def test_rewriting_an_existing_permissive_cache_makes_it_private(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            cache = cache_dir / "claude-accounts.json"
            cache.write_text("[]", encoding="utf-8")
            os.chmod(cache, 0o664)
            with mock.patch.object(common, "CACHE_DIR", cache_dir):
                common.get_cached_or_fetch(
                    "claude-accounts", lambda: [{"workspace_id": "x"}], ttl=0
                )
            mode = cache.stat().st_mode
        self.assertEqual(mode & 0o777, 0o600)


class ClaudeCacheWriteTests(unittest.TestCase):
    def test_a_serialization_failure_does_not_close_the_descriptor_twice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            cache = cache_dir / "claude-accounts.json"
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
                    mock.patch.object(
                        common.json, "dump", side_effect=OSError("disk full")
                    ), mock.patch.object(common.os, "open", side_effect=track_open), \
                    mock.patch.object(common.os, "close", side_effect=track_close):
                data = common.get_cached_or_fetch(
                    "claude-accounts", lambda: ["x"], ttl=0
                )
        self.assertEqual(data, ["x"])
        opens = [index for index, (kind, _fd) in enumerate(events) if kind == "open"]
        self.assertTrue(opens)
        # The marker's touch may close a descriptor (possibly reusing the
        # number) before the cache is opened.  A close after the cache open is
        # the double close fdopen already performed.
        self.assertFalse(
            any(kind == "close" for kind, _fd in events[opens[0] + 1:])
        )


class ClaudeWorkerStartupTests(unittest.TestCase):
    def test_a_thread_start_failure_leaves_no_registry_entry(self) -> None:
        accounts = [{"key": "startup-fail", "title": "X", "index": 1}]
        with mock.patch.object(
            claude.threading.Thread, "start", side_effect=RuntimeError("no thread")
        ):
            with self.assertRaises(RuntimeError):
                claude._fetch_session_usages_uncached(accounts)
        with claude._ACCOUNT_FETCHES_LOCK:
            self.assertEqual(claude._ACCOUNT_FETCHES, {})


class ClaudeCacheUpgradeTests(unittest.TestCase):
    def test_a_cache_hit_tightens_a_loose_cache_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            cache = cache_dir / "claude-accounts.json"
            cache.write_text("[]", encoding="utf-8")
            os.chmod(cache, 0o664)
            with mock.patch.object(common, "CACHE_DIR", cache_dir):
                common.get_cached_or_fetch(
                    "claude-accounts", lambda: [{"workspace_id": "x"}], ttl=60
                )
            mode = cache.stat().st_mode
        self.assertEqual(mode & 0o777, 0o600)

    def test_an_untightenable_loose_cache_is_not_reused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            cache = cache_dir / "claude-accounts.json"
            cache.write_text(json.dumps(["old"]), encoding="utf-8")
            os.chmod(cache, 0o664)
            with mock.patch.object(common, "CACHE_DIR", cache_dir), \
                    mock.patch.object(
                        common.os, "chmod", side_effect=PermissionError("denied")
                    ):
                data = common.get_cached_or_fetch(
                    "claude-accounts", lambda: ["new"], ttl=60
                )
            mode = cache.stat().st_mode
            text = cache.read_text(encoding="utf-8")
        self.assertEqual(data, ["new"])
        self.assertEqual(mode & 0o777, 0o600)
        self.assertEqual(json.loads(text), ["new"])

    def test_a_failed_fchmod_does_not_write_sensitive_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            cache = cache_dir / "claude-accounts.json"
            cache.write_text("old", encoding="utf-8")
            os.chmod(cache, 0o664)
            with mock.patch.object(common, "CACHE_DIR", cache_dir), \
                    mock.patch.object(
                        common.os, "fchmod", side_effect=OSError("no fchmod")
                    ):
                data = common.get_cached_or_fetch(
                    "claude-accounts", lambda: ["secret"], ttl=0
                )
            text = cache.read_text(encoding="utf-8")
        self.assertEqual(data, ["secret"])
        self.assertEqual(text, "old")


class ClaudeCliTests(unittest.TestCase):
    def _ok(self) -> dict:
        return {
            "identity": {"plan": "Work"},
            "limits": [{"kind": "session", "percent": 10}],
        }

    def _failed(self, message: str = "session key: 401 Unauthorized") -> dict:
        return {"identity": {"plan": "Work"}, "_error": {"message": message}}

    def test_a_failed_account_prints_a_sanitized_error(self) -> None:
        secret = "sk-ant-sid01-TESTKEY0002"
        output = io.StringIO()
        with mock.patch("sys.stdout", output):
            self.assertTrue(claude.print_cli([self._failed(f"rejected {secret}"), self._ok()]))
        text = output.getvalue()
        self.assertIn("Error             : rejected sk-ant-***", text)
        self.assertNotIn(secret, text)

    def test_print_cli_reports_whether_any_account_succeeded(self) -> None:
        with mock.patch("sys.stdout", io.StringIO()):
            self.assertFalse(claude.print_cli([self._failed()]))
            self.assertTrue(claude.print_cli([self._failed(), self._ok()]))

    def test_every_account_failing_exits_non_zero(self) -> None:
        with mock.patch.object(sys, "argv", ["claude"]), mock.patch.object(
            claude, "get_claude_usage", return_value=[self._failed()]
        ), mock.patch("sys.stdout", io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                claude.main()
        self.assertNotEqual(raised.exception.code, 0)

    def test_one_healthy_account_exits_zero(self) -> None:
        with mock.patch.object(sys, "argv", ["claude"]), mock.patch.object(
            claude, "get_claude_usage", return_value=[self._failed(), self._ok()]
        ), mock.patch("sys.stdout", io.StringIO()):
            claude.main()


class ClaudeSetupPromptTests(unittest.TestCase):
    def _run(
        self, answers: list[str], saved: list[dict] | None = None, console=None
    ) -> mock.Mock:
        from agent_quota import _maybe_prompt_for_claude_accounts

        with mock.patch.object(
            claude_accounts, "load_saved_accounts", return_value=saved or []
        ), mock.patch.object(claude_accounts, "save_claude_accounts") as save, \
                mock.patch("agent_quota.Confirm.ask", return_value=True), \
                mock.patch("agent_quota.Prompt.ask", side_effect=answers):
            _maybe_prompt_for_claude_accounts(console or mock.Mock())
        return save

    def test_prompt_saves_with_the_snapshot_it_displayed(self) -> None:
        saved = [{"key": "k1", "title": "Work", "index": 1}]
        save = self._run([""], saved=saved)
        save.assert_called_once_with(
            [], expected=claude_accounts.layout_accounts(saved)
        )

    def test_a_credential_replaced_during_the_prompts_is_not_deleted(self) -> None:
        from agent_quota import _maybe_prompt_for_claude_accounts

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "claude.conf"
            claude_accounts.save_claude_accounts(
                [{"key": "old", "title": "Work"}], path
            )
            output = io.StringIO()

            def answer(_prompt, *_args, **_kwargs):
                # Another session rotates the credential while setup prompts.
                path.write_text(
                    "CLAUDE_SESSION_KEY_1=new\nCLAUDE_TITLE_1=Work\n",
                    encoding="utf-8",
                )
                return ""

            with mock.patch.object(
                claude_accounts, "CLAUDE_CONFIG_PATH", path
            ), mock.patch.object(
                agent_quota.Confirm, "ask", return_value=True
            ), mock.patch.object(agent_quota.Prompt, "ask", side_effect=answer):
                _maybe_prompt_for_claude_accounts(
                    agent_quota.Console(file=output, width=300)
                )
            text = path.read_text(encoding="utf-8")
        self.assertIn("new", text)
        self.assertIn("changed since", output.getvalue())

    def test_a_bracketed_saved_title_does_not_crash_the_summary(self) -> None:
        saved = [{"key": "k1", "title": "Work [/invalid]", "index": 1}]
        output = io.StringIO()
        console = agent_quota.Console(file=output, width=300)
        save = self._run([""], saved=saved, console=console)
        self.assertIn("Work [/invalid]", output.getvalue())
        save.assert_called_once()

    def test_an_unmatched_tag_in_a_duplicate_title_is_escaped(self) -> None:
        output = io.StringIO()
        console = agent_quota.Console(file=output, width=300)
        save = self._run(
            ["k1", "Work [/invalid]", "k2", "Work [/invalid]", "Other", ""],
            console=console,
        )
        save.assert_called_once_with(
            [
                {"key": "k1", "title": "Work [/invalid]"},
                {"key": "k2", "title": "Other"},
            ],
            expected=[],
        )
        self.assertIn("title already used", output.getvalue())

    def test_prompt_collects_named_accounts(self) -> None:
        save = self._run(["k1", "", "k2", "Work", ""])
        save.assert_called_once_with(
            [
                {"key": "k1", "title": "Claude"},
                {"key": "k2", "title": "Work"},
            ],
            expected=[],
        )

    def test_duplicate_title_is_asked_again(self) -> None:
        save = self._run(["k1", "Work", "k2", "Work", "Personal", ""])
        save.assert_called_once_with(
            [
                {"key": "k1", "title": "Work"},
                {"key": "k2", "title": "Personal"},
            ],
            expected=[],
        )

    def test_duplicate_key_is_asked_again(self) -> None:
        save = self._run(["k1", "", "k1", "k2", "", ""])
        save.assert_called_once_with(
            [
                {"key": "k1", "title": "Claude"},
                {"key": "k2", "title": "Claude 2"},
            ],
            expected=[],
        )


if __name__ == "__main__":
    unittest.main()
