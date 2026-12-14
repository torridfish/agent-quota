"""Multi-account Claude: config store, stable layout ids, fetch wiring, fallback."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import claude_accounts
import providers.claude as claude
from agent_quota import Metric, _Provider, _plan_claude, fetch_one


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
                    {"index": 1, "title": "Work"},
                    {"index": 2, "title": "Home lab"},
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
            [call.kwargs["ttl"] for call in fetch.call_args_list],
            [claude.CACHE_TTL, 0],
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
            [call.kwargs["ttl"] for call in fetch.call_args_list],
            [claude.CACHE_TTL, 0],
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


if __name__ == "__main__":
    unittest.main()
