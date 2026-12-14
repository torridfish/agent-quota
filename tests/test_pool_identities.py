"""Quota pool identities the backend feeds the GNOME pool-split cards.

Issue #53: one provider can render as several cards, one per quota pool. The
backend owns the pool names, so every metric carries its pool and the JSON
payload repeats it; these tests pin that contract.
"""

import json
import unittest

from agent_quota import _adapt_gemini, _status_json
from providers.antigravity import _parse_usage, gemini_usage_windows
from providers.metrics import Metric


class PoolLayoutIdTests(unittest.TestCase):
    """Pool card ids pass the settings server's layout validation."""

    def test_pool_ids_validate_like_workspace_ids(self) -> None:
        import sys
        from pathlib import Path

        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "gnome-shell-extension"))
        try:
            import settings_server as server
        finally:
            sys.path.pop(0)
        ids = ["gemini:Gemini", "gemini:C_C", "gemini:Aurora", "go:abc123def456@C_C"]
        raw = server.validate_layout({"columns": 3, "providers": [
            {"id": identifier, "gaugeColumns": 1, "order": []} for identifier in ids
        ]}, {"gemini", "go"})
        self.assertEqual([item["id"] for item in json.loads(raw)["providers"]], ids)


SAMPLE_PAYLOAD = {
    "groups": [
        {
            "name": "Gemini Models",
            "buckets": [
                {
                    "id": "gemini-5h",
                    "window": "5h",
                    "remaining_fraction": 0.853,
                },
                {
                    "id": "gemini-weekly",
                    "window": "weekly",
                    "remaining_fraction": 0.583,
                },
            ],
        },
        {
            "name": "Claude and GPT models",
            "buckets": [
                {
                    "id": "3p-5h",
                    "window": "5h",
                    "remaining_fraction": 0.7,
                },
            ],
        },
        {
            "name": "Aurora models",
            "buckets": [
                {
                    "id": "aurora-5h",
                    "window": "5h",
                    "remaining_fraction": 0.9,
                },
            ],
        },
    ]
}


class PoolIdentityTests(unittest.TestCase):
    def test_windows_carry_the_canonical_pool_name(self) -> None:
        rows = gemini_usage_windows({"groups": _parse_usage(SAMPLE_PAYLOAD)})

        pools = {label: window["pool"] for label, window in rows}
        self.assertEqual(pools["Gemini 5h"], "Gemini")
        self.assertEqual(pools["Gemini 7d"], "Gemini")
        self.assertEqual(pools["C/C 5h"], "C/C")
        # Unknown groups name themselves by their full title, so the pool is
        # stable whatever the CLI reports next to it.
        self.assertEqual(pools["Aurora models 5h"], "Aurora models")

    def test_adapted_metrics_carry_the_pool(self) -> None:
        groups = [
            {"name": "Gemini Models", "buckets": SAMPLE_PAYLOAD["groups"][0]["buckets"]},
            {"name": "Claude and GPT models", "buckets": SAMPLE_PAYLOAD["groups"][1]["buckets"]},
        ]

        metrics = _adapt_gemini({"groups": _parse_usage({"groups": groups})})

        self.assertEqual(
            [(metric.label, metric.pool) for metric in metrics],
            # Windows sort 5h before 7d; within a window Gemini comes first.
            [("Gemini 5h", "Gemini"), ("C/C 5h", "C/C"), ("Gemini 7d", "Gemini")],
        )

    def test_metric_defaults_to_no_pool(self) -> None:
        self.assertEqual(Metric("Balance", "$1.00").pool, "")

    def test_status_json_repeats_the_pool_per_metric(self) -> None:
        groups = [
            {"name": "Gemini Models", "buckets": SAMPLE_PAYLOAD["groups"][0]["buckets"]},
        ]
        status = _status_json([type(
            "S", (), {
                "key": "gemini", "name": "Gemini", "mode": "usage", "plan": "",
                "user": "", "source": "", "state": "ok", "error": "",
                "workspace_id": "", "metrics": _adapt_gemini({"groups": _parse_usage({"groups": groups})}),
            },
        )()])

        payload = json.dumps(status["statuses"][0]["metrics"])
        self.assertIn('"pool": "Gemini"', payload)
        self.assertEqual(
            [metric["pool"] for metric in status["statuses"][0]["metrics"]],
            ["Gemini", "Gemini"],
        )



class UnknownGroupStabilityTests(unittest.TestCase):
    """A group's pool name must not depend on the current refresh (round 9)."""

    def test_unknown_group_names_are_stable_across_refreshes(self) -> None:
        def pools(names):
            payload = {"groups": [
                {"name": name,
                 "buckets": [{"window": "5h", "remaining_fraction": 0.5}]}
                for name in names
            ]}
            rows = gemini_usage_windows({"groups": _parse_usage(payload)})
            return {window["pool"] for _, window in rows}

        # One group alone, then with another sharing its first word, then the
        # other alone: each keeps its own identity the whole way.
        self.assertEqual(pools(["Premium Models"]), {"Premium Models"})
        self.assertEqual(pools(["Premium Models", "Premium Extended"]),
                         {"Premium Models", "Premium Extended"})
        self.assertEqual(pools(["Premium Extended"]), {"Premium Extended"})
        # The gauge labels follow the same stable names.
        from agent_quota import _adapt_gemini

        def labels(names):
            payload = {"groups": [
                {"name": name,
                 "buckets": [{"window": "5h", "remaining_fraction": 0.5}]}
                for name in names
            ]}
            return [metric.label for metric in
                    _adapt_gemini({"groups": _parse_usage(payload)})]

        self.assertEqual(labels(["Premium Models"]), ["Premium Models 5h"])
        self.assertEqual(labels(["Premium Extended"]), ["Premium Extended 5h"])

    def test_unknown_pool_name_depends_only_on_the_title(self) -> None:
        # The rule is pure: no other group of the refresh can change it.
        from providers.antigravity import _unknown_pool_name

        self.assertEqual(_unknown_pool_name("Premium Models"), "Premium Models")
        self.assertEqual(_unknown_pool_name("  Premium   Models "), "Premium Models")
        self.assertEqual(_unknown_pool_name(""), "Quota")

    def test_identical_titles_get_distinct_stable_pools(self) -> None:
        payload = {"groups": [
            {"name": "Premium", "buckets": [{"window": "5h", "remaining_fraction": 0.9}]},
            {"name": "Premium", "buckets": [{"window": "5h", "remaining_fraction": 0.8}]},
        ]}
        rows = gemini_usage_windows({"groups": _parse_usage(payload)})
        self.assertEqual(sorted(window["pool"] for _, window in rows),
                         ["Premium#1", "Premium#2"])


class GroupNameCollisionTests(unittest.TestCase):
    """Two source groups must never share one pool identity (brief P2-3)."""

    def test_unknown_groups_sharing_a_first_word_stay_separate(self) -> None:
        payload = {
            "groups": [
                {"name": "Premium Models",
                 "buckets": [{"window": "5h", "remaining_fraction": 0.9}]},
                {"name": "Premium Extended",
                 "buckets": [{"window": "5h", "remaining_fraction": 0.8}]},
            ]
        }

        rows = gemini_usage_windows({"groups": _parse_usage(payload)})

        self.assertEqual(
            sorted(window["pool"] for _, window in rows),
            ["Premium Extended", "Premium Models"],
        )
        self.assertEqual(
            sorted(label for label, _ in rows),
            ["Premium Extended 5h", "Premium Models 5h"],
        )

    def test_identical_group_titles_get_distinct_pools(self) -> None:
        payload = {
            "groups": [
                {"name": "Premium", "buckets": [{"window": "5h", "remaining_fraction": 0.9}]},
                {"name": "Premium", "buckets": [{"window": "5h", "remaining_fraction": 0.8}]},
            ]
        }

        rows = gemini_usage_windows({"groups": _parse_usage(payload)})

        self.assertEqual(
            sorted(window["pool"] for _, window in rows),
            ["Premium#1", "Premium#2"],
        )

    def test_generated_counters_skip_literal_group_names(self) -> None:
        payload = {
            "groups": [
                {"name": "Premium", "buckets": [{"window": "5h", "remaining_fraction": 0.9}]},
                {"name": "Premium", "buckets": [{"window": "5h", "remaining_fraction": 0.8}]},
                {"name": "Premium#1", "buckets": [{"window": "5h", "remaining_fraction": 0.7}]},
            ]
        }

        rows = gemini_usage_windows({"groups": _parse_usage(payload)})

        pools = [window["pool"] for _, window in rows]
        self.assertEqual(len(pools), len(set(pools)), pools)
        # The literal group keeps its own name; the duplicates move around it.
        self.assertIn("Premium#1", pools)
        self.assertEqual(sorted(pools), ["Premium#1", "Premium#2", "Premium#3"])

    def test_unknown_group_still_joins_a_known_pool(self) -> None:
        payload = {
            "groups": [
                {"name": "Gemini Research",
                 "buckets": [{"window": "5h", "remaining_fraction": 0.7}]},
                {"name": "Gemini Models",
                 "buckets": [{"window": "weekly", "remaining_fraction": 0.6}]},
            ]
        }

        rows = gemini_usage_windows({"groups": _parse_usage(payload)})

        self.assertEqual([window["pool"] for _, window in rows], ["Gemini", "Gemini"])


if __name__ == "__main__":
    unittest.main()
