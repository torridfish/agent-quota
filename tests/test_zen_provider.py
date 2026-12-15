"""Zen workspace selection, isolation, deadlines and per-card state."""

import json
import os
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from rich.console import Console

import agent_quota
import common
import toml_edit
from providers import zen


class ZenProviderTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Path(tmp.name) / "zen.conf"
        self.cache = Path(tmp.name) / "cache"
        self.enterContext(patch.object(common, "CACHE_DIR", self.cache))
        self.enterContext(patch.object(toml_edit, "lock_dir", return_value=Path(tmp.name) / "locks"))
        self.enterContext(patch.object(common, "ACTIVE_PROVIDER_TIMEOUT", None))
        self.enterContext(patch.object(zen, "CONFIG_PATH", self.config))
        self.cookies = self.enterContext(patch.object(
            zen, "load_cookies", return_value=({"session": "private-cookie"}, "chrome")
        ))
        self.request = self.enterContext(patch.object(zen.requests, "get", side_effect=self.get))
        self.provider = agent_quota._build_providers()["zen"]
        self.balances = {"wrk_a": 123, "wrk_b": 456, "wrk_c": 789}
        self.config.write_text(
            "API_KEY=private-key\nWORKSPACE_ID=wrk_c\nWORKSPACE_ID_2=wrk_a\n"
            "WORKSPACE_TITLE_2=lab [x] (EU)\nWORKSPACE_ID_7=wrk_b\n"
        )

    def get(self, url, **kwargs):
        response = Mock(status_code=200)
        if url.endswith("/orgs"):
            response.json.return_value = [{"id": key} for key in self.balances]
        elif url.endswith("/billing/status"):
            key = kwargs["headers"]["x-org-id"]
            response.json.return_value = {"balanceMicroCents": self.balances[key] * 10**6}
        else:
            self.fail(f"unexpected request to {url}")
        return response

    def fetch(self, browser="chrome"):
        return agent_quota.fetch_one("zen", self.provider, [browser])

    def billed(self):
        return sorted(call.kwargs["headers"]["x-org-id"] for call in self.request.call_args_list
                      if call.args[0].endswith("/billing/status"))

    def test_only_numbered_workspaces_share_one_session_and_keep_verbatim_titles(self):
        statuses = self.fetch()
        self.assertEqual(self.billed(), ["wrk_a", "wrk_b"])
        self.cookies.assert_called_once_with("opencode.ai", ["chrome"])
        self.assertEqual(self.request.call_count, 3)
        cards = agent_quota._status_json(statuses)["statuses"]
        self.assertEqual([card["workspace_id"] for card in cards], ["wrk_a", "wrk_b"])
        self.assertEqual([card["plan"] for card in cards], ["lab [x] (EU)", "wrk_b"])
        self.assertEqual([card["metrics"][0]["value"] for card in cards], ["$1.23", "$4.56"])
        for card in cards:
            self.assertEqual(card["identity"]["workspace_id"], card["workspace_id"])
            self.assertEqual(card["identity"]["account_title"], card["plan"])
            self.assertEqual(card["source"], "browser")
            self.assertFalse(card["account"])
        self.assertNotIn("private-", json.dumps(cards))
        console = Console(record=True, width=100)
        console.print(agent_quota.render_tables(statuses))
        self.assertIn("lab [x] (EU)", console.export_text())

    def test_single_numbered_then_legacy_and_browser_default(self):
        for selector, expected_id, balance in [
            ("WORKSPACE_ID_1=wrk_b", "wrk_b", "$4.56"),
            ("WORKSPACE_ID=wrk_c", "", "$7.89"),
            ("", "", "$1.23"),
        ]:
            self.config.write_text(selector)
            status, = self.fetch()
            self.assertEqual(status.workspace_id, expected_id)
            self.assertEqual(status.metrics[0].value, balance)
            self.assertEqual(status.plan, expected_id)

    def test_cache_and_freshness_belong_to_each_workspace_and_browser(self):
        a, b = self.fetch()
        self.assertNotEqual(a.cache.path, b.cache.path)
        os.utime(a.cache.path, (time.time() - 40,) * 2)
        self.request.reset_mock()
        cards = agent_quota._status_json(self.fetch())["statuses"]
        self.assertGreaterEqual(cards[0]["freshness"]["age_seconds"], 39)
        self.assertLess(cards[1]["freshness"]["age_seconds"], 10)
        for card, status in zip(cards, [a, b]):
            self.assertEqual(card["freshness"]["file"], status.cache.path.name)
            self.assertEqual(card["freshness"]["ttl_seconds"], zen.CACHE_TTL)
            self.assertNotIn("private-", status.cache.path.read_text())
        self.request.assert_not_called()
        self.config.write_text(self.config.read_text().replace("lab [x] (EU)", "New"))
        self.assertEqual(self.fetch()[0].plan, "New")
        self.assertEqual(self.billed(), ["wrk_a"])
        self.request.reset_mock()
        self.config.write_text(self.config.read_text().replace("wrk_a", "wrk_c"))
        self.assertEqual(self.fetch()[0].metrics[0].value, "$7.89")
        self.assertEqual(self.billed(), ["wrk_c"])
        self.request.reset_mock()
        self.fetch("firefox")
        self.assertEqual(self.billed(), ["wrk_b", "wrk_c"])

    def test_missing_workspace_and_rejected_requests_never_use_default_balance(self):
        self.config.write_text(self.config.read_text() + "WORKSPACE_ID_8=wrk_unknown\n")
        def get(url, **kwargs):
            if kwargs["headers"].get("x-org-id") == "wrk_a":
                raise RuntimeError("private-cookie")
            return self.get(url, **kwargs)
        self.request.side_effect = get
        with patch.object(zen, "_fetch_balance_from_legacy_page") as legacy:
            a, b, missing = self.fetch()
            legacy.assert_not_called()
        self.assertEqual([a.state, b.state, missing.state], ["net_err", "ok", "auth_err"])
        self.assertEqual((a.workspace_id, a.plan), ("wrk_a", "lab [x] (EU)"))
        self.assertEqual(missing.workspace_id, "wrk_unknown")
        self.assertEqual(self.billed(), ["wrk_a", "wrk_b"])
        self.assertNotIn("private-cookie", a.error)
        self.assertIsNone(a.cache)
        self.assertIsNotNone(b.cache)
        console = Console(record=True, width=100)
        console.print(agent_quota.render_tables([a, b, missing]))
        self.assertIn("lab [x] (EU)", console.export_text())

    def test_cookie_read_failure_keeps_auth_error_and_reason(self):
        self.cookies.side_effect = RuntimeError("no browser profile")
        a, b = self.fetch()
        self.assertEqual([a.state, b.state], ["auth_err", "auth_err"])
        for card in (a, b):
            self.assertIn("Failed to read cookies: no browser profile", card.error)
            self.assertIsNone(card.cache)
        self.assertEqual([a.workspace_id, b.workspace_id], ["wrk_a", "wrk_b"])

    def test_missing_workspace_auth_state_does_not_depend_on_the_words(self):
        self.config.write_text("WORKSPACE_ID_1=wrk_missing\n")
        status, = self.fetch()
        self.assertEqual(status.state, "auth_err")
        self.assertNotIn("cookie", status.error.lower())

    def test_workspace_list_failure_redacts_session_cookie(self):
        def get(url, **kwargs):
            if url.endswith("/orgs"):
                raise RuntimeError(
                    "HTTP 503 service temporarily unavailable private-cookie"
                )
            return self.get(url, **kwargs)
        self.request.side_effect = get
        a, b = self.fetch()
        for card in (a, b):
            self.assertIn("HTTP 503 service temporarily unavailable", card.error)
            self.assertNotIn("private-cookie", card.error)

    def test_request_failure_keeps_safe_reason_and_hides_session_cookie(self):
        def get(url, **kwargs):
            if kwargs["headers"].get("x-org-id") == "wrk_a":
                raise RuntimeError(
                    "HTTP 503 service temporarily unavailable private-cookie"
                )
            return self.get(url, **kwargs)
        self.request.side_effect = get
        a, b = self.fetch()
        self.assertEqual((a.state, b.state), ("net_err", "ok"))
        self.assertIn("HTTP 503 service temporarily unavailable", a.error)
        self.assertNotIn("private-cookie", a.error)
        self.assertEqual(b.metrics[0].value, "$4.56")

    def test_failed_worker_start_keeps_healthy_card_and_does_not_stick(self):
        attempts = 0
        real_start = threading.Thread.start

        def start(thread):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("cannot start worker")
            return real_start(thread)

        with patch.object(zen.threading.Thread, "start", start):
            first = self.fetch()
        self.assertEqual([s.workspace_id for s in first], ["wrk_a", "wrk_b"])
        self.assertEqual(first[0].state, "net_err")
        self.assertIn("cannot start worker", first[0].error)
        self.assertEqual(first[1].metrics[0].value, "$4.56")
        second = self.fetch()
        self.assertEqual([s.state for s in second], ["ok", "ok"])
        self.assertEqual(second[0].metrics[0].value, "$1.23")

    def test_slow_first_workspace_keeps_healthy_card_and_limits_request_timeout(self):
        release = threading.Event()
        done = threading.Event()
        def get(url, **kwargs):
            if kwargs["headers"].get("x-org-id") == "wrk_a":
                release.wait(3)
                done.set()
            return self.get(url, **kwargs)
        self.request.side_effect = get
        try:
            statuses = agent_quota.fetch_all({"zen": self.provider}, None, timeout=0.4)
            self.assertEqual([s.workspace_id for s in statuses], ["wrk_a", "wrk_b"])
            a, b = statuses
            self.assertIn("timed out", a.error.lower())
            self.assertEqual(b.metrics[0].value, "$4.56")
            self.assertIsNone(a.cache)
            self.assertEqual(b.cache.ttl, zen.CACHE_TTL)
            self.assertTrue(all(0 < c.kwargs["timeout"] <= 0.2 for c in self.request.call_args_list))
            again = agent_quota.fetch_all({"zen": self.provider}, None, timeout=0.4)
            self.assertEqual(again[1].state, "ok")
            self.assertEqual(self.billed(), ["wrk_a", "wrk_b"])
        finally:
            release.set()
            done.wait(1)

    def test_fresh_cache_does_not_wait_behind_slow_workspace_requests(self):
        self.balances = {f"wrk_{i}": (i + 1) * 100 for i in range(5)}
        self.config.write_text("".join(
            f"WORKSPACE_ID_{index}={workspace}\n"
            for index, workspace in enumerate(self.balances, 1)
        ))
        initial = self.fetch()
        for card in initial[:4]:
            card.cache.path.unlink()
        release = threading.Event()
        slow = set(list(self.balances)[:4])

        def get(url, **kwargs):
            if kwargs["headers"].get("x-org-id") in slow:
                release.wait(2)
            return self.get(url, **kwargs)

        self.request.side_effect = get
        try:
            statuses = agent_quota.fetch_all(
                {"zen": self.provider}, ["chrome"], timeout=1.0
            )
        finally:
            release.set()
        self.assertEqual([status.workspace_id for status in statuses], list(self.balances))
        self.assertEqual([status.state for status in statuses], ["net_err"] * 4 + ["ok"])
        self.assertEqual(statuses[-1].metrics[0].value, "$5.00")
        self.assertGreater(statuses[-1].cache.mtime, 0)

    def test_parallelism_is_bounded_and_results_keep_configuration_order(self):
        self.balances = {f"wrk_{i}": i for i in range(10)}
        self.config.write_text("".join(f"WORKSPACE_ID_{i}={key}\n"
                                       for i, key in enumerate(self.balances, 1)))
        lock = threading.Lock()
        active = peak = 0
        def get(url, **kwargs):
            nonlocal active, peak
            if url.endswith("/billing/status"):
                with lock:
                    active += 1
                    peak = max(peak, active)
                time.sleep(0.02)
                with lock:
                    active -= 1
            return self.get(url, **kwargs)
        self.request.side_effect = get
        statuses = self.fetch()
        self.assertEqual([s.workspace_id for s in statuses], list(self.balances))
        self.assertGreater(peak, 1)
        self.assertLessEqual(peak, 4)
