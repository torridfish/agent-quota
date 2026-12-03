"""Shared display thresholds: the CLI tables and the GNOME popup read one source.

The popup used to own warning/critical in gsettings while the terminal tables
hard-coded 30/10, so a user who tuned one surface silently desynced the other.
The shared thresholds live in their own `[display]` table of `config.toml`, and
both surfaces resolve severity through `metric_state()` from those values.
"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import agent_quota


class MetricStateTest(unittest.TestCase):
    def setUp(self):
        # Never read the developer's own config.toml: the defaults must hold
        # wherever the tests run.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.object(agent_quota, "CONFIG_PATH", Path(tmp.name) / "config.toml")
        patcher.start()
        self.addCleanup(patcher.stop)
        agent_quota.reset_display_thresholds()
        self.addCleanup(agent_quota.reset_display_thresholds)

    def tearDown(self):
        agent_quota.reset_display_thresholds()

    def state(self, pct: float | None, is_remaining: bool = True) -> str:
        return agent_quota.metric_state(pct, is_remaining, (30, 10))

    def test_remaining_boundaries(self):
        self.assertEqual(self.state(100), "ok")
        self.assertEqual(self.state(31), "ok")
        self.assertEqual(self.state(30), "warning")
        self.assertEqual(self.state(11), "warning")
        self.assertEqual(self.state(10), "critical")
        self.assertEqual(self.state(0), "critical")

    def test_spend_metrics_are_inverted(self):
        # Pay-as-you-go metrics report usage, not remaining balance.
        self.assertEqual(self.state(0, is_remaining=False), "ok")
        self.assertEqual(self.state(69, is_remaining=False), "ok")
        self.assertEqual(self.state(70, is_remaining=False), "warning")
        self.assertEqual(self.state(90, is_remaining=False), "critical")

    def test_missing_percentage_is_ok(self):
        self.assertEqual(self.state(None), "ok")
        self.assertEqual(agent_quota.metric_state(None, False), "ok")

    def test_remaining_percent_normalizes(self):
        self.assertEqual(agent_quota.remaining_percent(23, True), 23.0)
        self.assertEqual(agent_quota.remaining_percent(23, False), 77.0)
        self.assertEqual(agent_quota.remaining_percent(140, True), 100.0)
        self.assertEqual(agent_quota.remaining_percent(-5, True), 0.0)
        self.assertIsNone(agent_quota.remaining_percent(None, True))

    def test_usage_bar_follows_the_shared_rule(self):
        # The colour a terminal bar paints must come from the same helper the
        # gauges use, not from the retired hard-coded 30/10 pair.
        bar = agent_quota._UsageBar(35, "35%", is_remaining=True)
        self.assertEqual(bar._color(True), "green")
        with mock.patch.object(agent_quota, "display_thresholds", return_value=(40, 10)):
            self.assertEqual(bar._color(True), "yellow")
        spend = agent_quota._UsageBar(95, "$2", is_remaining=False)
        self.assertEqual(spend._color(False), "red", "95% spent must read critical")


class GnomeTableTest(unittest.TestCase):
    """The [display] table holds the thresholds both surfaces read."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "config.toml"
        patcher = mock.patch.object(agent_quota, "CONFIG_PATH", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        agent_quota.reset_display_thresholds()
        self.addCleanup(agent_quota.reset_display_thresholds)

    def test_defaults_when_the_table_is_missing(self):
        self.assertEqual(agent_quota.load_display_thresholds(None), (30, 10))
        self.assertEqual(agent_quota.load_display_thresholds({}), (30, 10))
        self.assertEqual(agent_quota.load_display_thresholds({"display": []}), (30, 10))

    def test_reads_the_dashed_key_names(self):
        config = {"display": {"warning-threshold": 45, "critical-threshold": 20}}
        self.assertEqual(agent_quota.load_display_thresholds(config), (45, 20))

    def test_accepts_underscore_spelling_for_hand_edits(self):
        config = {"display": {"warning_threshold": 40}}
        self.assertEqual(agent_quota.load_display_thresholds(config), (40, 10))

    def test_values_are_clamped_to_the_old_schema_ranges(self):
        config = {"display": {"warning-threshold": 500, "critical-threshold": -4}}
        self.assertEqual(agent_quota.load_display_thresholds(config), (99, 0))

    def test_unusable_values_fall_back_to_defaults(self):
        config = {"display": {"warning-threshold": "forty", "critical-threshold": True}}
        self.assertEqual(agent_quota.load_display_thresholds(config), (30, 10))

    def test_dashed_key_wins_over_underscore(self):
        config = {"display": {"warning-threshold": 20, "warning_threshold": 60}}
        self.assertEqual(agent_quota.load_display_thresholds(config), (20, 10))

    def test_only_toml_integers_are_accepted(self):
        # The settings page writes ints; a float or a string must not be read
        # differently by the CLI, and inf must not raise.
        for raw in ("25", 25.9, float("inf"), float("nan"), True, [25]):
            config = {"display": {"warning-threshold": raw}}
            self.assertEqual(
                agent_quota.load_display_thresholds(config),
                (30, 10),
                f"{raw!r} should fall back to the default",
            )

    def test_an_inverted_pair_is_swapped(self):
        # A hand-edited critical above warning would otherwise let red swallow
        # every amber value; both readers normalize instead.
        config = {"display": {"warning-threshold": 5, "critical-threshold": 20}}
        self.assertEqual(agent_quota.load_display_thresholds(config), (20, 5))

    def test_an_equal_pair_lowers_critical(self):
        config = {"display": {"warning-threshold": 10, "critical-threshold": 10}}
        self.assertEqual(agent_quota.load_display_thresholds(config), (10, 9))

    def test_metric_state_normalizes_an_explicit_pair(self):
        self.assertEqual(agent_quota.metric_state(15, True, (5, 20)), "warning")
        self.assertEqual(agent_quota.metric_state(3, True, (5, 20)), "critical")
        self.assertEqual(agent_quota.metric_state(25, True, (5, 20)), "ok")
        # Equal pair: critical lowered to warning - 1.
        self.assertEqual(agent_quota.metric_state(10, True, (10, 10)), "warning")
        self.assertEqual(agent_quota.metric_state(9, True, (10, 10)), "critical")

    def test_thresholds_come_from_the_file_and_are_cached(self):
        self.path.write_text('[display]\nwarning-threshold = 55\n')
        self.assertEqual(agent_quota.display_thresholds(), (55, 10))
        self.path.write_text('[display]\nwarning-threshold = 12\n')
        self.assertEqual(agent_quota.display_thresholds(), (55, 10))
        agent_quota.reset_display_thresholds()
        self.assertEqual(agent_quota.display_thresholds(), (12, 10))

    def test_a_display_only_file_is_enough(self):
        # A user who tuned thresholds before ever running `agent-quota setup`
        # must not silently fall back to the defaults.
        self.path.write_text('[display]\nwarning-threshold = 55\ncritical-threshold = 4\n')
        self.assertEqual(agent_quota.display_thresholds(), (55, 4))

    def test_other_tables_are_ignored(self):
        self.path.write_text(
            'enabled = ["claude"]\n'
            "[gnome]\n"
            "warning-threshold = 5\n"
            "[display]\n"
            "critical-threshold = 4\n"
        )
        # The [gnome] mirror must not leak into the shared thresholds.
        self.assertEqual(agent_quota.display_thresholds(), (30, 4))

    def test_watch_refreshes_thresholds_between_frames(self):
        self.path.write_text("[display]\nwarning-threshold = 55\n")
        self.assertEqual(agent_quota.display_thresholds(), (55, 10))
        self.path.write_text("[display]\nwarning-threshold = 15\n")
        agent_quota.reset_display_thresholds()
        self.assertEqual(agent_quota.display_thresholds(), (15, 10))


class StatusJsonTest(unittest.TestCase):
    def test_payload_carries_state_and_thresholds(self):
        window = agent_quota.Metric("5h", "23", pct=23.0, is_remaining=True)
        spend = agent_quota.Metric("Spend", "$8", pct=92.0, is_remaining=False)
        status = agent_quota.ProviderStatus("claude", "Claude", "usage")
        status.metrics = [window, spend]
        with mock.patch.object(agent_quota, "display_thresholds", return_value=(30, 10)):
            payload = agent_quota._status_json([status])

        self.assertEqual(
            payload["display"],
            {"warning_threshold": 30, "critical_threshold": 10},
        )
        metrics = payload["statuses"][0]["metrics"]
        self.assertEqual(metrics[0]["state"], "warning")
        self.assertEqual(metrics[0]["remaining"], 23.0)
        self.assertEqual(metrics[1]["state"], "critical")
        self.assertEqual(metrics[1]["remaining"], 8.0)

    def test_metrics_without_a_percentage_state_ok_and_remaining_none(self):
        balance = agent_quota.Metric("Credits", "$4.00", pct=None)
        status = agent_quota.ProviderStatus("zen", "OpenCode Zen", "payg")
        status.metrics = [balance]
        with mock.patch.object(agent_quota, "display_thresholds", return_value=(30, 10)):
            payload = agent_quota._status_json([status])
        metric = payload["statuses"][0]["metrics"][0]
        self.assertEqual(metric["state"], "ok")
        self.assertIsNone(metric["remaining"])

    def test_spend_gauge_at_95_percent_is_critical(self):
        # The acceptance case: a nearly spent pay-as-you-go balance must turn
        # severity critical on its own, not average away behind healthy gauges.
        spend = agent_quota.Metric("Balance", "$1.00", pct=95.0, is_remaining=False)
        status = agent_quota.ProviderStatus("zen", "OpenCode Zen", "payg")
        status.metrics = [spend]
        with mock.patch.object(agent_quota, "display_thresholds", return_value=(30, 10)):
            payload = agent_quota._status_json([status])
        self.assertEqual(payload["statuses"][0]["metrics"][0]["state"], "critical")

    def test_zero_balance_credit_gauge_is_critical_not_healthy(self):
        # An exhausted balance (is_credit, insufficient) is the worst state
        # there is: the bar renders grey in the popup, but the severity must
        # not read as healthy.
        credit = agent_quota.Metric(
            "Credits", "$0.00", pct=100.0, is_remaining=False,
            is_credit=True, insufficient=True,
        )
        status = agent_quota.ProviderStatus("codex", "Codex", "usage")
        status.metrics = [credit]
        with mock.patch.object(agent_quota, "display_thresholds", return_value=(30, 10)):
            payload = agent_quota._status_json([status])
        self.assertEqual(payload["statuses"][0]["metrics"][0]["state"], "critical")

    def test_the_payload_pair_is_always_normalized(self):
        # Even with an inverted pair hand-edited into the file, --json must
        # never ship thresholds that let red swallow amber.
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text(
                "[display]\nwarning-threshold = 5\ncritical-threshold = 20\n"
            )
            with mock.patch.object(agent_quota, "CONFIG_PATH", path):
                agent_quota.reset_display_thresholds()
                try:
                    status = agent_quota.ProviderStatus("claude", "Claude", "usage")
                    payload = agent_quota._status_json([status])
                finally:
                    agent_quota.reset_display_thresholds()
        self.assertEqual(
            payload["display"], {"warning_threshold": 20, "critical_threshold": 5}
        )


if __name__ == "__main__":
    unittest.main()
