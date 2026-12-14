"""Codex multi-account support: codex.conf parsing, fetch wiring, and the
account-card identity the popup and settings page share."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import codex_accounts
import providers.codex as codex
from agent_quota import Metric, _Provider, _user_codex, fetch_one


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
                    "index": 1,
                },
                {
                    "key": "second",
                    "refresh_token": "",
                    "account_id": "",
                    "title": "Work",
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


class CodexAccountFetchTests(unittest.TestCase):
    def passthrough_cache(self, log=None):
        def fake(name, fetch, ttl=None, ttl_for=None):
            if log is not None:
                log.append((name, ttl, ttl_for))
            return fetch()

        return fake

    def fetch_account(self, script, account):
        session = FakeSession(script)
        with mock.patch.object(codex.requests, "Session", return_value=session), \
                mock.patch.object(codex.requests, "post") as post:
            return codex._fetch_codex_account_usage_uncached(account), session, post

    def test_saved_accounts_are_fetched_through_their_tokens(self) -> None:
        usage = {"rate_limit": {"primary_window": {"used_percent": 25}}, "plan_type": "plus"}
        seen_headers = {}

        def script(call):
            method, url, headers = call
            if url == "https://chatgpt.com/":
                return FakeResponse(200, {})
            seen_headers.update(headers)
            return FakeResponse(200, usage)

        accounts = [{"key": "tok", "refresh_token": "r", "account_id": "acc-1", "title": "Work", "index": 1}]
        with mock.patch.object(codex, "get_cached_or_fetch", self.passthrough_cache()), \
                mock.patch.object(codex.requests, "Session", return_value=FakeSession(script)):
            usages = codex._fetch_codex_account_usages_uncached(accounts)
        identity = usages[0]["identity"]
        self.assertTrue(identity["account"])
        self.assertEqual(identity["plan"], "Work")
        self.assertEqual(identity["source"], "codex.conf")
        self.assertEqual(identity["workspace_id"], codex_accounts.key_fingerprint("r"))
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

        named = [{"key": "t1", "title": "Work", "index": 1}]
        unnamed = [{"key": "t2", "title": "", "index": 1}]
        with mock.patch.object(codex, "get_cached_or_fetch", self.passthrough_cache()), \
                mock.patch.object(codex.requests, "Session", return_value=FakeSession(make_script())):
            named_usages = codex._fetch_codex_account_usages_uncached(named)
            unnamed_usages = codex._fetch_codex_account_usages_uncached(unnamed)
        self.assertEqual(named_usages[0]["identity"]["plan"], "Work")
        self.assertEqual(unnamed_usages[0]["identity"]["plan"], "plus")
        self.assertNotEqual(
            named_usages[0]["identity"]["workspace_id"],
            unnamed_usages[0]["identity"]["workspace_id"],
        )

    def test_a_rejected_access_token_is_refreshed_once_and_retried(self) -> None:
        usage = {"plan_type": "pro"}
        post_calls = []

        def script(call):
            method, url, headers = call
            if url == "https://chatgpt.com/":
                return FakeResponse(200, {})
            if headers.get("Authorization") == "Bearer fresh":
                return FakeResponse(200, usage)
            return FakeResponse(401, {})

        session = FakeSession(script)

        def fake_post(url, json=None, **kwargs):
            post_calls.append((url, json))
            return FakeResponse(200, {"access_token": " fresh ", "refresh_token": "r2"})

        account = {"key": "stale", "refresh_token": "r1", "title": "Work", "index": 1}
        with mock.patch.object(codex.requests, "Session", return_value=session), \
                mock.patch.object(codex.requests, "post", side_effect=fake_post):
            usage_data = codex._fetch_codex_account_usage_uncached(account)
        self.assertEqual(usage_data, usage)
        self.assertEqual(
            post_calls,
            [(
                codex.OAUTH_TOKEN_URL,
                {
                    "client_id": codex.OAUTH_CLIENT_ID,
                    "grant_type": "refresh_token",
                    "refresh_token": "r1",
                },
            )],
        )
        usage_urls = [call[1] for call in session.calls if "backend-api" in call[1]]
        self.assertGreaterEqual(len(usage_urls), 2)

    def test_a_rejected_token_without_a_saved_refresh_token_is_a_card_error(self) -> None:
        def script(call):
            method, url, headers = call
            if url == "https://chatgpt.com/":
                return FakeResponse(200, {})
            return FakeResponse(401, {})

        accounts = [{"key": "stale", "refresh_token": "", "title": "Work", "index": 1}]
        with mock.patch.object(codex, "get_cached_or_fetch", self.passthrough_cache()), \
                mock.patch.object(codex.requests, "Session", return_value=FakeSession(script)):
            usages = codex._fetch_codex_account_usages_uncached(accounts)
        self.assertIn("_error", usages[0])
        self.assertIn("401", usages[0]["_error"]["message"])
        # The failed account keeps its card identity so the card survives.
        identity = usages[0]["identity"]
        self.assertEqual(identity["workspace_id"], codex_accounts.key_fingerprint("stale"))
        self.assertEqual(identity["plan"], "Work")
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
            {"key": "bad", "title": "Broken", "index": 1},
            {"key": "good", "title": "Works", "index": 2},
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
        accounts = [{"key": "tok", "title": "Work", "index": 1}]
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

    def test_without_saved_accounts_the_browser_flow_stays_the_single_account(self) -> None:
        with mock.patch.object(codex, "load_saved_accounts", return_value=[]), \
                mock.patch.object(
                    codex, "_get_codex_browser_usages",
                    return_value=[{"identity": {"workspace_id": "ws-1"}, "source": "chrome"}],
                ) as browser, \
                mock.patch.object(codex, "get_codex_account_usages") as account_usages:
            usages = codex.get_codex_usages(["chrome"])
        self.assertEqual(usages, [{"identity": {"workspace_id": "ws-1"}, "source": "chrome"}])
        browser.assert_called_once_with(["chrome"])
        account_usages.assert_not_called()

    def test_account_cache_is_keyed_and_invalidated_by_account_changes(self) -> None:
        accounts = [{"key": "tok", "refresh_token": "r1", "title": "Work", "index": 1}]
        log = []
        fetches = []
        cached = []

        def fake_cache(name, fetch, ttl=None, ttl_for=None):
            log.append((name, ttl))
            if ttl == 0:
                cached.clear()
            if not cached:
                cached.append(fetch())
            return cached[0]

        def fetch(*_args):
            fetches.append(1)
            return [{
                "identity": {
                    "plan": "Work",
                    "workspace_id": codex_accounts.key_fingerprint("r1"),
                    "account": True,
                    "source": "codex.conf",
                }
            }]

        with mock.patch.object(codex, "get_cached_or_fetch", side_effect=fake_cache), \
                mock.patch.object(
                    codex, "_fetch_codex_account_usages_uncached", side_effect=fetch
                ) as uncached:
            codex.get_codex_account_usages(accounts)
            # A matching cache is reused across runs.
            codex.get_codex_account_usages(accounts)
            self.assertEqual(len(fetches), 1)
            # A saved title change must refetch: the cache identity includes it.
            codex.get_codex_account_usages([dict(accounts[0], title="Office")])
        self.assertEqual(len(fetches), 2)
        # One read per run, plus the invalidated refetch of the rename.
        self.assertEqual([entry[0] for entry in log], ["codex:conf"] * 4)
        uncached.assert_called()

    def test_cache_matcher_rejects_old_shapes_and_id_drift(self) -> None:
        workspace_id = codex_accounts.key_fingerprint("r1")
        good = {"identity": {"plan": "Work", "workspace_id": workspace_id, "account": True}}
        self.assertTrue(codex._account_cache_matches([good], [("Work", workspace_id)]))
        # A renamed account (same id) still matches: the default-title rule.
        self.assertTrue(codex._account_cache_matches([good], [("", workspace_id)]))
        self.assertFalse(codex._account_cache_matches([good], [("Other", workspace_id)]))
        self.assertFalse(
            codex._account_cache_matches(
                [{"identity": {"plan": "Work", "workspace_id": workspace_id}}],
                [("Work", workspace_id)],
            )
        )
        self.assertFalse(codex._account_cache_matches([], [("Work", workspace_id)]))
        self.assertFalse(codex._account_cache_matches("cached", [("Work", workspace_id)]))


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


if __name__ == "__main__":
    unittest.main()


class CodexHandWrittenFileTests(unittest.TestCase):
    def test_an_unnumbered_hand_written_account_is_account_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex.conf"
            write_conf(
                path,
                "CODEX_ACCESS_TOKEN=solo\n"
                "CODEX_REFRESH_TOKEN=refresh\n"
                "CODEX_TITLE=Personal\n"
                "CODEX_ACCESS_TOKEN_2=second\n",
            )
            accounts = codex_accounts.load_saved_accounts(path)
            # A save renumbers, so the hand-written spellings never survive.
            codex_accounts.save_codex_accounts(accounts, path)
            text = path.read_text(encoding="utf-8")
        self.assertEqual(
            [(account["key"], account["title"]) for account in accounts],
            [("solo", "Personal"), ("second", "")],
        )
        self.assertNotIn("CODEX_ACCESS_TOKEN=", text)
        self.assertNotIn("CODEX_TITLE=", text)
        self.assertIn("CODEX_TITLE_1=Personal", text)
