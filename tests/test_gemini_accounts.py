"""Tests for saved Gemini refresh tokens and settings edits."""

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import call, patch

import toml_edit
from go_accounts import key_fingerprint
from tests.isolated_home import IsolatedHome


_HOME = IsolatedHome()
setUpModule = _HOME.start
teardownModule = _HOME.stop


class GeminiAccountTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "gemini.conf"

    def test_loads_numbered_tokens_in_numeric_order(self):
        import gemini_accounts as store

        self.assertEqual(store.GEMINI_CONFIG_PATH, Path.home() / ".config/agent-quota/gemini.conf")
        self.assertEqual(store.load_saved_accounts(self.path), [])
        self.path.write_text(
            "GEMINI_REFRESH_TOKEN_10=last==\nGEMINI_TITLE_10=Work\n"
            "GEMINI_TITLE_3=orphan\nGEMINI_REFRESH_TOKEN_3=  \n"
            "GEMINI_REFRESH_TOKEN_2=old\nGEMINI_REFRESH_TOKEN_2= first \n"
            "GEMINI_REFRESH_TOKEN_01=ignored\nGEMINI_REFRESH_TOKEN_0=ignored\n"
        )
        self.assertEqual(store.load_saved_accounts(self.path), [
            {"key": "first", "title": "", "id": "", "index": 2},
            {"key": "last==", "title": "Work", "id": "", "index": 10},
        ])

    def test_titles_skip_reserved_names(self):
        from gemini_accounts import account_titles

        self.assertEqual(account_titles([{}, {}, {}]), ["Gemini", "Gemini 2", "Gemini 3"])
        self.assertEqual(account_titles([{}, {"title": "Gemini"}, {}, {"title": "Gemini 3"}]),
                         ["Gemini 2", "Gemini", "Gemini 4", "Gemini 3"])

    def test_layout_exposes_only_titles_indexes_and_distinct_fingerprints(self):
        import gemini_accounts as store

        accounts = [{"key": "private-token", "index": i} for i in (1, 4)]
        fingerprint = key_fingerprint("private-token")
        self.assertEqual(store.workspace_ids(accounts), [fingerprint, fingerprint + "#2"])
        self.assertEqual(store.layout_accounts(accounts), [
            {"index": 1, "title": "Gemini", "workspaceId": fingerprint},
            {"index": 4, "title": "Gemini 2", "workspaceId": fingerprint + "#2"},
        ])

    def test_save_prunes_stale_lines_and_keeps_labels_and_comments(self):
        import gemini_accounts as store

        labels = b"# keep\r\nGEMINI_PLAN=Pro\r\nGEMINI_USER=user@example.org\r\nOTHER=yes\r\n"
        self.path.write_bytes(labels + (
            b"GEMINI_REFRESH_TOKEN=legacy\r\nGEMINI_TITLE=legacy\r\n"
            b"GEMINI_REFRESH_TOKEN_01=wrong\r\nGEMINI_TITLE_0=wrong\r\n"
            b"GEMINI_REFRESH_TOKEN_1=old\r\nGEMINI_REFRESH_TOKEN_1=duplicate\r\n"
            b"GEMINI_TITLE_1=obsolete\r\nGEMINI_REFRESH_TOKEN_9=gone\r\nGEMINI_TITLE_9=gone\r\n"
        ))
        store.save_gemini_accounts([{"key": " new "}], self.path)
        self.assertEqual(
            self.path.read_bytes(),
            labels + b"GEMINI_REFRESH_TOKEN_1=new\r\n"
            + f"GEMINI_ID_1={key_fingerprint('new')}\r\n".encode(),
        )
        store.save_gemini_accounts([], self.path)
        self.assertEqual(self.path.read_bytes(), labels)

    def test_locked_atomic_edits_renumber_and_keep_identity(self):
        import gemini_accounts as store

        with patch.object(toml_edit, "file_lock", wraps=toml_edit.file_lock) as lock:
            store.save_gemini_accounts([{"key": "drop"}, {"key": "keep"}], self.path)
            lock.assert_called_once_with(self.path)
            lock.reset_mock()
            before = store.layout_accounts(store.load_saved_accounts(self.path))
            with self.path.open() as old:
                result = store.update_gemini_accounts(
                    [{"index": 2, "title": " Work "}, {"key": "added"}], before, self.path
                )
                self.assertIn("GEMINI_REFRESH_TOKEN_1=drop", old.read())
            lock.assert_called_once_with(self.path)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        saved = store.load_saved_accounts(self.path)
        self.assertEqual(saved, [
            {"index": 1, "key": "keep", "title": "Work", "id": key_fingerprint("keep")},
            {"index": 2, "key": "added", "title": "", "id": key_fingerprint("added")},
        ])
        self.assertEqual(result, store.layout_accounts(saved))
        self.assertEqual(result[0]["workspaceId"], before[1]["workspaceId"])

    def test_stale_snapshot_cannot_remove_a_replaced_token(self):
        import gemini_accounts as store

        before = store.update_gemini_accounts([{"key": "original"}], [], self.path)
        store.save_gemini_accounts([{"key": "replacement"}], self.path, expected=before)
        with self.assertRaisesRegex(ValueError, "changed"):
            store.update_gemini_accounts([], before, self.path)
        with self.assertRaisesRegex(ValueError, "changed"):
            store.save_gemini_accounts([], self.path, expected=before)
        with self.assertRaises(ValueError):
            store.update_gemini_accounts([], None, self.path)
        self.assertEqual(store.load_saved_accounts(self.path)[0]["key"], "replacement")

    def test_invalid_edits_are_atomic_and_errors_hide_tokens(self):
        import gemini_accounts as store

        token = "private-refresh-token"
        snapshot = store.update_gemini_accounts([{"key": token}], [], self.path)
        original = self.path.read_bytes()
        for entries in (
            [{"index": token}], [{"index": token, "title": "bad\nname"}],
            [{"index": True}], [{"index": 1}, {"index": 1}],
            [{"index": 1, "key": token}], [{"index": 1}, {"key": token}],
            [{"key": " "}], [{"key": token + "\u2028bad"}],
            [{"key": "other"}, {"key": token, "title": "a\nb"}],
            [{"key": token, "title": "Work"}, {"key": "other", "title": "Work"}],
        ):
            with self.subTest(entries=entries), self.assertRaises(ValueError) as error:
                store.update_gemini_accounts(entries, snapshot, self.path)
            self.assertNotIn(token, str(error.exception))
            self.assertEqual(self.path.read_bytes(), original)
        with self.assertRaises(ValueError) as error:
            store.save_gemini_accounts([{"index": token, "key": ""}], self.path)
        self.assertNotIn(token, str(error.exception))
        self.assertEqual(self.path.read_bytes(), original)

    def test_saved_stable_id_keeps_identity_when_token_is_replaced(self):
        import gemini_accounts as store

        self.path.write_text(
            "GEMINI_REFRESH_TOKEN_1=old-token\nGEMINI_ID_1=frozen-id\n"
            "GEMINI_TITLE_1=Work\n"
        )
        accounts = store.load_saved_accounts(self.path)
        self.assertEqual(store.workspace_ids(accounts), ["frozen-id"])
        snapshot = store.layout_accounts(accounts)
        store.update_gemini_accounts([{"index": 1, "title": "Work"}], snapshot, self.path)
        self.assertIn("GEMINI_ID_1=frozen-id\n", self.path.read_text())
        self.path.write_text(
            self.path.read_text().replace("GEMINI_REFRESH_TOKEN_1=old-token",
                                          "GEMINI_REFRESH_TOKEN_1=new-token")
        )
        self.assertEqual(store.workspace_ids(store.load_saved_accounts(self.path)), ["frozen-id"])

    def test_refresh_saved_account_locks_and_persists_rotation_without_renumbering(self):
        import gemini_accounts as store

        self.path.write_text(
            "# keep\nGEMINI_PLAN=Pro\nGEMINI_CLIENT_ID=client\n"
            "GEMINI_REFRESH_TOKEN_1=first\nGEMINI_TITLE_1=Work\n"
            "GEMINI_REFRESH_TOKEN_2=second\nGEMINI_TITLE_2=Home\n"
        )
        account = store.load_saved_accounts(self.path)[0]
        original_fingerprint = key_fingerprint("first")
        with patch.object(toml_edit, "file_lock", wraps=toml_edit.file_lock) as lock:
            updated = store.refresh_saved_account(
                account, lambda token: ("access-new", "rotated-token"),
                self.path, deadline=time.monotonic() + 20,
            )
            # One short validation read, then one short rotation write. The
            # exchange between them does not hold the credential-file lock.
            self.assertEqual(lock.call_args_list, [call(self.path), call(self.path)])
        self.assertEqual(updated["key"], "rotated-token")
        self.assertEqual(updated["id"], original_fingerprint)
        self.assertEqual(updated["access_token"], "access-new")
        saved = store.load_saved_accounts(self.path)
        self.assertEqual(saved[0]["key"], "rotated-token")
        self.assertEqual(store.workspace_ids(saved), [original_fingerprint, key_fingerprint("second")])
        text = self.path.read_text()
        self.assertTrue(text.startswith("# keep\nGEMINI_PLAN=Pro\nGEMINI_CLIENT_ID=client\n"))
        self.assertIn("GEMINI_TITLE_1=Work\n", text)
        self.assertIn("GEMINI_REFRESH_TOKEN_2=second\n", text)
        self.assertIn(f"GEMINI_ID_1={original_fingerprint}\n", text)

    def test_failed_rotation_write_keeps_file_and_hides_tokens(self):
        import gemini_accounts as store

        self.path.write_text("GEMINI_REFRESH_TOKEN_1=first\n")
        before = self.path.read_bytes()
        account = store.load_saved_accounts(self.path)[0]
        bad_refresh = "bad-refresh\nsecret"
        with self.assertRaises(store.GeminiAccountError) as error:
            store.refresh_saved_account(
                account, lambda token: ("access-secret", bad_refresh),
                self.path, deadline=time.monotonic() + 20,
            )
        self.assertNotIn(bad_refresh, str(error.exception))
        self.assertNotIn("access-secret", str(error.exception))
        self.assertEqual(self.path.read_bytes(), before)

    def test_rotation_rewrites_the_effective_mixed_spelling(self):
        import gemini_accounts as store

        cases = [
            (
                "GEMINI_REFRESH_TOKEN_1=first\n"
                "GEMINI_REFRESH_TOKEN=effective\n"
                "GEMINI_ID_1=shadow-id\nGEMINI_ID=frozen-id\n",
                "effective",
                "GEMINI_REFRESH_TOKEN=rotated\n",
                "GEMINI_REFRESH_TOKEN_1=first\n",
                "GEMINI_ID=frozen-id\n",
                "GEMINI_ID_1=shadow-id\n",
            ),
            (
                "GEMINI_REFRESH_TOKEN=legacy\n"
                "GEMINI_REFRESH_TOKEN_1=effective\n"
                "GEMINI_ID=frozen-old\nGEMINI_ID_1=frozen-id\n",
                "effective",
                "GEMINI_REFRESH_TOKEN_1=rotated\n",
                "GEMINI_REFRESH_TOKEN=legacy\n",
                "GEMINI_ID_1=frozen-id\n",
                "GEMINI_ID=frozen-old\n",
            ),
        ]
        for original, effective, rotated, shadow_key, effective_id, shadow_id in cases:
            with self.subTest(original=original):
                self.path.write_text(original)
                account = store.load_saved_accounts(self.path)[0]
                exchanges = []

                def exchange(token):
                    exchanges.append(token)
                    return "access", "rotated"

                store.refresh_saved_account(
                    account, exchange, self.path,
                    deadline=time.monotonic() + 20,
                )
                loaded = store.load_saved_accounts(self.path)
                text = self.path.read_text()
                self.assertEqual(exchanges, [effective])
                self.assertEqual(loaded[0]["key"], "rotated")
                self.assertEqual(store.workspace_ids(loaded), ["frozen-id"])
                self.assertIn(rotated, text)
                self.assertIn(shadow_key, text)
                self.assertIn(effective_id, text)
                self.assertIn(shadow_id, text)

    def test_refresh_that_cannot_fit_before_the_deadline_is_not_started(self):
        import gemini_accounts as store

        self.path.write_text(
            "GEMINI_REFRESH_TOKEN_1=single-use\nGEMINI_TITLE_1=Work\n"
        )
        original = self.path.read_bytes()
        account = store.load_saved_accounts(self.path)[0]
        exchanges = []
        with self.assertRaises(store.GeminiRefreshDeferred):
            store.refresh_saved_account(
                account, lambda token: exchanges.append(token) or ("access", "rotated"),
                self.path, deadline=time.monotonic() + 1.0,
            )
        self.assertEqual(exchanges, [])
        self.assertEqual(self.path.read_bytes(), original)

    def test_duplicate_tokens_refresh_their_own_saved_row(self):
        import gemini_accounts as store

        self.path.write_text(
            "GEMINI_REFRESH_TOKEN_1=duplicate\nGEMINI_TITLE_1=One\n"
            "GEMINI_REFRESH_TOKEN_2=duplicate\nGEMINI_TITLE_2=Two\n"
        )
        accounts = store.load_saved_accounts(self.path)
        fingerprint = key_fingerprint("duplicate")
        self.assertEqual(store.workspace_ids(accounts), [fingerprint, fingerprint + "#2"])
        exchanges = []

        def exchange(token):
            exchanges.append(token)
            return "access-two", "rotated-two"

        updated = store.refresh_saved_account(
            accounts[1], exchange, self.path, deadline=time.monotonic() + 20,
        )
        saved = store.load_saved_accounts(self.path)
        text = self.path.read_text()
        self.assertEqual(exchanges, ["duplicate"])
        self.assertEqual(updated["key"], "rotated-two")
        self.assertEqual(saved[0]["key"], "duplicate")
        self.assertEqual(saved[1]["key"], "rotated-two")
        self.assertEqual(saved[0]["title"], "One")
        self.assertEqual(saved[1]["title"], "Two")
        self.assertIn("GEMINI_REFRESH_TOKEN_1=duplicate\n", text)
        self.assertIn("GEMINI_REFRESH_TOKEN_2=rotated-two\n", text)
        self.assertEqual(store.workspace_ids(saved), [fingerprint, fingerprint + "#2"])

    def test_duplicate_tokens_can_be_rotated_and_then_saved(self):
        import gemini_accounts as store

        self.path.write_text(
            "GEMINI_REFRESH_TOKEN_1=duplicate\nGEMINI_TITLE_1=One\n"
            "GEMINI_REFRESH_TOKEN_2=duplicate\nGEMINI_TITLE_2=Two\n"
        )
        fingerprint = key_fingerprint("duplicate")
        for turn, title in enumerate(("First", "Second"), 1):
            accounts = store.load_saved_accounts(self.path)
            store.refresh_saved_account(
                accounts[turn - 1], lambda token: (f"access-{turn}", f"rotated-token-{turn}"),
                self.path, deadline=time.monotonic() + 20,
            )
            loaded = store.load_saved_accounts(self.path)
            self.assertEqual(store.workspace_ids(loaded), [fingerprint, fingerprint + "#2"])
        saved = store.load_saved_accounts(self.path)
        snapshot = store.layout_accounts(saved)
        result = store.update_gemini_accounts([
            {"index": 1, "title": "Work One"}, {"index": 2, "title": "Work Two"},
        ], snapshot, self.path)
        self.assertEqual([item["title"] for item in result], ["Work One", "Work Two"])
        self.assertEqual([item["workspaceId"] for item in result], [fingerprint, fingerprint + "#2"])
        final = store.load_saved_accounts(self.path)
        self.assertEqual([item["key"] for item in final], ["rotated-token-1", "rotated-token-2"])
        self.assertEqual([item["id"] for item in final], [fingerprint, fingerprint + "#2"])

    def test_concurrent_refresh_of_one_row_runs_one_exchange(self):
        import gemini_accounts as store

        self.path.write_text(
            "GEMINI_REFRESH_TOKEN_1=refresh-token\nGEMINI_TITLE_1=Work\n"
        )
        account = store.load_saved_accounts(self.path)[0]
        started = threading.Event()
        release = threading.Event()
        exchanges = []

        def first_exchange(token):
            exchanges.append(token)
            started.set()
            release.wait(5)
            return "access-one", "rotated-one"

        refresh = threading.Thread(target=store.refresh_saved_account, args=(
            account, first_exchange, self.path), kwargs={"deadline": time.monotonic() + 20})
        refresh.start()
        self.assertTrue(started.wait(2))
        second_exchanges = []

        def second_exchange(token):
            second_exchanges.append(token)
            return "access-two", "rotated-two"

        before = time.monotonic()
        second = store.refresh_saved_account(
            account, second_exchange, self.path, deadline=time.monotonic() + 20,
        )
        elapsed = time.monotonic() - before
        try:
            self.assertEqual(exchanges, ["refresh-token"])
            self.assertEqual(second_exchanges, [])
            self.assertNotIn("access_token", second)
            self.assertLess(elapsed, 0.5)
        finally:
            release.set()
            refresh.join(5)
        self.assertFalse(refresh.is_alive())
        final = store.load_saved_accounts(self.path)[0]
        self.assertEqual(final["key"], "rotated-one")
        self.assertNotIn("GEMINI_REFRESHING", self.path.read_text())

    def test_failed_exchange_and_stale_guard_are_cleared(self):
        import gemini_accounts as store

        self.path.write_text(
            "GEMINI_REFRESH_TOKEN_1=refresh-token\nGEMINI_TITLE_1=Work\n"
        )
        account = store.load_saved_accounts(self.path)[0]
        with self.assertRaises(store.GeminiAccountError):
            store.refresh_saved_account(
                account, lambda token: (_ for _ in ()).throw(RuntimeError("boom")),
                self.path, deadline=time.monotonic() + 20,
            )
        self.assertNotIn("GEMINI_REFRESHING", self.path.read_text())
        guard = store._refresh_guard_key("refresh-token")
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(f"{guard}={time.time() - store.REFRESH_GUARD_SECONDS - 1:.6f}\n")
        updated = store.refresh_saved_account(
            account, lambda token: ("access", "rotated"),
            self.path, deadline=time.monotonic() + 20,
        )
        self.assertEqual(updated["key"], "rotated")
        self.assertNotIn("GEMINI_REFRESHING", self.path.read_text())

    def test_unwritable_file_allows_no_rotation_and_reports_write_failure(self):
        import gemini_accounts as store

        fingerprint = key_fingerprint("refresh-token")
        self.path.write_text(
            "GEMINI_REFRESH_TOKEN_1=refresh-token\n"
            f"GEMINI_ID_1={fingerprint}\nGEMINI_TITLE_1=Work\n"
        )
        original = self.path.read_bytes()
        account = store.load_saved_accounts(self.path)[0]
        with patch.object(
            toml_edit, "atomic_write_text", side_effect=PermissionError("read-only")
        ):
            unchanged = store.refresh_saved_account(
                account, lambda token: ("access-same", None),
                self.path, deadline=time.monotonic() + 20,
            )
        self.assertEqual(unchanged["key"], "refresh-token")
        self.assertEqual(unchanged["access_token"], "access-same")
        self.assertEqual(self.path.read_bytes(), original)
        with patch.object(
            toml_edit, "atomic_write_text", side_effect=PermissionError("read-only")
        ):
            with self.assertRaises(store.GeminiAccountError) as error:
                store.refresh_saved_account(
                    account, lambda token: ("access-new", "rotated-token"),
                    self.path, deadline=time.monotonic() + 20,
                )
        self.assertIn("could not be written", str(error.exception))
        self.assertNotIn("rotated-token", str(error.exception))
        self.assertEqual(self.path.read_bytes(), original)

    def test_unreadable_config_before_refresh_reports_read_error(self):
        import gemini_accounts as store

        self.path.write_text("GEMINI_REFRESH_TOKEN_1=refresh-token\n")
        account = store.load_saved_accounts(self.path)[0]
        self.path.write_bytes(b"\xff")
        exchanges = []
        with self.assertRaises(store.GeminiAccountError) as error:
            store.refresh_saved_account(
                account, lambda token: exchanges.append(token) or ("access", "rotated"),
                self.path, deadline=time.monotonic() + 20,
            )
        self.assertIn("read before the refresh", str(error.exception))
        self.assertEqual(exchanges, [])

    def test_invalid_saved_id_is_ignored_and_repaired_on_refresh(self):
        import gemini_accounts as store

        fingerprint = key_fingerprint("token")
        self.path.write_text(
            "GEMINI_REFRESH_TOKEN_1=token\nGEMINI_ID_1=../../escape\n"
            "GEMINI_TITLE_1=Work\n"
        )
        account = store.load_saved_accounts(self.path)[0]
        self.assertEqual(account["id"], "")
        self.assertEqual(store.workspace_ids([account]), [fingerprint])
        updated = store.refresh_saved_account(
            account, lambda token: ("access", "rotated"),
            self.path, deadline=time.monotonic() + 20,
        )
        text = self.path.read_text()
        self.assertEqual(updated["id"], fingerprint)
        self.assertIn(f"GEMINI_ID_1={fingerprint}\n", text)
        self.assertNotIn("../../escape", text)
        self.assertEqual(store.workspace_ids(store.load_saved_accounts(self.path)), [fingerprint])

    def test_oversized_existing_list_can_be_edited_but_cannot_grow(self):
        import gemini_accounts as store

        self.assertEqual(store.MAX_ACCOUNTS, 10)
        accounts = [{"key": str(i)} for i in range(store.MAX_ACCOUNTS + 1)]
        with self.assertRaises(ValueError):
            store.save_gemini_accounts(accounts, self.path)
        self.path.write_text("".join(
            f"GEMINI_REFRESH_TOKEN_{i}={i}\n" for i in range(1, len(accounts) + 1)
        ))
        store.save_gemini_accounts(accounts, self.path)
        snapshot = store.layout_accounts(store.load_saved_accounts(self.path))
        with self.assertRaises(ValueError):
            store.update_gemini_accounts(accounts + [{"key": "extra"}], snapshot, self.path)
