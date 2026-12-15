import tempfile
import unittest
from pathlib import Path
from unittest import mock

import providers.go as go
import go_accounts
from agent_quota import Metric, _Provider, fetch_one
from tests.isolated_home import IsolatedHome


_HOME = IsolatedHome()
setUpModule = _HOME.start
tearDownModule = _HOME.stop


def write_conf(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


class GoAccountConfigTests(unittest.TestCase):
    def test_reads_numbered_accounts_in_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "go.conf"
            write_conf(
                path,
                "# comment\n"
                "GO_API_KEY_2=second\n"
                "GO_TITLE_2=Work\n"
                "GO_API_KEY_1=first\n"
                "GO_TITLE_1=Personal\n"
                "GO_API_KEY_1=winner\n",
            )
            accounts = go.load_go_accounts(path, fallback_to_auth=False)
        self.assertEqual(
            accounts,
            [
                {"key": "winner", "title": "Personal", "index": 1},
                {"key": "second", "title": "Work", "index": 2},
            ],
        )

    def test_retired_account_count_does_not_hide_accounts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "go.conf"
            write_conf(
                path,
                "GO_ACCOUNT_COUNT=1\n"
                "GO_API_KEY_1=first\n"
                "GO_API_KEY_2=second\n",
            )
            accounts = go.load_go_accounts(path, fallback_to_auth=False)
            self.assertEqual([account["key"] for account in accounts], ["first", "second"])
            go_accounts.save_go_accounts(accounts, path)
            text = path.read_text(encoding="utf-8")
        self.assertNotIn("GO_ACCOUNT_COUNT=1", text)

    def test_empty_keys_are_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "go.conf"
            write_conf(path, "GO_API_KEY_1=\nGO_API_KEY_2=kept\n")
            accounts = go.load_go_accounts(path, fallback_to_auth=False)
        self.assertEqual([account["key"] for account in accounts], ["kept"])

    def test_falls_back_to_auth_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "missing.conf"
            with mock.patch.object(go, "_load_api_key", return_value="auth-key"):
                accounts = go.load_go_accounts(path)
        self.assertEqual(
            accounts,
            [{"key": "auth-key", "title": "", "index": 1, "source": "auth.json"}],
        )

    def test_save_prunes_trailing_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "go.conf"
            go_accounts.save_go_accounts(
                [
                    {"key": "a", "title": "A"},
                    {"key": "b", "title": "B"},
                ],
                path,
            )
            go_accounts.save_go_accounts([{"key": "a", "title": "A"}], path)
            accounts = go.load_go_accounts(path, fallback_to_auth=False)
            text = path.read_text(encoding="utf-8")
            mode = path.stat().st_mode
        self.assertEqual(accounts, [{"key": "a", "title": "A", "index": 1}])
        self.assertNotIn("GO_API_KEY_2", text)
        self.assertNotIn("GO_ACCOUNT_COUNT", text)
        self.assertEqual(mode & 0o777, 0o600)

    def test_duplicate_titles_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "go.conf"
            with self.assertRaisesRegex(ValueError, "must be unique"):
                go_accounts.save_go_accounts(
                    [
                        {"key": "a", "title": "Work"},
                        {"key": "b", "title": "Work"},
                    ],
                    path,
                )
            self.assertFalse(path.exists())

    def test_a_rejected_title_leaves_the_file_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "go.conf"
            go_accounts.save_go_accounts([{"key": "a", "title": "ok"}], path)
            before = path.read_text(encoding="utf-8")
            with self.assertRaises(ValueError):
                go_accounts.save_go_accounts(
                    [
                        {"key": "a", "title": "ok"},
                        {"key": "b", "title": "a\u2028b"},
                    ],
                    path,
                )
            self.assertEqual(path.read_text(encoding="utf-8"), before)

    def test_legacy_unnumbered_key_is_cleared(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "go.conf"
            write_conf(path, "GO_API_KEY=legacy\nGO_TITLE=Old\n")
            go_accounts.save_go_accounts([{"key": "new", "title": "New"}], path)
            text = path.read_text(encoding="utf-8")
        self.assertNotIn("legacy", text)
        self.assertNotIn("GO_API_KEY=", text)
        self.assertNotIn("GO_TITLE=", text)

    def test_stale_index_spellings_are_ignored_and_cleared(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "go.conf"
            write_conf(
                path, "GO_API_KEY_0=zero\nGO_API_KEY_01=leading\nGO_API_KEY_1=one\n"
            )
            accounts = go.load_go_accounts(path, fallback_to_auth=False)
            self.assertEqual([account["key"] for account in accounts], ["one"])
            go_accounts.save_go_accounts([{"key": "new", "title": "New"}], path)
            text = path.read_text(encoding="utf-8")
        self.assertNotIn("zero", text)
        self.assertNotIn("leading", text)

    def test_all_accounts_load(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "go.conf"
            write_conf(
                path,
                "".join(f"GO_API_KEY_{index}=k{index}\n" for index in range(1, 13)),
            )
            accounts = go.load_go_accounts(path, fallback_to_auth=False)
        self.assertEqual(len(accounts), 12)

    def test_the_same_key_twice_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "go.conf"
            with self.assertRaisesRegex(ValueError, "listed twice"):
                go_accounts.save_go_accounts(
                    [{"key": "a", "title": "A"}, {"key": "a", "title": "B"}],
                    path,
                )


class GoAccountTitleTests(unittest.TestCase):
    def test_defaults_to_plan_name_then_numbered(self) -> None:
        accounts = [
            {"key": "a", "title": "", "index": 1},
            {"key": "b", "title": "", "index": 2},
        ]
        self.assertEqual(go.go_account_titles(accounts), ["Go", "Go 2"])

    def test_saved_title_wins(self) -> None:
        accounts = [{"key": "a", "title": "Personal", "index": 1}]
        self.assertEqual(go.go_account_titles(accounts), ["Personal"])

    def test_default_avoids_titles_in_use(self) -> None:
        accounts = [
            {"key": "a", "title": "Go 2", "index": 1},
            {"key": "b", "title": "", "index": 2},
        ]
        self.assertEqual(go.go_account_titles(accounts), ["Go 2", "Go"])

    def test_single_auth_account_keeps_bare_workspace(self) -> None:
        accounts = [{"key": "a", "title": "", "index": 1, "source": "auth.json"}]
        self.assertEqual(go._workspace_ids(accounts), [""])

    def test_workspace_ids_come_from_keys_not_titles(self) -> None:
        accounts = [
            {"key": "k1", "title": "Work", "index": 1},
            {"key": "k2", "title": "Home lab", "index": 2},
        ]
        self.assertEqual(
            go._workspace_ids(accounts),
            [go.key_fingerprint("k1"), go.key_fingerprint("k2")],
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
        self.assertEqual(go._workspace_ids(before), go._workspace_ids(after))

    def test_a_duplicate_key_in_a_hand_edited_file_gets_distinct_workspaces(self) -> None:
        accounts = [
            {"key": "k1", "title": "Work", "index": 1},
            {"key": "k1", "title": "Copy", "index": 2},
        ]
        ids = go._workspace_ids(accounts)
        self.assertEqual(ids[0], go.key_fingerprint("k1"))
        self.assertEqual(ids[1], f"{go.key_fingerprint('k1')}#2")


class GoAccountLayoutIdTests(unittest.TestCase):
    def test_renaming_an_account_keeps_its_layout_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "go.conf"
            go_accounts.save_go_accounts(
                [
                    {"key": "k1", "title": "Work"},
                    {"key": "k2", "title": "Home lab"},
                ],
                path,
            )
            before = go_accounts.layout_accounts(
                go_accounts.load_saved_accounts(path)
            )
            after = go_accounts.update_go_accounts(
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
            reloaded = go_accounts.layout_accounts(
                go_accounts.load_saved_accounts(path)
            )
        self.assertEqual(after[0]["title"], "Office")
        self.assertEqual(
            [account["workspaceId"] for account in after],
            [account["workspaceId"] for account in before],
        )
        self.assertEqual(reloaded, after)


class GoFetchTests(unittest.TestCase):
    def _accounts(self):
        return [
            {"key": "k1", "title": "Personal", "index": 1},
            {"key": "k2", "title": "Work", "index": 2},
        ]

    def test_returns_one_usage_per_account(self) -> None:
        windows = {"rolling": {"usage_percent": 10, "status": "ok"}}
        with mock.patch.object(go, "load_go_accounts", return_value=self._accounts()), \
                mock.patch.object(go, "_fetch_account_windows", return_value=windows) as fetch:
            usages = go._fetch_go_usage_uncached()
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual([u["identity"]["plan"] for u in usages], ["Personal", "Work"])
        self.assertEqual(
            [u["identity"]["workspace_id"] for u in usages],
            [go.key_fingerprint("k1"), go.key_fingerprint("k2")],
        )

    def test_one_failed_account_does_not_hide_the_other(self) -> None:
        windows = {"rolling": {"usage_percent": 10, "status": "ok"}}
        with mock.patch.object(go, "load_go_accounts", return_value=self._accounts()), \
                mock.patch.object(
                    go, "_fetch_account_windows", side_effect=[windows, RuntimeError("bad key")]
                ):
            usages = go._fetch_go_usage_uncached()
        self.assertEqual([u["identity"]["plan"] for u in usages], ["Personal", "Work"])
        self.assertNotIn("_error", usages[0])
        self.assertIn("bad key", usages[1]["_error"]["message"])

    def test_all_failed_accounts_still_get_one_item_each(self) -> None:
        with mock.patch.object(go, "load_go_accounts", return_value=self._accounts()), \
                mock.patch.object(
                    go, "_fetch_account_windows", side_effect=RuntimeError("bad key")
                ):
            usages = go._fetch_go_usage_uncached()
        self.assertEqual(len(usages), 2)
        self.assertTrue(all("_error" in usage for usage in usages))

    def test_a_failed_account_does_not_invalidate_the_cache(self) -> None:
        windows = {"rolling": {"usage_percent": 10, "status": "ok"}}
        accounts = self._accounts()
        with mock.patch.object(go, "_fetch_account_windows", side_effect=[RuntimeError("bad key"), windows]):
            usages = go._fetch_go_usage_uncached(accounts)
        titles = go.go_account_titles(accounts)
        expected = [
            (title, workspace_id, go.key_fingerprint(str(account["key"])))
            for account, title, workspace_id in zip(accounts, titles, go._workspace_ids(accounts))
        ]
        self.assertTrue(go._cache_matches(usages, expected))

    def test_error_results_get_a_shorter_ttl(self) -> None:
        self.assertEqual(go._ttl_for([{"windows": {}}]), go.CACHE_TTL)
        self.assertEqual(
            go._ttl_for([{"windows": {}, "_error": {"message": "x"}}]), go.ERROR_TTL
        )

    def test_cache_mismatch_triggers_refetch(self) -> None:
        accounts = self._accounts()[:1]
        fingerprint = go.key_fingerprint("k1")
        cached = [{"identity": {"plan": "Old", "workspace_id": "Old"}}]
        fresh = [{"identity": {"plan": "Personal", "workspace_id": "Personal", "key_fingerprint": fingerprint}}]
        with mock.patch.object(go, "load_go_accounts", return_value=accounts), \
                mock.patch.object(go, "get_cached_or_fetch", side_effect=[cached, fresh]) as fetch:
            self.assertEqual(go.get_go_usage(), fresh)
        self.assertEqual([call.kwargs["ttl"] for call in fetch.call_args_list], [120, 0])

    def test_replaced_key_invalidates_the_cache(self) -> None:
        accounts = self._accounts()[:1]
        old = [{"identity": {"plan": "Personal", "workspace_id": "Personal", "key_fingerprint": "old"}}]
        with mock.patch.object(go, "load_go_accounts", return_value=accounts), \
                mock.patch.object(go, "get_cached_or_fetch", side_effect=[old, old]) as fetch:
            go.get_go_usage()
        self.assertEqual([call.kwargs["ttl"] for call in fetch.call_args_list], [120, 0])


class GoStatusTests(unittest.TestCase):
    def test_failed_account_keeps_its_card(self) -> None:
        raw = [
            {
                "identity": {"plan": "Personal", "workspace_id": "Personal"},
                "windows": {"rolling": {"usage_percent": 10, "status": "ok"}},
            },
            {
                "identity": {"plan": "Work", "workspace_id": "Work"},
                "windows": {},
                "_error": {"message": "401 Unauthorized on /zen/go/v1/usage"},
            },
        ]
        provider = _Provider(
            name="OpenCode",
            mode="usage",
            fetch=lambda browsers: raw,
            adapt=lambda item: []
            if item.get("_error")
            else [Metric("5h", "90%", 90, is_remaining=True)],
            plan=lambda item: item["identity"]["plan"],
            user=lambda item: "Unknown",
        )
        statuses = fetch_one("go", provider, None)
        self.assertEqual(len(statuses), 2)
        self.assertEqual([status.workspace_id for status in statuses], ["Personal", "Work"])
        self.assertEqual([status.plan for status in statuses], ["Personal", "Work"])
        self.assertEqual(statuses[0].state, "ok")
        self.assertEqual(statuses[1].state, "auth_err")
        self.assertIn("401", statuses[1].error)


class GoConfRenderingTests(unittest.TestCase):
    def test_remove_assignments_keeps_crlf_comments_and_other_keys(self) -> None:
        text = "A=1\r\n# GO_API_KEY_9=commented\r\nGO_API_KEY_9=secret\r\nOTHER=2\r\n"
        self.assertEqual(
            go_accounts._remove_assignments(text, {"GO_API_KEY_9"}),
            "A=1\r\n# GO_API_KEY_9=commented\r\nOTHER=2\r\n",
        )

    def test_empty_title_removes_the_title_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "go.conf"
            go_accounts.save_go_accounts([{"key": "a", "title": "T"}], path)
            go_accounts.save_go_accounts([{"key": "a", "title": ""}], path)
            text = path.read_text(encoding="utf-8")
        self.assertIn("GO_API_KEY_1=a\n", text)
        self.assertNotIn("GO_TITLE", text)


class GoSetupPromptTests(unittest.TestCase):
    def _run(self, answers: list[str]) -> mock.Mock:
        from agent_quota import _maybe_prompt_for_go_accounts

        with mock.patch.object(go_accounts, "load_saved_accounts", return_value=[]), \
                mock.patch.object(go_accounts, "save_go_accounts") as save, \
                mock.patch("agent_quota.Confirm.ask", return_value=True), \
                mock.patch("agent_quota.Prompt.ask", side_effect=answers):
            _maybe_prompt_for_go_accounts(mock.Mock())
        return save

    def test_prompt_collects_named_accounts(self) -> None:
        save = self._run(["k1", "", "k2", "Work", ""])
        save.assert_called_once_with(
            [
                {"key": "k1", "title": "Go"},
                {"key": "k2", "title": "Work"},
            ]
        )

    def test_duplicate_title_is_asked_again(self) -> None:
        save = self._run(["k1", "Work", "k2", "Work", "Personal", ""])
        save.assert_called_once_with(
            [
                {"key": "k1", "title": "Work"},
                {"key": "k2", "title": "Personal"},
            ]
        )

    def test_duplicate_key_is_asked_again(self) -> None:
        save = self._run(["k1", "", "k1", "k2", "", ""])
        save.assert_called_once_with(
            [
                {"key": "k1", "title": "Go"},
                {"key": "k2", "title": "Go 2"},
            ]
        )


if __name__ == "__main__":
    unittest.main()
