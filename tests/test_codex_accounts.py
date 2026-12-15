"""Codex multi-account support: codex.conf parsing, fetch wiring, and the
account-card identity the popup and settings page share."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import codex_accounts
import providers.codex as codex
from agent_quota import Metric, _Provider, _user_codex, fetch_one
from tests.isolated_home import IsolatedHome


_HOME = IsolatedHome()
setUpModule = _HOME.start
tearDownModule = _HOME.stop


def write_conf(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


class CodexAccountConfigTests(unittest.TestCase):
    def test_reads_numbered_accounts_in_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(
                path,
                "# comment\n"
                "CODEX_ACCESS_TOKEN_2=second\n"
                "CODEX_TITLE_2=Work\n"
                "CODEX_ACCESS_TOKEN_1=first\n"
                "CODEX_TITLE_1=Personal\n"
                "CODEX_ACCESS_TOKEN_1=winner\n",
            )
            accounts = codex_accounts.load_saved_accounts(path)
        self.assertEqual(
            accounts,
            [
                {
                    "key": "winner",
                    "refresh_token": "",
                    "account_id": "",
                    "title": "Personal",
                    "id": "",
                    "index": 1,
                },
                {
                    "key": "second",
                    "refresh_token": "",
                    "account_id": "",
                    "title": "Work",
                    "id": "",
                    "index": 2,
                },
            ],
        )

    def test_optional_lines_are_kept_per_account(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN_1=tok\n"
                "CODEX_REFRESH_TOKEN_1=refresh\n"
                "CODEX_ACCOUNT_ID_1=acc-1\n"
                "CODEX_TITLE_1=Work\n",
            )
            accounts = codex_accounts.load_saved_accounts(path)
        self.assertEqual(
            accounts,
            [
                {
                    "key": "tok",
                    "refresh_token": "refresh",
                    "account_id": "acc-1",
                    "title": "Work",
                    "id": "",
                    "index": 1,
                },
            ],
        )

    def test_empty_access_tokens_are_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN_1=\nCODEX_ACCESS_TOKEN_2=kept\n",
            )
            accounts = codex_accounts.load_saved_accounts(path)
        self.assertEqual([account["key"] for account in accounts], ["kept"])

    def test_save_prunes_trailing_entries_and_optional_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            codex_accounts.save_codex_accounts(
                [
                    {"key": "t1", "refresh_token": "r1", "title": "A"},
                    {"key": "t2", "title": "B"},
                ],
                path,
            )
            codex_accounts.save_codex_accounts([{"key": "t1", "title": "A"}], path)
            accounts = codex_accounts.load_saved_accounts(path)
            text = path.read_text(encoding="utf-8")
            mode = path.stat().st_mode
        self.assertEqual(
            accounts,
            [{
                "key": "t1",
                "refresh_token": "",
                "account_id": "",
                "title": "A",
                "id": codex_accounts.key_fingerprint("t1"),
                "index": 1,
            }],
        )
        self.assertNotIn("CODEX_ACCESS_TOKEN_2", text)
        self.assertNotIn("CODEX_REFRESH_TOKEN_1", text)
        self.assertNotIn("r1", text)
        self.assertNotIn("t2", text)
        self.assertEqual(mode & 0o777, 0o600)

    def test_stale_index_spellings_are_ignored_and_cleared(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN_0=zero\n"
                "CODEX_ACCESS_TOKEN_01=leading\n"
                "CODEX_ACCESS_TOKEN_1=one\n"
                "CODEX_REFRESH_TOKEN_01=stale\n",
            )
            accounts = codex_accounts.load_saved_accounts(path)
            self.assertEqual([account["key"] for account in accounts], ["one"])
            codex_accounts.save_codex_accounts([{"key": "new", "title": "New"}], path)
            text = path.read_text(encoding="utf-8")
        self.assertNotIn("zero", text)
        self.assertNotIn("leading", text)
        self.assertNotIn("stale", text)

    def test_duplicate_titles_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            with self.assertRaisesRegex(ValueError, "must be unique"):
                codex_accounts.save_codex_accounts(
                    [
                        {"key": "t1", "title": "Work"},
                        {"key": "t2", "title": "Work"},
                    ],
                    path,
                )
            self.assertFalse(path.exists())

    def test_the_same_access_token_twice_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            with self.assertRaisesRegex(ValueError, "listed twice"):
                codex_accounts.save_codex_accounts(
                    [{"key": "t1", "title": "A"}, {"key": "t1", "title": "B"}],
                    path,
                )

    def test_a_rejected_title_leaves_the_file_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            codex_accounts.save_codex_accounts([{"key": "t1", "title": "ok"}], path)
            before = path.read_text(encoding="utf-8")
            with self.assertRaises(ValueError):
                codex_accounts.save_codex_accounts(
                    [
                        {"key": "t1", "title": "ok"},
                        {"key": "t2", "title": "a\u2028b"},
                    ],
                    path,
                )
            self.assertEqual(path.read_text(encoding="utf-8"), before)

    def test_all_accounts_load(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(
                path,
                "".join(f"CODEX_ACCESS_TOKEN_{index}=t{index}\n" for index in range(1, 13)),
            )
            accounts = codex_accounts.load_saved_accounts(path)
        self.assertEqual(len(accounts), 12)

    def test_update_requires_expected_and_merges_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            codex_accounts.save_codex_accounts(
                [{"key": "t1", "refresh_token": "r1", "title": "Personal"}], path
            )
            with self.assertRaisesRegex(ValueError, "expected must be"):
                codex_accounts.update_codex_accounts([{"key": "t2"}], None)
            result = codex_accounts.update_codex_accounts(
                [{"index": 1, "title": "Work"}, {"key": "t2", "refresh_token": "r2"}],
                [{"index": 1, "title": "Personal"}],
                path,
            )
            saved = codex_accounts.load_saved_accounts(path)
        self.assertEqual(
            result,
            [
                {"index": 1, "title": "Work", "workspaceId": codex_accounts.key_fingerprint("r1")},
                {"index": 2, "title": "Codex", "workspaceId": codex_accounts.key_fingerprint("r2")},
            ],
        )
        self.assertEqual(saved[0]["refresh_token"], "r1")
        self.assertEqual(saved[0]["title"], "Work")
        self.assertEqual(saved[1]["key"], "t2")

    def test_update_rejects_an_unknown_or_boolean_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            codex_accounts.save_codex_accounts([{"key": "t1", "title": "A"}], path)
            expected = [{"index": 1, "title": "A"}]
            with self.assertRaisesRegex(ValueError, "unknown account index"):
                codex_accounts.update_codex_accounts([{"index": 4, "title": "x"}], expected, path)
            with self.assertRaisesRegex(ValueError, "unknown account index"):
                codex_accounts.update_codex_accounts([{"index": True, "title": "x"}], expected, path)

    def test_update_rejects_index_and_key_together(self) -> None:
        with self.assertRaisesRegex(ValueError, "not both"):
            codex_accounts.update_codex_accounts(
                [{"index": 1, "key": "t1"}], [], Path(tempfile.mkdtemp()) / "codex.conf"
            )


class CodexAccountTitleTests(unittest.TestCase):
    def test_defaults_to_codex_then_numbered(self) -> None:
        accounts = [
            {"key": "t1", "title": "", "index": 1},
            {"key": "t2", "title": "", "index": 2},
        ]
        self.assertEqual(codex_accounts.account_titles(accounts), ["Codex", "Codex 2"])

    def test_saved_title_wins_and_defaults_avoid_taken_titles(self) -> None:
        accounts = [
            {"key": "t1", "title": "Codex 2", "index": 1},
            {"key": "t2", "title": "", "index": 2},
        ]
        self.assertEqual(codex_accounts.account_titles(accounts), ["Codex 2", "Codex"])


class CodexAccountIdTests(unittest.TestCase):
    def test_ids_come_from_the_refresh_token_then_the_access_token(self) -> None:
        accounts = [
            {"key": "t1", "refresh_token": "r1", "title": "Work", "index": 1},
            {"key": "t2", "refresh_token": "", "title": "Home lab", "index": 2},
        ]
        self.assertEqual(
            codex_accounts.account_ids(accounts),
            [
                codex_accounts.key_fingerprint("r1"),
                codex_accounts.key_fingerprint("t2"),
            ],
        )

    def test_ids_survive_a_title_rename(self) -> None:
        before = [
            {"key": "t1", "refresh_token": "r1", "title": "Work", "index": 1},
            {"key": "t2", "refresh_token": "r2", "title": "Home lab", "index": 2},
        ]
        after = [
            {"key": "t1", "refresh_token": "r1", "title": "Office", "index": 1},
            {"key": "t2", "refresh_token": "r2", "title": "Home lab", "index": 2},
        ]
        self.assertEqual(codex_accounts.account_ids(before), codex_accounts.account_ids(after))

    def test_a_new_access_token_keeps_the_id_while_the_refresh_token_stays(self) -> None:
        accounts = [{"key": "t1", "refresh_token": "r1", "title": "Work", "index": 1}]
        rotated = [{"key": "t1-fresh", "refresh_token": "r1", "title": "Work", "index": 1}]
        self.assertEqual(
            codex_accounts.account_ids(accounts),
            codex_accounts.account_ids(rotated),
        )

    def test_replacing_both_tokens_is_a_new_credential(self) -> None:
        accounts = [{"key": "t1", "refresh_token": "r1", "title": "Work", "index": 1}]
        replaced = [{"key": "t2", "refresh_token": "r2", "title": "Work", "index": 1}]
        self.assertNotEqual(
            codex_accounts.account_ids(accounts),
            codex_accounts.account_ids(replaced),
        )

    def test_a_duplicate_token_in_a_hand_edited_file_gets_distinct_ids(self) -> None:
        accounts = [
            {"key": "t1", "refresh_token": "r1", "title": "Work", "index": 1},
            {"key": "t1", "refresh_token": "r1", "title": "Copy", "index": 2},
        ]
        ids = codex_accounts.account_ids(accounts)
        self.assertEqual(ids[0], codex_accounts.key_fingerprint("r1"))
        self.assertEqual(ids[1], f"{codex_accounts.key_fingerprint('r1')}#2")

    def test_layout_accounts_never_carries_tokens(self) -> None:
        accounts = [{"key": "t1", "refresh_token": "r1", "title": "Work", "index": 1}]
        for account in codex_accounts.layout_accounts(accounts):
            self.assertNotIn("key", account)
            self.assertNotIn("refresh_token", account)
            self.assertNotIn("t1", str(account))
            self.assertNotIn("r1", str(account))
            self.assertEqual(
                account["workspaceId"], codex_accounts.key_fingerprint("r1")
            )


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeSession:
    """Records requests and answers from a per-test script."""

    def __init__(self, script):
        self.script = script
        self.calls = []

    def get(self, url, headers=None, timeout=None):
        self.calls.append(("GET", url, headers))
        return self.script(("GET", url, headers))

    def cookies(self):
        return {}


def account_snapshot(**overrides):
    account = {
        "key": "tok",
        "refresh_token": "r1",
        "account_id": "",
        "title": "Work",
        "index": 1,
    }
    account.update(overrides)
    return account


def usage_ok(**payload):
    return {"plan_type": payload.pop("plan_type", "plus"), **payload}


class CodexAccountFetchTests(unittest.TestCase):
    def passthrough_cache(self, log=None):
        def fake(name, fetch, ttl=None, ttl_for=None):
            if log is not None:
                log.append((name, ttl))
            return fetch()

        return fake

    def test_saved_accounts_are_fetched_through_their_tokens(self) -> None:
        usage = {"rate_limit": {"primary_window": {"used_percent": 25}}, "plan_type": "plus"}
        seen_headers = {}

        def script(call):
            method, url, headers = call
            if url == "https://chatgpt.com/":
                return FakeResponse(200, {})
            seen_headers.update(headers)
            return FakeResponse(200, usage)

        accounts = [account_snapshot(account_id="acc-1")]
        with mock.patch.object(codex, "get_cached_or_fetch", self.passthrough_cache()), \
                mock.patch.object(codex.requests, "Session", return_value=FakeSession(script)):
            usages = codex._fetch_codex_account_usages_uncached(accounts)
        identity = usages[0]["identity"]
        self.assertTrue(identity["account"])
        self.assertEqual(identity["plan"], "Work")
        self.assertEqual(identity["account_title"], "Work")
        self.assertEqual(identity["source"], "codex.conf")
        self.assertEqual(identity["workspace_id"], codex_accounts.key_fingerprint("r1"))
        self.assertEqual(
            identity["credential_digest"],
            codex._credential_digest(accounts[0], "Work"),
        )
        self.assertEqual(seen_headers.get("Authorization"), "Bearer tok")
        self.assertEqual(seen_headers.get("ChatGPT-Account-Id"), "acc-1")

    def test_a_saved_title_wins_and_an_empty_title_keeps_the_usage_plan(self) -> None:
        def make_script():
            def script(call):
                method, url, headers = call
                if url == "https://chatgpt.com/":
                    return FakeResponse(200, {})
                return FakeResponse(200, {"plan_type": "plus"})

            return script

        named = [account_snapshot(key="t1", refresh_token="", title="Work")]
        unnamed = [account_snapshot(key="t2", refresh_token="", title="")]
        with mock.patch.object(codex, "get_cached_or_fetch", self.passthrough_cache()), \
                mock.patch.object(codex.requests, "Session", return_value=FakeSession(make_script())):
            named_usages = codex._fetch_codex_account_usages_uncached(named)
            unnamed_usages = codex._fetch_codex_account_usages_uncached(unnamed)
        self.assertEqual(named_usages[0]["identity"]["plan"], "Work")
        self.assertEqual(unnamed_usages[0]["identity"]["plan"], "plus")
        # The cache sees the CONFIGURED title, not the resolved display plan.
        self.assertEqual(named_usages[0]["identity"]["account_title"], "Work")
        self.assertEqual(unnamed_usages[0]["identity"]["account_title"], "")
        self.assertNotEqual(
            named_usages[0]["identity"]["workspace_id"],
            unnamed_usages[0]["identity"]["workspace_id"],
        )

    def refresh_script(self, *, fresh="fresh", rotated="rotated-2", calls=None):
        usage = {"plan_type": "pro"}

        def script(call):
            method, url, headers = call
            if url == "https://chatgpt.com/":
                return FakeResponse(200, {})
            if headers.get("Authorization") == f"Bearer {fresh}":
                return FakeResponse(200, usage)
            return FakeResponse(401, {})

        def post(url, json=None, **kwargs):
            if calls is not None:
                calls.append(json["refresh_token"])
            payload = {"access_token": fresh}
            if rotated:
                payload["refresh_token"] = rotated
            return FakeResponse(200, payload)

        return FakeSession(script), post, usage

    def test_a_rejected_access_token_is_refreshed_persisted_and_retried(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN_1=stale\n"
                "CODEX_REFRESH_TOKEN_1=single-use\n"
                "CODEX_TITLE_1=Work\n",
            )
            accounts = codex_accounts.load_saved_accounts(path)
            card_id = codex_accounts.key_fingerprint("single-use")
            calls = []
            session, post, usage = self.refresh_script(calls=calls)
            with mock.patch.object(codex_accounts, "CODEX_CONFIG_PATH", path), \
                    mock.patch.object(codex, "get_cached_or_fetch", self.passthrough_cache()), \
                    mock.patch.object(codex.requests, "Session", return_value=session), \
                    mock.patch.object(codex.requests, "post", side_effect=post):
                usages = codex._fetch_codex_account_usages_uncached(accounts)
            text = path.read_text(encoding="utf-8")
            saved = codex_accounts.load_saved_accounts(path)
        self.assertNotIn("_error", usages[0])
        self.assertEqual(usages[0], usage)
        self.assertEqual(calls, ["single-use"])
        # The rotated credentials are persisted, not kept in local variables.
        self.assertIn("CODEX_ACCESS_TOKEN_1=fresh", text)
        self.assertIn("CODEX_REFRESH_TOKEN_1=rotated-2", text)
        self.assertNotIn("CODEX_ACCESS_TOKEN_1=stale", text)
        self.assertNotIn("single-use", text)
        self.assertIn("CODEX_TITLE_1=Work", text)
        # The immutable card id freezes the layout across the rotation.
        self.assertIn(f"CODEX_ID_1={card_id}", text)
        self.assertEqual(saved[0]["id"], card_id)
        self.assertEqual(usages[0]["identity"]["workspace_id"], card_id)

    def test_two_successive_cycles_use_a_single_use_refresh_token_only_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN_1=stale\n"
                "CODEX_REFRESH_TOKEN_1=single-use\n"
                "CODEX_TITLE_1=Work\n",
            )
            calls = []
            card_ids = []
            for _cycle in range(2):
                accounts = codex_accounts.load_saved_accounts(path)
                session, post, _usage = self.refresh_script(calls=calls)
                with mock.patch.object(codex_accounts, "CODEX_CONFIG_PATH", path), \
                        mock.patch.object(codex, "get_cached_or_fetch", self.passthrough_cache()), \
                        mock.patch.object(codex.requests, "Session", return_value=session), \
                        mock.patch.object(codex.requests, "post", side_effect=post):
                    usages = codex._fetch_codex_account_usages_uncached(accounts)
                self.assertNotIn("_error", usages[0])
                card_ids.append(usages[0]["identity"]["workspace_id"])
            # The second cycle read the persisted fresh access token and its
            # rotated refresh token, so it never exchanged again.
            self.assertEqual(calls, ["single-use"])
            self.assertEqual(card_ids[0], card_ids[1])

    def test_a_stale_refresh_snapshot_reuses_the_persisted_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN_1=stale\nCODEX_REFRESH_TOKEN_1=single-use\n",
            )
            stale_snapshot = codex_accounts.load_saved_accounts(path)
            exchanges = []

            def exchange(refresh_token):
                exchanges.append(refresh_token)
                return "fresh", "rotated"

            first = codex_accounts.refresh_saved_account(
                stale_snapshot[0], exchange, path
            )
            # A second process that read the file before the first exchange
            # must not consume the now-consumed single-use token.
            second = codex_accounts.refresh_saved_account(
                stale_snapshot[0], exchange, path
            )
        self.assertEqual(exchanges, ["single-use"])
        self.assertEqual(first["key"], "fresh")
        self.assertEqual(second["key"], "fresh")
        self.assertEqual(second["refresh_token"], "rotated")
        self.assertEqual(first["id"], second["id"])

    def test_a_refresh_preserves_a_concurrent_title_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN_1=stale\nCODEX_REFRESH_TOKEN_1=single-use\n"
                "CODEX_TITLE_1=Work\n",
            )
            snapshot = codex_accounts.load_saved_accounts(path)
            # The settings page renames the account while this snapshot waits.
            codex_accounts.save_codex_accounts(
                [dict(snapshot[0], title="Office")], path
            )
            refreshed = codex_accounts.refresh_saved_account(
                snapshot[0], lambda token: ("fresh", "rotated"), path
            )
            saved = codex_accounts.load_saved_accounts(path)
        self.assertEqual(refreshed["title"], "Office")
        self.assertEqual(saved[0]["title"], "Office")
        self.assertEqual(saved[0]["key"], "fresh")
        self.assertEqual(saved[0]["refresh_token"], "rotated")

    def test_a_refresh_leaves_a_removed_account_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN_1=stale\nCODEX_REFRESH_TOKEN_1=single-use\n",
            )
            snapshot = codex_accounts.load_saved_accounts(path)
            codex_accounts.save_codex_accounts([], path)
            exchanges = []
            result = codex_accounts.refresh_saved_account(
                snapshot[0], lambda token: exchanges.append(token) or ("fresh", ""), path
            )
            text = path.read_text(encoding="utf-8")
        self.assertIsNone(result)
        self.assertEqual(exchanges, [])
        self.assertNotIn("stale", text)

    def test_a_rejected_token_without_a_saved_refresh_token_is_a_card_error(self) -> None:
        def script(call):
            method, url, headers = call
            if url == "https://chatgpt.com/":
                return FakeResponse(200, {})
            return FakeResponse(401, {})

        accounts = [account_snapshot(key="stale", refresh_token="", title="Work")]
        with mock.patch.object(codex, "get_cached_or_fetch", self.passthrough_cache()), \
                mock.patch.object(codex.requests, "Session", return_value=FakeSession(script)):
            usages = codex._fetch_codex_account_usages_uncached(accounts)
        self.assertIn("_error", usages[0])
        self.assertIn("401", usages[0]["_error"]["message"])
        identity = usages[0]["identity"]
        self.assertEqual(identity["workspace_id"], codex_accounts.key_fingerprint("stale"))
        self.assertEqual(identity["plan"], "Work")
        self.assertEqual(identity["account_title"], "Work")
        self.assertTrue(identity["account"])

    def test_one_failed_account_does_not_hide_the_others(self) -> None:
        def script(call):
            method, url, headers = call
            if url == "https://chatgpt.com/":
                return FakeResponse(200, {})
            if headers.get("Authorization") == "Bearer bad":
                return FakeResponse(500, {})
            return FakeResponse(200, {"plan_type": "plus"})

        accounts = [
            account_snapshot(key="bad", refresh_token="", title="Broken", index=1),
            account_snapshot(key="good", refresh_token="", title="Works", index=2),
        ]
        with mock.patch.object(codex, "get_cached_or_fetch", self.passthrough_cache()), \
                mock.patch.object(codex.time, "sleep"), \
                mock.patch.object(codex.requests, "Session", return_value=FakeSession(script)):
            usages = codex._fetch_codex_account_usages_uncached(accounts)
        self.assertEqual(len(usages), 2)
        self.assertIn("_error", usages[0])
        self.assertNotIn("_error", usages[1])
        self.assertNotEqual(
            usages[0]["identity"]["workspace_id"],
            usages[1]["identity"]["workspace_id"],
        )

    def test_saved_accounts_bypass_the_browser_flow(self) -> None:
        accounts = [account_snapshot()]
        with mock.patch.object(codex, "load_saved_accounts", return_value=accounts), \
                mock.patch.object(
                    codex, "get_codex_account_usages",
                    return_value=[{"identity": {"account": True, "workspace_id": "x"}}],
                ) as account_usages, \
                mock.patch.object(codex, "_fetch_codex_usages_uncached") as browser:
            usages = codex.get_codex_usages(["chrome"])
        self.assertEqual(usages, [{"identity": {"account": True, "workspace_id": "x"}}])
        account_usages.assert_called_once_with(accounts)
        browser.assert_not_called()

    def test_the_public_entry_point_falls_back_for_a_missing_or_empty_file(self) -> None:
        for content in (None, ""):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "codex.conf"
                if content is not None:
                    write_conf(path, content)
                with mock.patch.object(codex_accounts, "CODEX_CONFIG_PATH", path), \
                        mock.patch.object(
                            codex, "_get_codex_browser_usages",
                            return_value=[{"identity": {"workspace_id": "ws-1"}, "source": "chrome"}],
                        ) as browser:
                    usages = codex.get_codex_usages(["chrome"])
                self.assertEqual(
                    usages,
                    [{"identity": {"workspace_id": "ws-1"}, "source": "chrome"}],
                )
                browser.assert_called_once_with(["chrome"])

    def test_transport_exception_text_never_reaches_the_error_or_cache(self):
        dummy_access = "DUMMY-ACCESS-TOKEN-abc123"
        dummy_refresh = "DUMMY-REFRESH-TOKEN-xyz789"
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "codex.conf"
            cache_dir = Path(tmp) / "cache"
            write_conf(
                conf,
                f"CODEX_ACCESS_TOKEN_1={dummy_access}\n"
                f"CODEX_REFRESH_TOKEN_1={dummy_refresh}\n"
                "CODEX_TITLE_1=Work\n",
            )
            accounts = [
                dict(codex_accounts.load_saved_accounts(conf)[0], refresh_token=dummy_refresh)
            ]

            def script(call):
                method, url, headers = call
                if url == "https://chatgpt.com/":
                    return FakeResponse(200, {})
                return FakeResponse(401, {})

            def exploding_post(url, json=None, **kwargs):
                # A transport failure whose text echoes the credentials.
                raise RuntimeError(
                    f"transport failed for {dummy_refresh} with {dummy_access}"
                )

            import common as common_module

            with mock.patch.object(codex_accounts, "CODEX_CONFIG_PATH", conf), \
                    mock.patch.object(common_module, "CACHE_DIR", cache_dir), \
                    mock.patch.object(codex.requests, "Session", return_value=FakeSession(script)), \
                    mock.patch.object(codex.requests, "post", side_effect=exploding_post):
                usages = codex.get_codex_account_usages(accounts)
            cache_text = (cache_dir / "codex:conf.json").read_text(encoding="utf-8")
            message = usages[0]["_error"]["message"]
            payload = json.dumps(usages)
        self.assertNotIn(dummy_access, message)
        self.assertNotIn(dummy_refresh, message)
        self.assertNotIn(dummy_access, cache_text)
        self.assertNotIn(dummy_refresh, cache_text)
        self.assertNotIn(dummy_refresh, payload)
        self.assertIn("Could not reach", message)


class CodexAccountCacheTests(unittest.TestCase):
    def expected(self, account, workspace_id, title):
        return codex._account_cache_identity(account, title, workspace_id)

    def cached(self, account, workspace_id, title, plan):
        return {
            "identity": {
                "plan": plan,
                "account": True,
                "workspace_id": workspace_id,
                "account_title": title,
                "credential_digest": codex._credential_digest(account, title),
            }
        }

    def test_an_untitled_account_matches_its_resolved_plan(self) -> None:
        account = account_snapshot(title="")
        expected = [self.expected(account, "card", "")]
        self.assertTrue(codex._account_cache_matches(
            [self.cached(account, "card", "", "plus")], expected))
        self.assertTrue(codex._account_cache_matches(
            [self.cached(account, "card", "", "business")], expected))

    def test_a_titled_account_must_keep_its_configured_title(self) -> None:
        account = account_snapshot(title="Work")
        expected = [self.expected(account, "card", "Work")]
        self.assertTrue(codex._account_cache_matches(
            [self.cached(account, "card", "Work", "Work")], expected))
        self.assertFalse(codex._account_cache_matches(
            [self.cached(account, "card", "Office", "Office")], expected))

    def test_a_mixed_account_list_matches_per_account(self) -> None:
        titled = account_snapshot(title="Work", index=1)
        untitled = account_snapshot(key="t2", refresh_token="r2", title="", index=2)
        expected = [
            self.expected(titled, "card-1", "Work"),
            self.expected(untitled, "card-2", ""),
        ]
        data = [
            self.cached(titled, "card-1", "Work", "Work"),
            self.cached(untitled, "card-2", "", "plus"),
        ]
        self.assertTrue(codex._account_cache_matches(data, expected))

    def test_cache_identity_notices_token_and_account_id_changes(self) -> None:
        base = account_snapshot(account_id="acc-1")
        expected = self.expected(base, "card", "Work")
        self.assertTrue(codex._account_cache_matches(
            [self.cached(base, "card", "Work", "Work")], [expected]))
        for changed in (
            account_snapshot(account_id="acc-1", key="new-access"),
            account_snapshot(account_id="acc-1", refresh_token="new-refresh"),
            account_snapshot(account_id="acc-2"),
            account_snapshot(account_id="acc-1", title="Office"),
        ):
            with self.subTest(changed=changed):
                title = str(changed.get("title") or "")
                digest = codex._credential_digest(changed, title)
                self.assertNotEqual(digest, expected["digest"])
                self.assertFalse(codex._account_cache_matches(
                    [self.cached(base, "card", "Work", "Work")],
                    [self.expected(changed, "card", title)],
                ))

    def test_cache_matcher_rejects_old_shapes_and_id_drift(self) -> None:
        account = account_snapshot()
        expected = [self.expected(account, "card", "Work")]
        self.assertFalse(codex._account_cache_matches(
            [{"identity": {"plan": "Work", "workspace_id": "card"}}], expected))
        self.assertFalse(codex._account_cache_matches(
            [self.cached(account, "other", "Work", "Work")], expected))
        self.assertFalse(codex._account_cache_matches([], expected))
        self.assertFalse(codex._account_cache_matches("cached", expected))

    def test_an_untitled_account_does_not_force_a_second_fetch(self) -> None:
        account = account_snapshot(title="")
        cached = [self.cached(
            account, codex_accounts.key_fingerprint("r1"), "", "plus")]
        calls = []

        def fake_cache(name, fetch, ttl=None, ttl_for=None):
            calls.append(ttl)
            return cached

        with mock.patch.object(codex, "get_cached_or_fetch", side_effect=fake_cache):
            data = codex.get_codex_account_usages([account])
        # Only the initial read: the cached plan ("plus") matched the empty
        # configured title, so no ttl=0 refetch followed.
        self.assertEqual(data, cached)
        self.assertEqual(len(calls), 1)

    def test_account_cache_is_keyed_and_invalidated_by_account_changes(self) -> None:
        accounts = [account_snapshot()]
        log = []
        fetches = []
        cached = []

        def fake_cache(name, fetch, ttl=None, ttl_for=None, policy_ttl=None):
            log.append((name, ttl, policy_ttl))
            if ttl == 0:
                cached.clear()
            if not cached:
                cached.append(fetch())
            return cached[0]

        def fetch(*_args):
            fetches.append(1)
            account = accounts[0]
            title = str(account.get("title") or "").strip()
            return [{
                "identity": {
                    "plan": title or "plus",
                    "account": True,
                    "workspace_id": codex_accounts.key_fingerprint("r1"),
                    "account_title": title,
                    "credential_digest": codex._credential_digest(account, title),
                    "source": "codex.conf",
                }
            }]

        with mock.patch.object(codex, "get_cached_or_fetch", side_effect=fake_cache), \
                mock.patch.object(
                    codex, "_fetch_codex_account_usages_uncached", side_effect=fetch
                ):
            codex.get_codex_account_usages(accounts)
            # A matching cache is reused across runs.
            codex.get_codex_account_usages(accounts)
            self.assertEqual(len(fetches), 1)
            # A saved title change must refetch.
            codex.get_codex_account_usages([dict(accounts[0], title="Office")])
            # A replaced access token with the same refresh token must refetch.
            codex.get_codex_account_usages([dict(accounts[0], key="replacement")])
            # A changed account id must refetch.
            codex.get_codex_account_usages([dict(accounts[0], account_id="acc-2")])
        self.assertEqual(len(fetches), 4)
        self.assertEqual([entry[0] for entry in log], ["codex:conf"] * 8)
        # Every forced refresh (ttl=0) records the accounts policy TTL so the
        # state file does not mark freshly refreshed account cards stale.
        forced = [entry[2] for entry in log if entry[1] == 0]
        self.assertTrue(forced)
        self.assertEqual(forced, [codex.ACCOUNTS_CACHE_TTL] * len(forced))


class CodexAccountStatusTests(unittest.TestCase):
    def provider(self):
        return _Provider(
            name="Codex",
            mode="usage",
            fetch=lambda _browsers: [
                {
                    "plan_type": "plus",
                    "identity": {
                        "plan": "Work",
                        "workspace_id": codex_accounts.key_fingerprint("r1"),
                        "source": "codex.conf",
                        "account": True,
                    },
                },
                {
                    "identity": {
                        "plan": "Broken",
                        "workspace_id": codex_accounts.key_fingerprint("r2"),
                        "source": "codex.conf",
                        "account": True,
                    },
                    "_error": {"message": "401 Unauthorized from the Codex usage endpoint"},
                },
            ],
            adapt=lambda _raw: [Metric("5h", "75%", 75.0, "in 3h")],
            plan=codex.plan_codex,
            user=_user_codex,
        )

    def test_account_cards_carry_the_account_flag(self) -> None:
        statuses = fetch_one("codex", self.provider(), None)
        self.assertTrue(statuses[0].account)
        self.assertEqual(statuses[0].workspace_id, codex_accounts.key_fingerprint("r1"))
        self.assertEqual(statuses[0].plan, "Work")
        self.assertEqual(statuses[1].state, "auth_err")
        self.assertTrue(statuses[1].account)
        self.assertEqual(statuses[1].workspace_id, codex_accounts.key_fingerprint("r2"))

    def test_the_json_payload_carries_the_account_flag(self) -> None:
        from agent_quota import _status_json

        payload = _status_json(fetch_one("codex", self.provider(), None))
        self.assertTrue(payload["statuses"][0]["account"])
        self.assertTrue(payload["statuses"][1]["account"])

    def test_a_saved_title_is_shown_verbatim_and_a_workspace_plan_is_not(self) -> None:
        titled = {"identity": {"plan": "Work", "workspace_id": "x", "account": True}}
        workspace = {
            "identity": {"plan": "plus", "workspace_id": "ws-1", "account": False},
            "plan_type": "plus",
        }
        self.assertEqual(codex.plan_codex(titled), "Work")
        self.assertEqual(codex.plan_codex(workspace), "Plus")


class CodexStableIdTests(unittest.TestCase):
    def test_a_saved_id_wins_over_a_rotated_secret(self) -> None:
        before = [account_snapshot(refresh_token="original")]
        after = [dict(before[0], key="fresh", refresh_token="rotated")]
        self.assertNotEqual(
            codex_accounts.key_fingerprint("original"),
            codex_accounts.key_fingerprint("rotated"),
        )
        frozen = [dict(before[0], id=codex_accounts.key_fingerprint("original"))]
        rotated = [dict(after[0], id=codex_accounts.key_fingerprint("original"))]
        self.assertEqual(codex_accounts.account_ids(frozen), codex_accounts.account_ids(rotated))

    def test_a_save_freezes_the_id_before_a_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            codex_accounts.save_codex_accounts(
                [account_snapshot(refresh_token="single-use")], path
            )
            saved = codex_accounts.load_saved_accounts(path)
            text = path.read_text(encoding="utf-8")
            rotated = codex_accounts.save_codex_accounts(
                [dict(saved[0], key="fresh", refresh_token="rotated")], path
            )
            saved_after = codex_accounts.load_saved_accounts(path)
        frozen = codex_accounts.key_fingerprint("single-use")
        self.assertEqual(saved[0]["id"], frozen)
        self.assertIn(f"CODEX_ID_1={frozen}", text)
        self.assertEqual(saved_after[0]["id"], frozen)
        self.assertEqual(codex_accounts.account_ids(saved_after), [frozen])
        self.assertIsNone(rotated)


class CodexDuplicateCredentialTests(unittest.TestCase):
    def test_duplicate_refresh_tokens_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            with self.assertRaisesRegex(ValueError, "refresh token"):
                codex_accounts.save_codex_accounts(
                    [
                        account_snapshot(key="t1", refresh_token="shared", title="A"),
                        account_snapshot(key="t2", refresh_token="shared", title="B", index=2),
                    ],
                    path,
                )
            self.assertFalse(path.exists())

    def test_a_saved_id_must_be_layout_safe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            with self.assertRaisesRegex(ValueError, "account id"):
                codex_accounts.save_codex_accounts(
                    [account_snapshot(id="bad id with spaces")], path
                )
            self.assertFalse(path.exists())

    def test_the_expected_guard_catches_a_same_title_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            original = codex_accounts.save_codex_accounts(
                [account_snapshot(key="old-token", refresh_token="old-refresh")], path
            )
            self.assertIsNone(original)
            old_public = codex_accounts.public_accounts(
                codex_accounts.load_saved_accounts(path)
            )
            # The CLI replaces the account, keeping index and title.
            codex_accounts.save_codex_accounts(
                [account_snapshot(key="new-token", refresh_token="new-refresh")], path
            )
            with self.assertRaisesRegex(ValueError, "changed since the page loaded"):
                codex_accounts.update_codex_accounts(
                    [{"index": 1, "title": "Work"}], old_public, path
                )
            # A caller that only sends index and title still works (the old
            # contract), but the page sends the id and is strict.
            self.assertEqual(
                codex_accounts.update_codex_accounts(
                    [{"index": 1, "title": "Renamed"}], [{"index": 1, "title": "Work"}], path
                )[0]["title"],
                "Renamed",
            )


class CodexRefreshSafetyTests(unittest.TestCase):
    def test_a_malformed_unrelated_account_never_discards_a_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN_1=stale\n"
                "CODEX_REFRESH_TOKEN_1=single-use\n"
                "CODEX_TITLE_1=Work\n"
                "CODEX_ACCESS_TOKEN_2=other\n"
                f"CODEX_TITLE_2={'x' * 41}\n",
            )
            snapshot = codex_accounts.load_saved_accounts(path)
            exchanges = []

            def exchange(refresh_token):
                exchanges.append(refresh_token)
                return "fresh", "rotated"

            refreshed = codex_accounts.refresh_saved_account(
                snapshot[0], exchange, path
            )
            saved = codex_accounts.load_saved_accounts(path)
            text = path.read_text(encoding="utf-8")
        # The editor would reject the unrelated 41-character title, but it is
        # never validated here: the token rotation is not discarded.
        self.assertEqual(exchanges, ["single-use"])
        self.assertEqual(refreshed["key"], "fresh")
        self.assertEqual(saved[0]["key"], "fresh")
        self.assertEqual(saved[0]["refresh_token"], "rotated")
        self.assertEqual(saved[1]["title"], "x" * 41)
        self.assertIn("CODEX_ACCESS_TOKEN_2=other", text)

    def test_a_value_the_writer_rejects_never_blocks_the_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN_1=stale\n"
                "CODEX_REFRESH_TOKEN_1=single-use\n"
                "CODEX_ACCESS_TOKEN_2=other\n"
                "CODEX_TITLE_2=bad\u2028title\n",
            )
            snapshot = codex_accounts.load_saved_accounts(path)
            exchanges = []

            def exchange(refresh_token):
                exchanges.append(refresh_token)
                return "fresh", "rotated"

            refreshed = codex_accounts.refresh_saved_account(
                snapshot[0], exchange, path
            )
            text = path.read_text(encoding="utf-8")
        # The targeted writer never touches the unrelated row, so the rotation
        # is persisted and the odd value stays exactly as written.
        self.assertEqual(exchanges, ["single-use"])
        self.assertEqual(refreshed["key"], "fresh")
        self.assertIn("CODEX_ACCESS_TOKEN_1=fresh", text)
        self.assertIn("CODEX_TITLE_2=bad\u2028title", text)


class CodexRedactionTests(unittest.TestCase):
    def injection_fixture(self, tmp):
        conf = Path(tmp) / "codex.conf"
        cache_dir = Path(tmp) / "cache"
        dummy_access = "DUMMY-ACCESS-TOKEN-abc123"
        dummy_refresh = "DUMMY-REFRESH-TOKEN-xyz789"
        write_conf(
            conf,
            f"CODEX_ACCESS_TOKEN_1={dummy_access}\n"
            f"CODEX_REFRESH_TOKEN_1={dummy_refresh}\n"
            "CODEX_TITLE_1=Work\n",
        )
        accounts = codex_accounts.load_saved_accounts(conf)
        return conf, cache_dir, dummy_access, dummy_refresh, accounts

    def assert_clean(self, text, tokens):
        for token in tokens:
            self.assertNotIn(token, text)

    def test_a_session_constructor_exception_cannot_leak_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conf, cache_dir, access, refresh, accounts = self.injection_fixture(tmp)

            def exploding_session(**kwargs):
                raise RuntimeError(f"session failed for {refresh} with {access}")

            import common as common_module

            with mock.patch.object(codex_accounts, "CODEX_CONFIG_PATH", conf), \
                    mock.patch.object(common_module, "CACHE_DIR", cache_dir), \
                    mock.patch.object(codex.requests, "Session", side_effect=exploding_session), \
                    mock.patch.object(codex.time, "sleep"):
                usages = codex.get_codex_account_usages(accounts)
            message = usages[0]["_error"]["message"]
            cache_text = (cache_dir / "codex:conf.json").read_text(encoding="utf-8")
            payload = json.dumps(usages)
        self.assert_clean(message, (access, refresh))
        self.assert_clean(cache_text, (access, refresh))
        self.assert_clean(payload, (access, refresh))

    def test_an_unexpected_refresh_failure_cannot_leak_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conf, cache_dir, access, refresh, accounts = self.injection_fixture(tmp)

            def script(call):
                method, url, headers = call
                if url == "https://chatgpt.com/":
                    return FakeResponse(200, {})
                return FakeResponse(401, {})

            def exploding_refresh(*_args, **_kwargs):
                raise RuntimeError(f"refresh failed for {refresh} with {access}")

            import common as common_module

            with mock.patch.object(codex_accounts, "CODEX_CONFIG_PATH", conf), \
                    mock.patch.object(common_module, "CACHE_DIR", cache_dir), \
                    mock.patch.object(codex, "refresh_saved_account", side_effect=exploding_refresh), \
                    mock.patch.object(codex.requests, "Session", return_value=FakeSession(script)):
                usages = codex.get_codex_account_usages(accounts)
            message = usages[0]["_error"]["message"]
            cache_text = (cache_dir / "codex:conf.json").read_text(encoding="utf-8")
        self.assertEqual(message, "Codex token refresh failed")
        self.assert_clean(message, (access, refresh))
        self.assert_clean(cache_text, (access, refresh))


class CodexCacheRotationTests(unittest.TestCase):
    def test_a_rotation_does_not_invalidate_the_next_warm_read(self) -> None:
        """The real cache must accept the digest of the rotated credentials."""
        import common as common_module

        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "codex.conf"
            cache_dir = Path(tmp) / "cache"
            write_conf(
                conf,
                "CODEX_ACCESS_TOKEN_1=stale\n"
                "CODEX_REFRESH_TOKEN_1=single-use\n"
                "CODEX_TITLE_1=Work\n",
            )
            usage_requests = {"count": 0}

            def script(call):
                method, url, headers = call
                if url == "https://chatgpt.com/":
                    return FakeResponse(200, {})
                if headers.get("Authorization") == "Bearer fresh":
                    return FakeResponse(200, {"plan_type": "pro"})
                return FakeResponse(401, {})

            def post(url, json=None, **kwargs):
                return FakeResponse(
                    200, {"access_token": "fresh", "refresh_token": "rotated"}
                )

            def counting_session(*_args, **_kwargs):
                class Session(FakeSession):
                    def get(self, url, headers=None, timeout=None):
                        if "backend-api" in url:
                            usage_requests["count"] += 1
                        return super().get(url, headers=headers, timeout=timeout)

                return Session(script)

            cache_calls = []
            real_cache = common_module.get_cached_or_fetch

            def spy_cache(name, fetch, ttl=None, ttl_for=None):
                cache_calls.append(ttl)
                return real_cache(name, fetch, ttl=ttl, ttl_for=ttl_for)

            with mock.patch.object(codex_accounts, "CODEX_CONFIG_PATH", conf), \
                    mock.patch.object(common_module, "CACHE_DIR", cache_dir), \
                    mock.patch.object(codex, "get_cached_or_fetch", side_effect=spy_cache), \
                    mock.patch.object(codex.requests, "Session", side_effect=counting_session), \
                    mock.patch.object(codex.requests, "post", side_effect=post):
                first = codex.get_codex_usages()
                requests_after_first = usage_requests["count"]
                second = codex.get_codex_usages()
            saved = codex_accounts.load_saved_accounts(conf)
            after_both = usage_requests["count"]
        # 401 + retry on the first call; the warm read needs no network at all.
        self.assertEqual(requests_after_first, 2)
        self.assertEqual(after_both, 2)
        self.assertEqual(second, first)
        self.assertEqual(saved[0]["key"], "fresh")
        self.assertEqual(saved[0]["refresh_token"], "rotated")
        # No ttl=0 forced refresh on either call.
        self.assertEqual(cache_calls, [120, 120])


class CodexPerAccountDeadlineTests(unittest.TestCase):
    def test_a_slow_account_keeps_the_completed_cards(self) -> None:
        import threading

        release = threading.Event()
        first = account_snapshot(key="t1", refresh_token="r1", title="First", index=1)
        second = account_snapshot(key="t2", refresh_token="r2", title="Slow", index=2)

        def fake_fetch(account, **_kwargs):
            if account["title"] == "Slow":
                release.wait(5)
                raise RuntimeError(f"late failure for {account['key']}")
            return {"plan_type": "plus"}, dict(account)

        try:
            with mock.patch.object(
                    codex, "_fetch_codex_account_usage_uncached", side_effect=fake_fetch
            ), mock.patch.object(codex, "ACCOUNTS_DEADLINE_SECONDS", 0.2):
                usages = codex._fetch_codex_account_usages_uncached([first, second])
        finally:
            release.set()
        self.assertEqual(len(usages), 2)
        # The healthy account keeps its card, in input order.
        self.assertNotIn("_error", usages[0])
        self.assertEqual(
            usages[0]["identity"]["workspace_id"],
            codex_accounts.key_fingerprint("r1"),
        )
        # The slow one becomes its own timed-out card, not a provider-wide error.
        self.assertIn("_error", usages[1])
        self.assertIn("did not finish in time", usages[1]["_error"]["message"])
        self.assertEqual(
            usages[1]["identity"]["workspace_id"],
            codex_accounts.key_fingerprint("r2"),
        )
        self.assertTrue(usages[1]["identity"]["account"])

    def test_accounts_run_concurrently(self) -> None:
        import threading as threading_module

        both_started = threading_module.Barrier(2, timeout=5)
        accounts = [
            account_snapshot(key="t1", refresh_token="r1", title="One", index=1),
            account_snapshot(key="t2", refresh_token="r2", title="Two", index=2),
        ]

        def fake_fetch(account, **_kwargs):
            both_started.wait()
            return {"plan_type": "plus"}, dict(account)

        with mock.patch.object(codex, "_fetch_codex_account_usage_uncached", side_effect=fake_fetch):
            usages = codex._fetch_codex_account_usages_uncached(accounts)
        self.assertEqual(len(usages), 2)
        self.assertTrue(all("_error" not in item for item in usages))


class CodexTargetedRefreshTests(unittest.TestCase):
    def test_sparse_unnumbered_and_incomplete_rows_are_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN_1=stale\n"
                "CODEX_REFRESH_TOKEN_1=single-use\n"
                "CODEX_TITLE_1=Work\n"
                "CODEX_REFRESH_TOKEN_4=orphan\n"
                "CODEX_ACCESS_TOKEN_7=second\n"
                "CODEX_TITLE_7=Seven\n",
            )
            snapshot = codex_accounts.load_saved_accounts(path)
            refreshed = codex_accounts.refresh_saved_account(
                snapshot[0], lambda token: ("fresh", "rotated"), path
            )
            saved = codex_accounts.load_saved_accounts(path)
            text = path.read_text(encoding="utf-8")
        self.assertEqual(refreshed["key"], "fresh")
        # The target is updated in place at its existing index.
        self.assertIn("CODEX_ACCESS_TOKEN_1=fresh", text)
        self.assertIn("CODEX_REFRESH_TOKEN_1=rotated", text)
        self.assertEqual(saved[0]["id"], codex_accounts.key_fingerprint("single-use"))
        # A sparse, unrelated refresh-token entry is untouched.
        self.assertIn("CODEX_REFRESH_TOKEN_4=orphan", text)
        # The second account keeps index 7; no renumbering happened.
        self.assertIn("CODEX_ACCESS_TOKEN_7=second", text)
        self.assertNotIn("CODEX_ACCESS_TOKEN_2=", text)
        self.assertEqual([account["index"] for account in saved], [1, 7])
        self.assertEqual(saved[1]["title"], "Seven")

    def test_an_unnumbered_account_is_updated_in_place(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN=solo\n"
                "CODEX_REFRESH_TOKEN=single-use\n"
                "CODEX_TITLE=Personal\n",
            )
            snapshot = codex_accounts.load_saved_accounts(path)
            codex_accounts.refresh_saved_account(
                snapshot[0], lambda token: ("fresh", "rotated"), path
            )
            text = path.read_text(encoding="utf-8")
            saved = codex_accounts.load_saved_accounts(path)
        self.assertIn("CODEX_ACCESS_TOKEN=fresh", text)
        self.assertIn("CODEX_REFRESH_TOKEN=rotated", text)
        self.assertNotIn("CODEX_ACCESS_TOKEN_1=", text)
        self.assertIn("CODEX_TITLE=Personal", text)
        self.assertEqual(saved[0]["id"], codex_accounts.key_fingerprint("single-use"))


class CodexCallbackRedactionTests(unittest.TestCase):
    def test_callback_value_and_os_errors_cannot_leak_tokens(self) -> None:
        access = "DUMMY-ACCESS-TOKEN-abc123"
        refresh = "DUMMY-REFRESH-TOKEN-xyz789"
        for error_type in (ValueError, OSError):
            with self.subTest(error_type=error_type.__name__):
                with tempfile.TemporaryDirectory() as tmp:
                    conf = Path(tmp) / "codex.conf"
                    cache_dir = Path(tmp) / "cache"
                    write_conf(
                        conf,
                        f"CODEX_ACCESS_TOKEN_1={access}\n"
                        f"CODEX_REFRESH_TOKEN_1={refresh}\n"
                        "CODEX_TITLE_1=Work\n",
                    )
                    accounts = codex_accounts.load_saved_accounts(conf)

                    def script(call):
                        method, url, headers = call
                        if url == "https://chatgpt.com/":
                            return FakeResponse(200, {})
                        return FakeResponse(401, {})

                    def exploding_exchange(*_args, **_kwargs):
                        raise error_type(f"exchange failed for {refresh} with {access}")

                    import common as common_module

                    with mock.patch.object(codex_accounts, "CODEX_CONFIG_PATH", conf), \
                            mock.patch.object(common_module, "CACHE_DIR", cache_dir), \
                            mock.patch.object(codex, "_exchange_refresh_token", side_effect=exploding_exchange), \
                            mock.patch.object(codex.requests, "Session", return_value=FakeSession(script)):
                        usages = codex.get_codex_account_usages(accounts)
                    message = usages[0]["_error"]["message"]
                    cache_text = (cache_dir / "codex:conf.json").read_text(encoding="utf-8")
                    payload = json.dumps(usages)
                for text in (message, cache_text, payload):
                    self.assertNotIn(access, text)
                    self.assertNotIn(refresh, text)


class CodexSubprocessDeadlineTests(unittest.TestCase):
    def test_a_one_shot_process_never_exits_mid_rotation(self) -> None:
        """Subprocess regression: a rotation that would cross the deadline
        must either be persisted or never start, even though the process
        exits right after the provider returns."""
        root = Path(__file__).resolve().parents[1]
        script = f"""
import json, sys, tempfile, time
from pathlib import Path
from unittest import mock
sys.path.insert(0, {str(root)!r})
import common, codex_accounts
common.CACHE_DIR = Path(tempfile.mkdtemp()) / "cache"
import providers.codex as codex
tmp = Path(tempfile.mkdtemp())
conf = tmp / "codex.conf"
conf.write_text(
    "CODEX_ACCESS_TOKEN_1=stale\\n"
    "CODEX_REFRESH_TOKEN_1=single-use\\n"
    "CODEX_TITLE_1=Work\\n"
)
codex_accounts.CODEX_CONFIG_PATH = conf
codex.ACCOUNTS_DEADLINE_SECONDS = 0.4
exchanges = {{"count": 0}}
class Response:
    def __init__(self, status, payload=None):
        self.status_code = status
        self._payload = payload or {{}}
    def json(self):
        return self._payload
    def raise_for_status(self):
        pass
class Session:
    def __init__(self, **kwargs):
        pass
    def get(self, url, headers=None, timeout=None):
        time.sleep(0.15)
        if url == "https://chatgpt.com/":
            return Response(200, {{}})
        return Response(401, {{}})
def post(url, json=None, **kwargs):
    exchanges["count"] += 1
    time.sleep(0.4)
    return Response(200, {{"access_token": "fresh", "refresh_token": "rotated"}})
with mock.patch.object(codex.requests, "Session", Session), \
        mock.patch.object(codex.requests, "post", side_effect=post):
    codex.get_codex_usages()
saved = codex_accounts.load_saved_accounts(conf)
print(json.dumps({{
    "exchanges": exchanges["count"],
    "access": saved[0]["key"] if saved else None,
}}))
"""
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=root, capture_output=True, text=True, timeout=60,
        )
        output = json.loads(result.stdout.strip().splitlines()[-1])
        # The exchange would finish after the 0.4 s list deadline.  Either the
        # rotated credential is on disk, or the exchange never started (the
        # post-fix deferral); the pre-fix daemon worker is killed mid-exchange
        # and leaves the consumed token on disk.
        self.assertTrue(
            output["exchanges"] == 0 or output["access"] == "fresh",
            f"rotation lost: {output}",
        )


class CodexRefreshDeadlineTests(unittest.TestCase):
    def test_a_refresh_that_cannot_fit_is_not_started(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            original = (
                "CODEX_ACCESS_TOKEN_1=stale\n"
                "CODEX_REFRESH_TOKEN_1=single-use\n"
            )
            write_conf(path, original)
            snapshot = codex_accounts.load_saved_accounts(path)
            exchanges = []

            def exchange(refresh_token):
                exchanges.append(refresh_token)
                return "fresh", "rotated"

            import time

            with self.assertRaises(codex_accounts.CodexRefreshDeferred):
                codex_accounts.refresh_saved_account(
                    snapshot[0], exchange, path,
                    deadline=time.monotonic() + 1.0,
                )
            text = path.read_text(encoding="utf-8")
        self.assertEqual(exchanges, [])
        self.assertEqual(text, original)

    def test_an_in_flight_rotation_is_not_abandoned_at_the_deadline(self) -> None:
        import threading
        import time as time_module

        release = threading.Event()

        def script(call):
            method, url, headers = call
            if url == "https://chatgpt.com/":
                return FakeResponse(200, {})
            if headers.get("Authorization") == "Bearer fresh":
                return FakeResponse(200, {"plan_type": "pro"})
            return FakeResponse(401, {})

        def slow_post(url, json=None, **kwargs):
            # The exchange finishes after the list deadline but inside the
            # refresh reserve, so it must be allowed to persist.
            release.wait(5)
            return FakeResponse(200, {"access_token": "fresh", "refresh_token": "rotated"})

        accounts = [account_snapshot(key="stale", refresh_token="single-use", title="Work")]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN_1=stale\n"
                "CODEX_REFRESH_TOKEN_1=single-use\n"
                "CODEX_TITLE_1=Work\n",
            )
            accounts = codex_accounts.load_saved_accounts(path)
            timer = threading.Timer(0.25, release.set)
            timer.start()
            try:
                with mock.patch.object(codex_accounts, "CODEX_CONFIG_PATH", path),                         mock.patch.object(codex, "ACCOUNTS_DEADLINE_SECONDS", 0.2),                         mock.patch.object(codex_accounts, "REFRESH_RESERVE_SECONDS", 0.05),                         mock.patch.object(codex, "get_cached_or_fetch", self_passthrough_cache()),                         mock.patch.object(codex.requests, "Session", return_value=FakeSession(script)),                         mock.patch.object(codex.requests, "post", side_effect=slow_post):
                    usages = codex._fetch_codex_account_usages_uncached(accounts)
            finally:
                release.set()
                timer.cancel()
            saved = codex_accounts.load_saved_accounts(path)
        # The rotation persisted even though the deadline passed mid-exchange;
        # the post-deadline usage retry is refused (a timeout card is fine).
        self.assertEqual(saved[0]["key"], "fresh")
        self.assertEqual(saved[0]["refresh_token"], "rotated")
        self.assertEqual(usages[0]["identity"]["workspace_id"], codex_accounts.key_fingerprint("single-use"))

    def test_workers_do_not_start_queued_accounts_after_the_deadline(self) -> None:
        import threading
        import time as time_module

        started = []
        release = threading.Event()

        def fake_fetch(account, **_kwargs):
            started.append(account["key"])
            release.wait(5)
            return {"plan_type": "plus"}, dict(account)

        accounts = [
            account_snapshot(key="t1", refresh_token="r1", title="One", index=1),
            account_snapshot(key="t2", refresh_token="r2", title="Two", index=2),
            account_snapshot(key="t3", refresh_token="r3", title="Three", index=3),
        ]
        # Keep the patched fetch active while the lingering worker (the bug)
        # would have time to pick up the next queued account.
        with mock.patch.object(codex, "_fetch_codex_account_usage_uncached", side_effect=fake_fetch), \
                mock.patch.object(codex, "ACCOUNTS_FETCH_WORKERS", 1), \
                mock.patch.object(codex, "ACCOUNTS_DEADLINE_SECONDS", 0.05):
            usages = codex._fetch_codex_account_usages_uncached(accounts)
            release.set()
            time_module.sleep(0.2)
        # The single worker was still on the first account when the deadline
        # passed; it must not start the queued ones, and every unfinished
        # account still gets its own card.
        self.assertEqual(started, ["t1"])
        self.assertEqual(len(usages), 3)
        self.assertTrue(all("_error" in item for item in usages[1:]))


def self_passthrough_cache():
    def fake(name, fetch, ttl=None, ttl_for=None):
        return fetch()

    return fake


class CodexAliasResolutionTests(unittest.TestCase):
    """The loader and the targeted writer must agree on the effective line.

    The loader lets the LAST matching nonempty spelling of a field win; a
    writer that picks the first one writes into a shadowed assignment and the
    next load still sees the expired token.
    """

    def refresh(self, text, index=0):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(path, text)
            snapshot = codex_accounts.load_saved_accounts(path)
            exchanges = []

            def exchange(refresh_token):
                exchanges.append(refresh_token)
                return "fresh", "rotated"

            returned = codex_accounts.refresh_saved_account(
                snapshot[index], exchange, path
            )
            loaded = codex_accounts.load_saved_accounts(path)
            final = path.read_text(encoding="utf-8")
        return returned, loaded[index], exchanges, final

    def test_unnumbered_then_numbered_updates_the_effective_lines(self) -> None:
        returned, loaded, exchanges, text = self.refresh(
            "CODEX_ACCESS_TOKEN=legacy\n"
            "CODEX_REFRESH_TOKEN=legacy-rt\n"
            "CODEX_ACCESS_TOKEN_1=old\n"
            "CODEX_REFRESH_TOKEN_1=sample-single-use\n"
        )
        # The exchange consumed the effective (numbered) token, and the
        # effective lines are the ones the writer replaced.
        self.assertEqual(exchanges, ["sample-single-use"])
        self.assertIn("CODEX_ACCESS_TOKEN_1=fresh", text)
        self.assertIn("CODEX_REFRESH_TOKEN_1=rotated", text)
        self.assertIn("CODEX_ACCESS_TOKEN=legacy", text)
        self.assertIn("CODEX_REFRESH_TOKEN=legacy-rt", text)
        # The returned account and the reloaded file agree.
        self.assertEqual(returned["key"], "fresh")
        self.assertEqual(loaded["key"], "fresh")
        self.assertEqual(loaded["refresh_token"], "rotated")
        self.assertEqual(
            (returned["key"], returned["refresh_token"]),
            (loaded["key"], loaded["refresh_token"]),
        )

    def test_numbered_then_unnumbered_updates_the_effective_lines(self) -> None:
        returned, loaded, exchanges, text = self.refresh(
            "CODEX_ACCESS_TOKEN_1=old\n"
            "CODEX_REFRESH_TOKEN_1=numbered-rt\n"
            "CODEX_ACCESS_TOKEN=legacy\n"
            "CODEX_REFRESH_TOKEN=unnumbered-single-use\n"
        )
        # The later unnumbered assignment is the one the loader selected.
        self.assertEqual(exchanges, ["unnumbered-single-use"])
        self.assertIn("CODEX_ACCESS_TOKEN=fresh", text)
        self.assertIn("CODEX_REFRESH_TOKEN=rotated", text)
        self.assertIn("CODEX_ACCESS_TOKEN_1=old", text)
        self.assertIn("CODEX_REFRESH_TOKEN_1=numbered-rt", text)
        self.assertEqual(
            (returned["key"], returned["refresh_token"]),
            (loaded["key"], loaded["refresh_token"]),
        )

    def test_mixed_spellings_are_resolved_per_field(self) -> None:
        returned, loaded, exchanges, text = self.refresh(
            "CODEX_ACCESS_TOKEN_1=old\n"
            "CODEX_REFRESH_TOKEN=unnumbered-single-use\n"
        )
        self.assertEqual(exchanges, ["unnumbered-single-use"])
        self.assertIn("CODEX_ACCESS_TOKEN_1=fresh", text)
        self.assertIn("CODEX_REFRESH_TOKEN=rotated", text)
        self.assertNotIn("CODEX_ACCESS_TOKEN=fresh", text)
        self.assertNotIn("CODEX_REFRESH_TOKEN_1=rotated", text)
        self.assertEqual(
            (returned["key"], returned["refresh_token"]),
            (loaded["key"], loaded["refresh_token"]),
        )

    def test_a_malformed_id_aborts_before_the_exchange(self) -> None:
        original = (
            "CODEX_ACCESS_TOKEN_1=old\n"
            "CODEX_REFRESH_TOKEN_1=single-use\n"
            "CODEX_ID_1=bad\u2028id\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(path, original)
            snapshot = codex_accounts.load_saved_accounts(path)
            exchanges = []

            def exchange(refresh_token):
                exchanges.append(refresh_token)
                return "fresh", "rotated"

            with self.assertRaises(codex_accounts.CodexAccountError):
                codex_accounts.refresh_saved_account(snapshot[0], exchange, path)
            text = path.read_text(encoding="utf-8")
        # The target field the renderer would rewrite is validated before the
        # single-use token is spent.
        self.assertEqual(exchanges, [])
        self.assertEqual(text, original)


class CodexDuplicateIdTests(unittest.TestCase):
    def test_refresh_of_the_second_duplicate_id_uses_its_own_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN_1=a1\n"
                "CODEX_REFRESH_TOKEN_1=r1\n"
                "CODEX_ID_1=shared-id\n"
                "CODEX_TITLE_1=One\n"
                "CODEX_ACCESS_TOKEN_2=a2\n"
                "CODEX_REFRESH_TOKEN_2=r2\n"
                "CODEX_ID_2=shared-id\n"
                "CODEX_TITLE_2=Two\n",
            )
            snapshot = codex_accounts.load_saved_accounts(path)
            exchanges = []

            def exchange(refresh_token):
                exchanges.append(refresh_token)
                return "fresh2", "rotated2"

            returned = codex_accounts.refresh_saved_account(
                snapshot[1], exchange, path
            )
            saved = codex_accounts.load_saved_accounts(path)
            text = path.read_text(encoding="utf-8")
        # Account 2 must rotate with its own refresh token and only its lines.
        self.assertEqual(exchanges, ["r2"])
        self.assertEqual(returned["key"], "fresh2")
        self.assertEqual(saved[1]["key"], "fresh2")
        self.assertEqual(saved[1]["refresh_token"], "rotated2")
        self.assertEqual(saved[0]["key"], "a1")
        self.assertIn("CODEX_ACCESS_TOKEN_1=a1", text)
        self.assertIn("CODEX_ACCESS_TOKEN_2=fresh2", text)


class CodexSetupPreservationTests(unittest.TestCase):
    def run_setup(self, console, loads, save):
        import agent_quota

        def capture(accounts, **kwargs):
            save(accounts)

        with mock.patch.object(agent_quota, "Console", return_value=console), \
                mock.patch.object(agent_quota.Confirm, "ask", return_value=True), \
                mock.patch.object(agent_quota, "Prompt") as prompt, \
                mock.patch.object(codex_accounts, "load_saved_accounts", side_effect=loads), \
                mock.patch.object(codex_accounts, "save_codex_accounts", side_effect=capture):
            prompt.ask.side_effect = ["tok", "", "Work", ""]
            agent_quota._maybe_prompt_for_codex_accounts(console)
        return prompt

    def test_setup_aborts_when_credentials_changed_while_typing(self) -> None:
        before = [{"key": "old", "refresh_token": "old-rt", "account_id": "",
                   "title": "Work", "id": "card-1", "index": 1}]
        rotated = [{"key": "fresh", "refresh_token": "rotated", "account_id": "",
                    "title": "Work", "id": "card-1", "index": 1}]
        saves = []
        console = mock.Mock()
        self.run_setup(console, [before, rotated], saves.append)
        self.assertEqual(saves, [])
        self.assertTrue(any("changed" in str(call) for call in console.print.call_args_list))

    def test_setup_preserves_existing_id_and_account_id(self) -> None:
        saved = [{"key": "tok", "refresh_token": "rt", "account_id": "acc-1",
                  "title": "Work", "id": "card-1", "index": 1}]
        saves = []
        console = mock.Mock()
        self.run_setup(console, [saved, saved], saves.append)
        self.assertEqual(len(saves), 1)
        entries = saves[0]
        self.assertEqual(entries[0]["id"], "card-1")
        self.assertEqual(entries[0]["account_id"], "acc-1")


class CodexBudgetTests(unittest.TestCase):
    def test_a_past_deadline_stops_before_any_request(self) -> None:
        import time

        accounts = [account_snapshot()]
        with mock.patch.object(codex.requests, "Session") as session, \
                mock.patch.object(codex, "get_cached_or_fetch", self_passthrough_cache()):
            with self.assertRaises(codex._SafeError):
                codex._fetch_codex_account_usage_uncached(
                    accounts[0], deadline=time.monotonic() - 1.0
                )
        session.assert_not_called()

    def test_a_retry_does_not_sleep_past_the_deadline(self) -> None:
        import time

        def script(call):
            method, url, headers = call
            if url == "https://chatgpt.com/":
                return FakeResponse(200, {})
            return FakeResponse(500, {})

        sleeps = []
        deadline = time.monotonic() + 0.05
        with mock.patch.object(codex.time, "sleep", side_effect=lambda value: sleeps.append(value)), \
                mock.patch.object(codex.requests, "Session", return_value=FakeSession(script)):
            started = time.monotonic()
            with self.assertRaises(codex._SafeError):
                codex._fetch_codex_account_usage_uncached(
                    account_snapshot(), deadline=deadline
                )
            elapsed = time.monotonic() - started
        self.assertEqual(sleeps, [])
        self.assertLess(elapsed, 0.5)


class CodexRefreshStatusTests(unittest.TestCase):
    def exchange(self, status):
        with mock.patch.object(
                codex.requests, "post", return_value=FakeResponse(status, {})
        ):
            return codex._exchange_refresh_token("rt")

    def test_429_and_5xx_are_transient(self) -> None:
        for status in (408, 429, 500, 503):
            with self.subTest(status=status):
                with self.assertRaises(codex._RefreshTransient):
                    self.exchange(status)

    def test_definitive_auth_failures_reject_the_refresh_token(self) -> None:
        for status in (400, 401, 403):
            with self.subTest(status=status):
                with self.assertRaises(codex._RefreshRejected):
                    self.exchange(status)

    def test_a_transient_refresh_failure_is_retried(self) -> None:
        usage = {"plan_type": "pro"}

        def script(call):
            method, url, headers = call
            if url == "https://chatgpt.com/":
                return FakeResponse(200, {})
            if headers.get("Authorization") == "Bearer fresh":
                return FakeResponse(200, usage)
            return FakeResponse(401, {})

        posts = []

        def post(url, json=None, **kwargs):
            posts.append(1)
            if len(posts) == 1:
                return FakeResponse(429, {})
            return FakeResponse(200, {"access_token": "fresh", "refresh_token": "rotated"})

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN_1=stale\n"
                "CODEX_REFRESH_TOKEN_1=single-use\n"
                "CODEX_TITLE_1=Work\n",
            )
            accounts = codex_accounts.load_saved_accounts(path)
            with mock.patch.object(codex_accounts, "CODEX_CONFIG_PATH", path), \
                    mock.patch.object(codex, "get_cached_or_fetch", self_passthrough_cache()), \
                    mock.patch.object(codex.requests, "Session", return_value=FakeSession(script)), \
                    mock.patch.object(codex.requests, "post", side_effect=post), \
                    mock.patch.object(codex.time, "sleep"):
                usages = codex._fetch_codex_account_usages_uncached(accounts)
            saved = codex_accounts.load_saved_accounts(path)
        self.assertNotIn("_error", usages[0])
        self.assertEqual(len(posts), 2)
        self.assertEqual(saved[0]["key"], "fresh")


class CodexClearedAccountIdTests(unittest.TestCase):
    def test_a_cleared_account_id_is_not_resurrected(self) -> None:
        def script(call):
            method, url, headers = call
            if url == "https://chatgpt.com/":
                return FakeResponse(200, {})
            if headers.get("Authorization") == "Bearer fresh":
                return FakeResponse(200, {"plan_type": "pro"})
            return FakeResponse(401, {})

        account = account_snapshot(key="stale", account_id="acc-1")
        updated = dict(account, key="fresh", refresh_token="rotated", account_id="")
        with mock.patch.object(codex, "get_cached_or_fetch", self_passthrough_cache()), \
                mock.patch.object(codex, "refresh_saved_account", return_value=updated), \
                mock.patch.object(codex.requests, "Session", return_value=FakeSession(script)):
            usage, used = codex._fetch_codex_account_usage_uncached(account)
        self.assertEqual(used["account_id"], "")


class CodexDuplicateIdRemovalTests(unittest.TestCase):
    def duplicate_conf(self, path):
        write_conf(
            path,
            "CODEX_ACCESS_TOKEN_1=a1\n"
            "CODEX_REFRESH_TOKEN_1=r1\n"
            "CODEX_ID_1=same\n"
            "CODEX_TITLE_1=Title1\n"
            "CODEX_ACCESS_TOKEN_2=a2\n"
            "CODEX_REFRESH_TOKEN_2=r2\n"
            "CODEX_ID_2=same\n"
            "CODEX_TITLE_2=Title2\n",
        )
        return codex_accounts.load_saved_accounts(path)

    def test_removing_the_other_duplicate_refuses_substitution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            snapshot = self.duplicate_conf(path)
            # The settings page removes account 2 while its fetch is in flight.
            codex_accounts.update_codex_accounts(
                [{"index": 1, "title": "Title1"}],
                codex_accounts.public_accounts(snapshot),
                path,
            )
            exchanges = []

            def exchange(refresh_token):
                exchanges.append(refresh_token)
                return "fresh2", "rotated2"

            result = codex_accounts.refresh_saved_account(
                snapshot[1],
                exchange,
                path,
                ambiguous_ids=codex_accounts.ambiguous_account_ids(snapshot),
            )
            text = path.read_text(encoding="utf-8")
        # The remaining account must not stand in for the removed one.
        self.assertIsNone(result)
        self.assertEqual(exchanges, [])
        self.assertIn("CODEX_ACCESS_TOKEN_1=a1", text)
        self.assertNotIn("fresh2", text)

    def test_a_replacement_with_the_same_id_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            snapshot = self.duplicate_conf(path)
            codex_accounts.update_codex_accounts(
                [
                    {"index": 1, "title": "Title1"},
                    {"key": "a3", "refresh_token": "r3", "title": "Title2"},
                ],
                codex_accounts.public_accounts(snapshot),
                path,
            )
            # Force the replacement to keep the ambiguous id by hand.
            text = path.read_text(encoding="utf-8").replace("CODEX_ID_2=", "CODEX_ID_2=same\nCODEX_OLD_ID=")
            write_conf(path, text)
            exchanges = []

            def exchange(refresh_token):
                exchanges.append(refresh_token)
                return "fresh2", "rotated2"

            result = codex_accounts.refresh_saved_account(
                snapshot[1],
                exchange,
                path,
                ambiguous_ids=codex_accounts.ambiguous_account_ids(snapshot),
            )
        self.assertIsNone(result)
        self.assertEqual(exchanges, [])

    def test_renumbering_an_unchanged_duplicate_still_matches_by_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            snapshot = self.duplicate_conf(path)
            # Remove the FIRST duplicate; account 2 is renumbered to index 1
            # with unchanged credentials.
            codex_accounts.update_codex_accounts(
                [{"index": 2, "title": "Title2"}],
                codex_accounts.public_accounts(snapshot),
                path,
            )
            exchanges = []

            def exchange(refresh_token):
                exchanges.append(refresh_token)
                return "fresh2", "rotated2"

            result = codex_accounts.refresh_saved_account(
                snapshot[1],
                exchange,
                path,
                ambiguous_ids=codex_accounts.ambiguous_account_ids(snapshot),
            )
            saved = codex_accounts.load_saved_accounts(path)
        self.assertEqual(exchanges, ["r2"])
        self.assertEqual(result["key"], "fresh2")
        self.assertEqual(saved[0]["key"], "fresh2")

    def test_the_provider_never_retries_with_the_other_duplicate(self) -> None:
        headers_used = []

        def script(call):
            method, url, headers = call
            if url == "https://chatgpt.com/":
                return FakeResponse(200, {})
            auth = headers.get("Authorization")
            headers_used.append(auth)
            if auth == "Bearer a1":
                return FakeResponse(200, {"plan_type": "pro", "owner": "one"})
            return FakeResponse(401, {})

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            snapshot = self.duplicate_conf(path)
            # Account 2 is removed after the snapshot, while the fetch runs.
            codex_accounts.update_codex_accounts(
                [{"index": 1, "title": "Title1"}],
                codex_accounts.public_accounts(snapshot),
                path,
            )
            with mock.patch.object(codex_accounts, "CODEX_CONFIG_PATH", path), \
                    mock.patch.object(codex, "get_cached_or_fetch", self_passthrough_cache()), \
                    mock.patch.object(codex, "ACCOUNTS_FETCH_WORKERS", 1), \
                    mock.patch.object(codex.requests, "Session", return_value=FakeSession(script)):
                usages = codex._fetch_codex_account_usages_uncached(snapshot)
        # Title2's card must be its own error, never account 1's quota.
        self.assertNotIn("_error", usages[0])
        self.assertIn("_error", usages[1])
        self.assertEqual(
            usages[1]["identity"]["workspace_id"],
            codex_accounts.account_ids(snapshot)[1],
        )
        # The retry for account 2 never used account 1's access token.
        self.assertNotIn("Bearer a1", headers_used[2:])


class CodexSetupLockedGuardTests(unittest.TestCase):
    def test_save_guard_rejects_credentials_changed_after_the_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN_1=old\nCODEX_REFRESH_TOKEN_1=old-rt\n"
                "CODEX_TITLE_1=Work\n",
            )
            saved = codex_accounts.load_saved_accounts(path)
            expected = codex_accounts.credential_snapshot(saved)
            codex_accounts.refresh_saved_account(
                saved[0], lambda token: ("fresh", "rotated"), path
            )
            with self.assertRaisesRegex(ValueError, "credentials changed"):
                codex_accounts.save_codex_accounts(
                    [{"key": "old", "refresh_token": "old-rt", "title": "Work"}],
                    path,
                    expected_credentials=expected,
                )
            text = path.read_text(encoding="utf-8")
        self.assertIn("CODEX_ACCESS_TOKEN_1=fresh", text)

    def test_setup_save_is_refused_when_a_rotation_lands_while_waiting(self) -> None:
        import threading
        import time as time_module

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN_1=old\nCODEX_REFRESH_TOKEN_1=old-rt\n"
                "CODEX_TITLE_1=Work\n",
            )
            saved = codex_accounts.load_saved_accounts(path)
            expected_credentials = codex_accounts.credential_snapshot(saved)
            in_exchange = threading.Event()
            release = threading.Event()

            def exchange(refresh_token):
                in_exchange.set()
                release.wait(5)
                return "fresh", "rotated"

            refresh_thread = threading.Thread(
                target=codex_accounts.refresh_saved_account,
                args=(saved[0], exchange, path),
            )
            refresh_thread.start()
            self.assertTrue(in_exchange.wait(5))
            errors = []

            def save():
                try:
                    codex_accounts.save_codex_accounts(
                        [{"key": "old", "refresh_token": "old-rt", "title": "Work"}],
                        path,
                        expected_credentials=expected_credentials,
                    )
                except Exception as error:  # noqa: BLE001 - recorded for assertion
                    errors.append(error)

            save_thread = threading.Thread(target=save)
            save_thread.start()
            time_module.sleep(0.1)  # the save is blocked on the credential lock
            release.set()
            refresh_thread.join(5)
            save_thread.join(5)
            text = path.read_text(encoding="utf-8")
        self.assertEqual(len(errors), 1)
        self.assertIn("credentials changed", str(errors[0]))
        self.assertIn("CODEX_ACCESS_TOKEN_1=fresh", text)
        self.assertIn("CODEX_REFRESH_TOKEN_1=rotated", text)

    def test_setup_passes_the_credential_snapshot_to_the_save(self) -> None:
        import agent_quota

        saved = [{"key": "tok", "refresh_token": "rt", "account_id": "acc",
                  "title": "Work", "id": "card-1", "index": 1}]
        captured = {}
        console = mock.Mock()

        def capture(accounts, **kwargs):
            captured["accounts"] = accounts
            captured["kwargs"] = kwargs

        with mock.patch.object(agent_quota, "Console", return_value=console), \
                mock.patch.object(agent_quota.Confirm, "ask", return_value=True), \
                mock.patch.object(agent_quota, "Prompt") as prompt, \
                mock.patch.object(codex_accounts, "load_saved_accounts", return_value=saved), \
                mock.patch.object(codex_accounts, "save_codex_accounts", side_effect=capture):
            prompt.ask.side_effect = ["tok", "", "Work", ""]
            agent_quota._maybe_prompt_for_codex_accounts(console)
        self.assertEqual(
            captured["kwargs"]["expected_credentials"],
            codex_accounts.credential_snapshot(saved),
        )


class CodexMidFetchDuplicateTests(unittest.TestCase):
    def test_a_duplicate_added_during_the_fetch_is_not_substituted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN_1=a1\n"
                "CODEX_REFRESH_TOKEN_1=r1\n"
                "CODEX_ID_1=unique-at-start\n"
                "CODEX_TITLE_1=Alpha\n",
            )
            snapshot = codex_accounts.load_saved_accounts(path)
            # During the fetch another writer adds B with the SAME id, rotates
            # A to index 2, and puts B at A's old index 1.
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN_1=b1\n"
                "CODEX_REFRESH_TOKEN_1=rb1\n"
                "CODEX_ID_1=unique-at-start\n"
                "CODEX_TITLE_1=Beta\n"
                "CODEX_ACCESS_TOKEN_2=a1-rotated\n"
                "CODEX_REFRESH_TOKEN_2=r1-rotated\n"
                "CODEX_ID_2=unique-at-start\n"
                "CODEX_TITLE_2=Alpha\n",
            )
            exchanges = []

            def exchange(refresh_token):
                exchanges.append(refresh_token)
                return "fresh-a", "rotated-a"

            result = codex_accounts.refresh_saved_account(
                snapshot[0],
                exchange,
                path,
                ambiguous_ids=codex_accounts.ambiguous_account_ids(snapshot),
            )
            text = path.read_text(encoding="utf-8")
        # The id is ambiguous in the file now: no fallback may hand B's
        # credentials to A's refresh.
        self.assertIsNone(result)
        self.assertEqual(exchanges, [])
        self.assertNotIn("fresh-a", text)

    def test_the_current_file_duplicate_set_is_enough_without_the_snapshot_set(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN_1=a1\nCODEX_REFRESH_TOKEN_1=r1\n"
                "CODEX_ID_1=dup\nCODEX_TITLE_1=Alpha\n",
            )
            snapshot = codex_accounts.load_saved_accounts(path)
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN_1=b1\nCODEX_REFRESH_TOKEN_1=rb1\n"
                "CODEX_ID_1=dup\nCODEX_TITLE_1=Beta\n"
                "CODEX_ACCESS_TOKEN_2=a1-\nCODEX_REFRESH_TOKEN_2=r1-\n"
                "CODEX_ID_2=dup\nCODEX_TITLE_2=Alpha\n",
            )
            exchanges = []

            def exchange(refresh_token):
                exchanges.append(refresh_token)
                return "fresh-a", "rotated-a"

            result = codex_accounts.refresh_saved_account(
                snapshot[0], exchange, path, ambiguous_ids=set()
            )
        self.assertIsNone(result)
        self.assertEqual(exchanges, [])

    def test_the_provider_retry_never_uses_a_mid_fetch_duplicate_header(self) -> None:
        headers_used = []

        def script(call):
            method, url, headers = call
            if url == "https://chatgpt.com/":
                return FakeResponse(200, {})
            auth = headers.get("Authorization")
            headers_used.append(auth)
            if auth == "Bearer a1":
                return FakeResponse(401, {})
            return FakeResponse(200, {"plan_type": "pro"})

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN_1=a1\nCODEX_REFRESH_TOKEN_1=r1\n"
                "CODEX_ID_1=unique-at-start\nCODEX_TITLE_1=Alpha\n",
            )
            snapshot = codex_accounts.load_saved_accounts(path)
            # B appears with A's id while A's fetch is in flight.
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN_1=b1\nCODEX_REFRESH_TOKEN_1=rb1\n"
                "CODEX_ID_1=unique-at-start\nCODEX_TITLE_1=Beta\n"
                "CODEX_ACCESS_TOKEN_2=a1-\nCODEX_REFRESH_TOKEN_2=r1-\n"
                "CODEX_ID_2=unique-at-start\nCODEX_TITLE_2=Alpha\n",
            )
            with mock.patch.object(codex_accounts, "CODEX_CONFIG_PATH", path), \
                    mock.patch.object(codex, "get_cached_or_fetch", self_passthrough_cache()), \
                    mock.patch.object(codex.requests, "Session", return_value=FakeSession(script)), \
                    mock.patch.object(codex.time, "sleep"):
                usages = codex._fetch_codex_account_usages_uncached(snapshot)
        self.assertIn("_error", usages[0])
        # The only request for A used A's token; B's token was never adopted.
        self.assertNotIn("Bearer b1", headers_used)


class CodexSetupMergeTests(unittest.TestCase):
    def test_entering_one_accounts_access_with_anothers_refresh_is_refused(self) -> None:
        import agent_quota

        saved = [
            {"key": "a1", "refresh_token": "r1", "account_id": "acc-a",
             "title": "Alpha", "id": "card-a", "index": 1},
            {"key": "a2", "refresh_token": "r2", "account_id": "acc-b",
             "title": "Beta", "id": "card-b", "index": 2},
        ]
        saves = []
        console = mock.Mock()

        def capture(accounts, **kwargs):
            saves.append(accounts)

        with mock.patch.object(agent_quota, "Console", return_value=console), \
                mock.patch.object(agent_quota.Confirm, "ask", return_value=True), \
                mock.patch.object(agent_quota, "Prompt") as prompt, \
                mock.patch.object(codex_accounts, "load_saved_accounts", return_value=saved), \
                mock.patch.object(codex_accounts, "save_codex_accounts", side_effect=capture):
            # A's access token with B's refresh token.
            prompt.ask.side_effect = ["a1", "r2", "Merged", ""]
            agent_quota._maybe_prompt_for_codex_accounts(console)
        self.assertEqual(saves, [])
        printed = " ".join(str(call) for call in console.print.call_args_list)
        self.assertIn("different saved accounts", printed)
