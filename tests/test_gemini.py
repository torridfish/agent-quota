import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from rich.console import Console

import common
import gemini_accounts
from go_accounts import key_fingerprint

from agent_quota import (
    ProviderStatus,
    _WindowUsageLine,
    _adapt_gemini,
    _apply_provider_constraints,
    _build_providers,
    _classify,
    _plan_gemini,
    _status_json,
    _user_gemini,
    fetch_all,
    fetch_one,
    render_tables,
)
from providers import antigravity
from providers.antigravity import (
    _parse_usage,
    _short_group_name,
    _usage_data,
    _window_label,
    gemini_usage_windows,
    get_gemini_usage,
)
from tests.isolated_home import IsolatedHome


_HOME = IsolatedHome()
setUpModule = _HOME.start
tearDownModule = _HOME.stop


SAMPLE_PAYLOAD = {
    "groups": [
        {
            "name": "Gemini Models",
            "buckets": [
                {
                    "id": "gemini-weekly",
                    "name": "Weekly Limit Remaining",
                    "window": "weekly",
                    "reset_time": "2026-10-29T07:59:20Z",
                    "remaining_fraction": 0.583,
                },
                {
                    "id": "gemini-5h",
                    "name": "Five Hour Limit Remaining",
                    "window": "5h",
                    "reset_time": "2026-10-22T12:59:20Z",
                    "remaining_fraction": 0.853,
                },
            ],
        },
        {
            "name": "Claude and GPT models",
            "buckets": [
                {
                    "id": "3p-weekly",
                    "window": "weekly",
                    "reset_time": "2026-10-31T11:50:43Z",
                    "remaining_fraction": 0.886,
                }
            ],
        },
        {
            "name": "Gemini 4 Argon",
            "buckets": [
                {
                    "id": "gemini-argon-wtu-weekly",
                    "name": "Gemini 4 Argon Weekly Limit",
                    "window": "weekly",
                    "reset_time": "2026-10-29T08:46:43Z",
                    "remaining_fraction": 0.97735745,
                }
            ],
        },
    ]
}


class ParseUsageTests(unittest.TestCase):
    def test_groups_and_buckets_are_normalized(self) -> None:
        groups = _parse_usage(SAMPLE_PAYLOAD)

        self.assertEqual(
            [group["name"] for group in groups], ["Gemini Models", "Claude and GPT models"]
        )
        buckets = groups[0]["buckets"]
        self.assertEqual(len(buckets), 2)
        self.assertEqual(buckets[0]["bucket_id"], "gemini-weekly")
        self.assertEqual(buckets[0]["window"], "weekly")
        self.assertAlmostEqual(buckets[0]["usage_percent"], 41.7)
        self.assertAlmostEqual(buckets[1]["usage_percent"], 14.7)

    def test_argon_buckets_are_skipped_in_a_supported_group(self) -> None:
        payload = {
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {"id": "gemini-weekly", "remaining_fraction": 0.583},
                        {"id": "gemini-jargon-5h", "remaining_fraction": 0.5},
                        {"id": "gemini_ARGON_weekly", "remaining_fraction": 0.9},
                        {"name": "Argon Weekly Limit", "remaining_fraction": 0.8},
                        {"window": "ARGON.weekly", "remaining_fraction": 0.7},
                    ],
                },
            ],
        }

        groups = _parse_usage(payload)
        metrics = _adapt_gemini({"groups": groups})

        self.assertEqual(
            [bucket["bucket_id"] for bucket in groups[0]["buckets"]],
            ["gemini-weekly", "gemini-jargon-5h"],
        )
        self.assertEqual(
            [(metric.label, metric.value) for metric in metrics],
            [("Gemini 5h", "50%"), ("Gemini 7d", "58%")],
        )

    def test_missing_fraction_and_malformed_entries_are_skipped(self) -> None:
        payload = {
            "groups": [
                {"name": "X", "buckets": [{"id": "no-fraction"}]},
                "not-a-dict",
                {"name": "Y", "buckets": [{"remaining_fraction": 1}]},
                {"buckets": "not-a-list"},
            ]
        }
        groups = _parse_usage(payload)

        self.assertEqual([g["name"] for g in groups], ["X", "Y", "Quota"])
        self.assertEqual(groups[0]["buckets"], [])
        self.assertEqual(groups[1]["buckets"][0]["usage_percent"], 0.0)
        self.assertEqual(groups[2]["buckets"], [])

    def test_fraction_is_clamped_to_unit_interval(self) -> None:
        groups = _parse_usage(
            {"groups": [{"name": "G", "buckets": [{"remaining_fraction": 7.5}]}]}
        )
        self.assertEqual(groups[0]["buckets"][0]["usage_percent"], 0.0)


class WindowLabelTests(unittest.TestCase):
    def test_group_names_are_shortened(self) -> None:
        self.assertEqual(_short_group_name("Gemini Models"), "Gemini")
        self.assertEqual(_short_group_name("Claude and GPT models"), "C/C")
        self.assertEqual(_short_group_name("Something Else"), "Something")

    def test_window_label_from_window_and_bucket_id(self) -> None:
        self.assertEqual(_window_label({"window": "5h"}), "5h")
        self.assertEqual(_window_label({"window": "weekly"}), "7d")
        self.assertEqual(_window_label({"bucket_id": "gemini-5h"}), "5h")
        self.assertEqual(_window_label({"bucket_id": "gemini-weekly"}), "7d")
        self.assertEqual(_window_label({"window": "daily"}), "Daily")

    def test_windows_are_prefixed_with_group_label_and_ordered_5h_before_7d(self) -> None:
        labels = [label for label, _ in gemini_usage_windows({"groups": _parse_usage(SAMPLE_PAYLOAD)})]

        self.assertEqual(
            labels,
            ["Gemini 5h", "Gemini 7d", "C/C 7d"],
        )

    def test_full_window_order_is_gemini_then_cc_with_5h_before_7d(self) -> None:
        payload = {
            "groups": [
                SAMPLE_PAYLOAD["groups"][0],
                {
                    "name": "Claude and GPT models",
                    "buckets": [
                        {
                            "id": "3p-weekly",
                            "window": "weekly",
                            "reset_time": "2026-10-31T11:50:43Z",
                            "remaining_fraction": 0.886,
                        },
                        {
                            "id": "3p-5h",
                            "window": "5h",
                            "reset_time": "2026-10-22T12:59:20Z",
                            "remaining_fraction": 1.0,
                        },
                    ],
                },
                SAMPLE_PAYLOAD["groups"][2],
            ]
        }
        labels = [label for label, _ in gemini_usage_windows({"groups": _parse_usage(payload)})]

        self.assertEqual(
            labels,
            ["Gemini 5h", "C/C 5h", "Gemini 7d", "C/C 7d"],
        )

    def test_every_pool_renders_weekly_window_as_7d(self) -> None:
        labels = [label for label, _ in gemini_usage_windows({"groups": _parse_usage(SAMPLE_PAYLOAD)})]

        self.assertFalse(any("weekly" in label.lower() for label in labels))
        self.assertEqual(sum(label.endswith(" 7d") for label in labels), 2)

    def test_cached_argon_groups_and_buckets_do_not_emit_windows(self) -> None:
        usage = {
            "groups": [
                {
                    "name": "Gemini 4 aRgOn",
                    "buckets": [{"window": "weekly", "usage_percent": 2.3}],
                },
                {"name": "Claude and GPT models", "buckets": 1},
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {"bucket_id": "gemini-weekly", "usage_percent": 41.7},
                        {"bucket_id": "gemini-argon-weekly", "usage_percent": 2.3},
                        {"display_name": "ARGON Weekly Limit", "usage_percent": 2.3},
                        {"window": "Argon_weekly", "usage_percent": 2.3},
                    ],
                },
            ],
        }

        labels = [label for label, _ in gemini_usage_windows(usage)]

        self.assertEqual(labels, ["Gemini 7d"])


class AdapterTests(unittest.TestCase):
    def test_adapt_gemini_renders_remaining_and_marks_weekly_blocking(self) -> None:
        metrics = _adapt_gemini({"groups": _parse_usage(SAMPLE_PAYLOAD)})

        self.assertEqual(
            [m.label for m in metrics],
            ["Gemini 5h", "Gemini 7d", "C/C 7d"],
        )
        self.assertEqual([m.value for m in metrics], ["85%", "58%", "89%"])
        self.assertEqual([m.is_blocking_period for m in metrics], [False, True, True])
        # resetTime carries a trailing Z; format_eta handles the ISO form.
        self.assertNotEqual(metrics[0].reset, "—")

    def test_fetch_and_json_mute_only_pools_with_exhausted_weekly_windows(self) -> None:
        provider = _build_providers()["gemini"]
        for gemini_exhausted, cc_exhausted in (
            (False, False),
            (False, True),
            (True, False),
            (True, True),
        ):
            with self.subTest(gemini=gemini_exhausted, cc=cc_exhausted):
                # The source groups are in a different order from the gauges.
                # The weekly bucket IDs identify the week for both groups.
                groups = [
                    {
                        "name": name,
                        "buckets": [
                            {"window": "5h", "remaining_fraction": 0.85},
                            {
                                "id": f"{bucket_prefix}-weekly",
                                "remaining_fraction": 0 if exhausted else 0.25,
                            },
                        ],
                    }
                    for name, bucket_prefix, exhausted in (
                        ("Claude and GPT models", "3p", cc_exhausted),
                        ("Gemini Models", "gemini", gemini_exhausted),
                    )
                ]
                raw = {"groups": _parse_usage({"groups": groups})}
                with mock.patch.object(provider, "fetch", return_value=raw):
                    statuses = fetch_one("gemini", provider, None)

                self.assertEqual(statuses[0].state, "ok")
                metrics = _status_json(statuses)["statuses"][0]["metrics"]
                self.assertEqual(
                    {metric["label"]: metric["muted"] for metric in metrics},
                    {
                        "Gemini 5h": gemini_exhausted,
                        "C/C 5h": cc_exhausted,
                        "Gemini 7d": False,
                        "C/C 7d": False,
                    },
                )
                for metric in metrics:
                    self.assertNotIn("constraint_group", metric)

    def test_split_groups_use_the_same_pool_after_reordering(self) -> None:
        groups = [
            {"name": name, "buckets": [{"window": window, "usage_percent": used}]}
            for name, window, used in (
                ("Claude and GPT", "5h", 20),
                ("Gemini Models", "weekly", 25),
                ("Claude and GPT models", "weekly", 100),
                (" gemini ", "5h", 20),
            )
        ]
        console = Console(width=30, color_system="truecolor")
        for ordered_groups in (groups, list(reversed(groups))):
            with self.subTest(groups=ordered_groups):
                metrics = _apply_provider_constraints(
                    _adapt_gemini({"groups": ordered_groups})
                )
                self.assertEqual(
                    {metric.label: metric.muted for metric in metrics},
                    {
                        "Gemini 5h": False,
                        "C/C 5h": True,
                        "Gemini 7d": False,
                        "C/C 7d": False,
                    },
                )
                short_bars = {}
                for metric in metrics[:2]:
                    segments = console.render(_WindowUsageLine(metric, len(metric.label)))
                    short_bars[metric.label] = next(
                        segment.style.bgcolor.name
                        for segment in segments
                        if segment.style and segment.style.bgcolor
                    )
                self.assertEqual(short_bars, {"Gemini 5h": "green", "C/C 5h": "#6f8f78"})

    def test_exhausted_short_window_leaves_both_pools_unmuted(self) -> None:
        raw = {"groups": _parse_usage(SAMPLE_PAYLOAD)}
        raw["groups"][0]["buckets"][1]["usage_percent"] = 100
        raw["groups"][1]["buckets"].append({"window": "5h", "usage_percent": 20})

        metrics = _apply_provider_constraints(_adapt_gemini(raw))

        self.assertEqual(len(metrics), 4)
        self.assertEqual(metrics[0].pct, 0)
        self.assertFalse(any(metric.muted for metric in metrics))

    def test_unrecognized_group_with_a_matching_label_stays_separate(self) -> None:
        raw = {
            "groups": [
                {
                    "name": "Gemini Research",
                    "buckets": [{"window": "5h", "usage_percent": 30}],
                },
                {
                    "name": "Gemini Models",
                    "buckets": [{"window": "weekly", "usage_percent": 100}],
                },
            ]
        }

        metrics = _apply_provider_constraints(_adapt_gemini(raw))

        self.assertEqual([metric.label for metric in metrics], ["Gemini 5h", "Gemini 7d"])
        self.assertFalse(any(metric.muted for metric in metrics))

    def test_empty_payload_yields_no_metrics(self) -> None:
        self.assertEqual(_adapt_gemini({}), [])

    def test_plan_is_shown_as_the_user_wrote_it(self) -> None:
        self.assertEqual(_plan_gemini({"identity": {"plan": "Google AI Pro"}}), "Google AI Pro")
        self.assertEqual(_plan_gemini({"identity": {"plan": ""}}), "")
        self.assertEqual(_plan_gemini({}), "")

    def test_user_is_empty_when_not_configured(self) -> None:
        self.assertEqual(_user_gemini({"identity": {"email": "a@b.c"}}), "a@b.c")
        self.assertEqual(_user_gemini({}), "")

    def test_provider_is_registered_in_usage_mode(self) -> None:
        providers = _build_providers()

        self.assertIn("gemini", providers)
        self.assertEqual(providers["gemini"].mode, "usage")
        self.assertEqual(providers["gemini"].name, "Gemini")




def _cli_result(data: dict | None = None, **overrides: object) -> dict:
    """A result shaped like the output of ``agy -p /usage --output-format json``."""
    result = {
        "conversation_id": "",
        "status": "SUCCESS",
        "response": "",
        "num_turns": 0,
        "usage": {"total_tokens": 0},
        "command": {"name": "usage", "data": data if data is not None else SAMPLE_PAYLOAD},
    }
    result.update(overrides)
    return result


class ResetTimeTests(unittest.TestCase):
    def test_missing_and_epoch_reset_times_become_empty(self) -> None:
        groups = _parse_usage(
            {
                "groups": [
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1},
                            {
                                "id": "3p-5h",
                                "window": "5h",
                                "remaining_fraction": 1,
                                "reset_time": "1970-01-01T00:00:00Z",
                            },
                        ],
                    }
                ]
            }
        )

        self.assertEqual([b["reset_at"] for b in groups[0]["buckets"]], ["", ""])
        metrics = _adapt_gemini({"groups": groups})
        self.assertEqual([m.reset for m in metrics], ["—", "—"])


class UsageDataTests(unittest.TestCase):
    def test_returns_command_data(self) -> None:
        self.assertIs(_usage_data(_cli_result()), _cli_result()["command"]["data"])

    def test_long_error_before_not_signed_in_still_says_signed_out(self) -> None:
        # The check runs before the text is shortened for the popup.
        result = _cli_result(status="ERROR", error="X" * 350 + " Error: not signed in")
        with self.assertRaisesRegex(RuntimeError, "agy is not signed in"):
            _usage_data(result)

    def test_failed_status_is_reported(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "agy is not signed in"):
            _usage_data(_cli_result(status="ERROR", response="not signed in"))
        with self.assertRaisesRegex(RuntimeError, "status 'ERROR': boom"):
            _usage_data(_cli_result(status="ERROR", response="", error="boom"))

    def test_other_command_is_rejected(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "did not run the /usage command"):
            _usage_data(_cli_result(command={"name": "credits", "data": {}}))
        with self.assertRaisesRegex(RuntimeError, "did not run the /usage command"):
            _usage_data(_cli_result(command=None))

    def test_turn_count_must_be_an_explicit_zero(self) -> None:
        for turns in (1, None, "0", 0.0, False):
            with self.subTest(turns=turns):
                with self.assertRaisesRegex(RuntimeError, "model turns, not 0"):
                    _usage_data(_cli_result(num_turns=turns))
        missing = _cli_result()
        del missing["num_turns"]
        with self.assertRaisesRegex(RuntimeError, "model turns, not 0"):
            _usage_data(missing)

    def test_token_use_is_rejected_even_with_zero_turns(self) -> None:
        for usage in ({"total_tokens": 5}, {"total_tokens": 0, "input_tokens": 1}):
            with self.subTest(usage=usage):
                with self.assertRaisesRegex(RuntimeError, "reported token use"):
                    _usage_data(_cli_result(usage=usage))
        with self.assertRaisesRegex(RuntimeError, "malformed usage"):
            _usage_data(_cli_result(usage=[1]))

    def test_missing_usage_or_non_numeric_fields_are_accepted(self) -> None:
        no_usage = _cli_result()
        del no_usage["usage"]
        self.assertIn("groups", _usage_data(no_usage))
        self.assertIn("groups", _usage_data(_cli_result(usage={"total_tokens": 0, "note": "x"})))

    def test_missing_data_is_rejected(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "no quota data"):
            _usage_data(_cli_result(command={"name": "usage"}))


def _kill_quietly(pid: int) -> None:
    try:
        os.kill(pid, 9)
    except OSError:
        pass


class ClassifyTests(unittest.TestCase):
    def test_signed_out_is_an_auth_error(self) -> None:
        self.assertEqual(_classify(RuntimeError(antigravity._SIGNED_OUT_MESSAGE)), "auth_err")

    def test_token_use_safety_check_is_not_an_auth_error(self) -> None:
        with self.assertRaises(RuntimeError) as caught:
            _usage_data(_cli_result(usage={"total_tokens": 5}))
        self.assertEqual(_classify(caught.exception), "net_err")


class BadFractionTests(unittest.TestCase):
    def test_non_finite_bool_and_huge_fractions_are_skipped(self) -> None:
        for fraction in (float("nan"), "nan", float("inf"), True, False, 10**400):
            with self.subTest(fraction=fraction):
                groups = _parse_usage({"groups": [{
                    "name": "Gemini Models",
                    "buckets": [{"id": "g", "window": "5h", "remaining_fraction": fraction}],
                }]})
                self.assertEqual(groups[0]["buckets"] if groups else [], [])


class RunAgyTests(unittest.TestCase):
    """Run small shell scripts in place of agy, so the real process code runs."""

    def setUp(self) -> None:
        antigravity._agy_binary.cache_clear()
        self.addCleanup(antigravity._agy_binary.cache_clear)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def fake_agy(self, body: str, stdout: str = "", status: str = "exit 0\n") -> mock._patch:
        """Return a patch that makes a script the agy binary.

        `status` runs for `agy login --status`, `body` for the usage command.
        Each run appends its arguments to calls.txt.
        """
        out = self.dir / "stdout.txt"
        out.write_text(stdout, encoding="utf-8")
        calls = self.dir / "calls.txt"
        script = self.dir / "agy"
        script.write_text(
            "#!/bin/sh\n"
            f'echo "$*" >> "{calls}"\n'
            f'OUT="{out}"\n'
            'if [ "$1" = login ]; then\n'
            + status
            + "fi\n"
            + body,
            encoding="utf-8",
        )
        script.chmod(0o755)
        return mock.patch.object(antigravity, "_agy_binary", return_value=str(script))

    def calls(self) -> list[str]:
        path = self.dir / "calls.txt"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def test_runs_the_usage_slash_command_in_print_mode(self) -> None:
        with self.fake_agy('cat "$OUT"\n', json.dumps(_cli_result())):
            usage = antigravity._fetch_gemini_usage_uncached()

        self.assertEqual(
            self.calls(), ["login --status", "-p /usage --output-format json"]
        )
        self.assertEqual(
            [group["name"] for group in usage["groups"]],
            ["Gemini Models", "Claude and GPT models"],
        )
        self.assertNotIn("identity", usage)

    def test_stdin_is_closed(self) -> None:
        # agy asks for a pasted login code on stdin; it must get EOF, not wait.
        body = 'if read line; then exit 3; fi\ncat "$OUT"\n'
        with self.fake_agy(body, json.dumps(_cli_result())):
            self.assertEqual(antigravity._run_agy_usage()["status"], "SUCCESS")

    def test_signed_out_agy_is_stopped_at_the_login_prompt(self) -> None:
        # The text that agy 1.5.25 writes when it is signed out, then a wait.
        body = (
            'echo "Authentication required. Please visit the URL to log in:" >&2\n'
            'echo "  https://accounts.google.com/o/oauth2/auth?x=y" >&2\n'
            "sleep 30\n"
        )
        started = time.monotonic()
        with self.fake_agy(body):
            with self.assertRaisesRegex(RuntimeError, "agy is not signed in"):
                antigravity._run_agy_usage()
        self.assertLess(time.monotonic() - started, 10)

    def test_signed_out_status_skips_the_usage_command(self) -> None:
        # What agy 1.5.25 prints for "agy login --status" when signed out.
        status = "echo \"Error: not signed in; run 'agy login' to sign in\" >&2\nexit 1\n"
        with self.fake_agy('echo "usage ran" >&2\nexit 9\n', status=status):
            with self.assertRaisesRegex(RuntimeError, "agy is not signed in"):
                antigravity._run_agy_usage()
        self.assertEqual(self.calls(), ["login --status"])

    def test_unknown_status_skips_the_usage_command(self) -> None:
        # Only a confirmed sign-in runs /usage: any other run can open a
        # browser login on every refresh.
        for status in (
            'echo "Error: unknown subcommand: login" >&2\nexit 1\n',
            'echo "something else" >&2\nexit 1\n',
            "exit 2\n",
        ):
            with self.subTest(status=status):
                (self.dir / "calls.txt").unlink(missing_ok=True)
                with self.fake_agy('cat "$OUT"\n', json.dumps(_cli_result()), status=status):
                    with self.assertRaisesRegex(RuntimeError, "Could not check the agy sign-in"):
                        antigravity._run_agy_usage()
                self.assertEqual(self.calls(), ["login --status"])

    def test_not_signed_in_with_another_exit_code_is_signed_out(self) -> None:
        status = 'echo "Error: not signed in" >&2\nexit 2\n'
        with self.fake_agy('cat "$OUT"\n', json.dumps(_cli_result()), status=status):
            with self.assertRaisesRegex(RuntimeError, "agy is not signed in"):
                antigravity._run_agy_usage()
        self.assertEqual(self.calls(), ["login --status"])

    def test_status_timeout_stops_it_and_skips_the_usage_command(self) -> None:
        pid_file = self.dir / "status-child.pid"
        status = f'sleep 30 &\necho $! > "{pid_file}"\nwait\n'
        started = time.monotonic()
        with self.fake_agy('cat "$OUT"\n', json.dumps(_cli_result()), status=status), \
                mock.patch.object(antigravity, "STATUS_TIMEOUT", 0.5):
            with self.assertRaisesRegex(RuntimeError, "login --status` did not finish in 0.5 s"):
                antigravity._run_agy_usage()
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(self.calls(), ["login --status"])
        # The status check runs in its own process group, which is stopped.
        child = int(pid_file.read_text())
        time.sleep(0.2)
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)

    def test_status_check_and_usage_share_one_deadline(self) -> None:
        status = "sleep 1\nexit 0\n"
        started = time.monotonic()
        with self.fake_agy("sleep 30\n", status=status), \
                mock.patch.object(antigravity, "AGY_TIMEOUT", 2):
            with self.assertRaisesRegex(RuntimeError, "did not finish in 2 s"):
                antigravity._run_agy_usage()
        self.assertLess(time.monotonic() - started, 3.5)

    def detached_child(self, name: str) -> tuple[str, Path]:
        """Shell lines that start a detached child holding stdout and stderr."""
        pid_file = self.dir / f"{name}.pid"

        def cleanup() -> None:
            try:
                os.kill(int(pid_file.read_text()), 9)
            except (OSError, ValueError):
                pass

        self.addCleanup(cleanup)
        return f'setsid sh -c \'echo $$ > "{pid_file}"; exec sleep 30\' &\nsleep 0.2\n', pid_file

    def test_detached_child_holding_the_pipes_does_not_block_a_success(self) -> None:
        start, pid_file = self.detached_child("success")
        started = time.monotonic()
        with self.fake_agy(start + 'cat "$OUT"\n', json.dumps(_cli_result())):
            self.assertEqual(antigravity._run_agy_usage()["status"], "SUCCESS")
        self.assertLess(time.monotonic() - started, 5)
        self.assertTrue(pid_file.exists())

    def test_detached_child_holding_the_pipes_does_not_block_the_login_stop(self) -> None:
        start, _ = self.detached_child("prompt")
        body = start + 'echo "Authentication required." >&2\nsleep 30\n'
        started = time.monotonic()
        with self.fake_agy(body):
            with self.assertRaisesRegex(RuntimeError, "agy is not signed in"):
                antigravity._run_agy_usage()
        self.assertLess(time.monotonic() - started, 5)

    def test_invalid_utf8_on_stderr_keeps_the_login_guard(self) -> None:
        body = "printf 'bad \\377 byte\\nAuthentication required\\n' >&2\nsleep 30\n"
        started = time.monotonic()
        with self.fake_agy(body):
            with self.assertRaisesRegex(RuntimeError, "agy is not signed in"):
                antigravity._run_agy_usage()
        self.assertLess(time.monotonic() - started, 5)

    def test_invalid_utf8_in_an_error_is_replaced(self) -> None:
        with self.fake_agy("printf 'broke \\377\\n' >&2\nexit 1\n"):
            with self.assertRaisesRegex(RuntimeError, "exit code 1: broke \ufffd"):
                antigravity._run_agy_usage()

    def test_interrupt_stops_the_process(self) -> None:
        pid_file = self.dir / "interrupted.pid"
        body = f'sleep 30 &\necho $! > "{pid_file}"\nwait\n'
        def interrupted(proc, deadline):
            # Let the script start its child, then act like Ctrl+C.
            while not pid_file.exists() or not pid_file.read_text().strip():
                time.sleep(0.02)
            raise KeyboardInterrupt

        started = time.monotonic()
        with self.fake_agy(body), mock.patch.object(antigravity, "_watch", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                antigravity._run(antigravity._agy_binary(), antigravity.USAGE_COMMAND, 25)
        self.assertLess(time.monotonic() - started, 5)
        child = int(pid_file.read_text())
        time.sleep(0.2)
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)

    def test_no_time_left_does_not_start_agy(self) -> None:
        with mock.patch.object(antigravity.subprocess, "Popen") as popen:
            for timeout in (0, -1):
                with self.subTest(timeout=timeout):
                    with self.assertRaises(antigravity._AgyTimeout):
                        antigravity._run("agy", antigravity.USAGE_COMMAND, timeout)
        popen.assert_not_called()

    def test_long_stderr_before_not_signed_in_still_says_signed_out(self) -> None:
        body = "printf '%0350d' 0 >&2\necho ' Error: not signed in' >&2\nexit 1\n"
        with self.fake_agy(body):
            with self.assertRaisesRegex(RuntimeError, "agy is not signed in"):
                antigravity._run_agy_usage()

    def test_login_prompt_stop_reaches_children_after_agy_exits(self) -> None:
        # agy prints the prompt and exits at once; its child in the same
        # process group must still be stopped.
        pid_file = self.dir / "group-child.pid"
        body = (
            f'sleep 30 &\necho $! > "{pid_file}"\n'
            'echo "Authentication required." >&2\nexit 1\n'
        )
        with self.fake_agy(body):
            with self.assertRaisesRegex(RuntimeError, "agy is not signed in"):
                antigravity._run_agy_usage()
        child = int(pid_file.read_text())
        self.addCleanup(lambda: _kill_quietly(child))
        time.sleep(0.2)
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)

    def test_signed_out_success_exit_with_an_auth_error_says_signed_out(self) -> None:
        result = _cli_result(status="ERROR", error="authentication failed or timed out")
        with self.fake_agy('cat "$OUT"\n', json.dumps(result)):
            with self.assertRaisesRegex(RuntimeError, "agy is not signed in"):
                antigravity._fetch_gemini_usage_uncached()

    def test_json_auth_error_with_exit_code_1_says_signed_out(self) -> None:
        # What agy 1.5.25 prints after its 60 s login wait ends.
        result = {
            "status": "ERROR",
            "response": "",
            "error": "authentication failed or timed out",
            "num_turns": 0,
        }
        with self.fake_agy('cat "$OUT"\nexit 1\n', json.dumps(result)):
            with self.assertRaisesRegex(RuntimeError, "agy is not signed in"):
                antigravity._run_agy_usage()

    def test_non_zero_exit_rejects_a_success_payload(self) -> None:
        with self.fake_agy('cat "$OUT"\necho "late failure" >&2\nexit 2\n', json.dumps(_cli_result())):
            with self.assertRaisesRegex(RuntimeError, "exit code 2"):
                antigravity._run_agy_usage()

    def test_non_zero_exit_reports_stderr(self) -> None:
        with self.fake_agy('echo "something broke" >&2\nexit 1\n'):
            with self.assertRaisesRegex(RuntimeError, "exit code 1: something broke"):
                antigravity._run_agy_usage()

    def test_non_json_output_is_reported(self) -> None:
        with self.fake_agy('echo "hello"\n'):
            with self.assertRaisesRegex(RuntimeError, "did not return JSON \\(hello\\)"):
                antigravity._run_agy_usage()

    def test_timeout_stops_the_process(self) -> None:
        pid_file = self.dir / "child.pid"
        body = f'sleep 30 &\necho $! > "{pid_file}"\nwait\n'
        with self.fake_agy(body), mock.patch.object(antigravity, "AGY_TIMEOUT", 1):
            with self.assertRaisesRegex(RuntimeError, "did not finish in 1 s"):
                antigravity._run_agy_usage()
        # The child that the script started is stopped with it.
        child = int(pid_file.read_text())
        time.sleep(0.2)
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)

    def test_missing_cli_is_reported(self) -> None:
        with mock.patch.object(antigravity, "_agy_binary", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "agy\\) not found"):
                antigravity._run_agy_usage()

    def test_os_error_is_reported(self) -> None:
        with mock.patch.object(antigravity, "_agy_binary", return_value=str(self.dir / "missing")):
            with self.assertRaisesRegex(RuntimeError, "Could not run agy"):
                antigravity._run_agy_usage()

    def test_binary_lookup_falls_back_when_path_omits_it(self) -> None:
        fake = self.dir / "agy-binary"
        fake.write_text("")
        fake.chmod(0o755)
        with mock.patch.object(antigravity.shutil, "which", return_value=None), mock.patch.object(
            antigravity, "_AGY_BIN_CANDIDATES", (self.dir / "missing", fake)
        ):
            self.assertEqual(antigravity._agy_binary(), str(fake))

    def test_binary_lookup_skips_a_file_that_cannot_run(self) -> None:
        blocked = self.dir / "blocked-agy"
        blocked.write_text("")
        blocked.chmod(0o644)
        usable = self.dir / "usable-agy"
        usable.write_text("")
        usable.chmod(0o755)
        with mock.patch.object(antigravity.shutil, "which", return_value=None), mock.patch.object(
            antigravity, "_AGY_BIN_CANDIDATES", (blocked, usable)
        ):
            self.assertEqual(antigravity._agy_binary(), str(usable))

    def test_result_without_usable_buckets_is_an_error(self) -> None:
        for data in (
            {"groups": []},
            {"groups": [{"name": "Gemini Models"}]},
            {"groups": [{"name": "Gemini Models", "buckets": [{"id": "x", "remaining_fraction": "bad"}]}]},
        ):
            with self.subTest(data=data):
                with mock.patch.object(antigravity, "_run_agy_usage", return_value=_cli_result(data)):
                    with self.assertRaisesRegex(RuntimeError, "no usable quota buckets"):
                        antigravity._fetch_gemini_usage_uncached()

    def test_timeout_is_below_the_provider_deadline(self) -> None:
        from agent_quota import PROVIDER_FETCH_TIMEOUT

        self.assertLess(antigravity.AGY_TIMEOUT, PROVIDER_FETCH_TIMEOUT)


class GeminiConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def test_missing_file_yields_no_labels(self) -> None:
        config = antigravity.load_gemini_config(self.dir / "missing.conf")

        self.assertEqual(config, {"GEMINI_PLAN": None, "GEMINI_USER": None})

    def test_values_are_read_and_old_keys_are_ignored(self) -> None:
        path = self.dir / "gemini.conf"
        path.write_text(
            "# comment\n"
            "GEMINI_CLIENT_ID=old-client-id\n"
            "GEMINI_CLIENT_SECRET=old-secret\n"
            "GEMINI_PLAN = Google AI Pro  \n"
            "GEMINI_USER=me@example.com\n"
            "GEMINI_PLAN_TYPO=x\n",
            encoding="utf-8",
        )

        self.assertEqual(
            antigravity.load_gemini_config(path),
            {"GEMINI_PLAN": "Google AI Pro", "GEMINI_USER": "me@example.com"},
        )

    def test_blank_and_malformed_entries_stay_missing(self) -> None:
        path = self.dir / "gemini.conf"
        path.write_text("GEMINI_PLAN=\nGEMINI_USER   # no '=' separator\n", encoding="utf-8")

        self.assertEqual(
            antigravity.load_gemini_config(path),
            {"GEMINI_PLAN": None, "GEMINI_USER": None},
        )

    def test_invalid_utf8_is_treated_as_missing(self) -> None:
        path = self.dir / "gemini.conf"
        path.write_bytes(b"# old \xff comment\nGEMINI_PLAN=Pro\n")

        self.assertEqual(
            antigravity.load_gemini_config(path),
            {"GEMINI_PLAN": None, "GEMINI_USER": None},
        )

    def test_unreadable_path_is_treated_as_missing(self) -> None:
        self.assertEqual(
            antigravity.load_gemini_config(self.dir),
            {"GEMINI_PLAN": None, "GEMINI_USER": None},
        )


class GetUsageTests(unittest.TestCase):
    def test_labels_are_read_after_the_cache_and_browsers_are_ignored(self) -> None:
        cached_usage = {
            "groups": [],
            # An entry that an older version cached still carries its identity.
            "identity": {"plan": "pro", "email": "old@example.com", "source": "agy oauth"},
        }
        with mock.patch.object(antigravity, "CONFIG_PATH", Path(os.devnull)), mock.patch.object(
            antigravity, "get_cached_or_fetch", return_value=cached_usage
        ) as cached, mock.patch.object(
            antigravity,
            "load_gemini_config",
            return_value={"GEMINI_PLAN": "Pro", "GEMINI_USER": None},
        ):
            usage = get_gemini_usage(["firefox"])

        cached.assert_called_once_with(
            "gemini", antigravity._fetch_gemini_usage_uncached, ttl=antigravity.CACHE_TTL
        )
        self.assertEqual(usage["identity"], {"plan": "Pro", "email": "", "source": "agy cli"})
        self.assertEqual(cached_usage["identity"]["plan"], "pro")

    def test_fetch_one_shows_the_configured_labels(self) -> None:
        provider = _build_providers()["gemini"]
        raw = {
            "groups": _parse_usage(SAMPLE_PAYLOAD),
            "identity": {"plan": "Pro", "email": "me@example.com", "source": "agy cli"},
        }
        with mock.patch.object(provider, "fetch", return_value=raw):
            status = fetch_one("gemini", provider, None)[0]

        self.assertEqual((status.plan, status.user, status.source), ("Pro", "me@example.com", "agy cli"))


class PostRecorder:
    """Thread-safe HTTP stub without MagicMock's serialising call lock."""

    def __init__(self, handler):
        self.side_effect = handler
        self.call_args_list = []
        self._lock = threading.Lock()

    def __call__(self, url, **kwargs):
        with self._lock:
            self.call_args_list.append(mock.call(url, **kwargs))
            handler = self.side_effect
        return handler(url, **kwargs)

    @property
    def call_count(self):
        return len(self.call_args_list)

    def reset_mock(self):
        self.call_args_list.clear()

    def assert_not_called(self):
        assert not self.call_args_list


class SavedGeminiUsageTests(unittest.TestCase):
    client = "GEMINI_CLIENT_ID=client-id\nGEMINI_CLIENT_SECRET=client-secret\n"
    work = "GEMINI_REFRESH_TOKEN_1=refresh-work\nGEMINI_TITLE_1=Work (EU)\n"
    home = "GEMINI_REFRESH_TOKEN_2=refresh-home\n"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cache = Path(temp.name) / "cache"
        self.path = Path(temp.name) / "gemini.conf"
        self.path.write_text(self.client + self.work + self.home)
        self.enterContext(mock.patch.object(antigravity, "CONFIG_PATH", self.path))
        self.enterContext(mock.patch.object(common, "CACHE_DIR", self.cache))
        self.enterContext(mock.patch.object(antigravity, "CACHE_TTL", 120))
        self.project = Path(temp.name) / "default_project_id.txt"
        self.enterContext(mock.patch.object(antigravity, "PROJECT_ID_PATH", self.project, create=True))
        self.enterContext(mock.patch.object(antigravity, "_agy_version", return_value="1.5.25", create=True))
        self.enterContext(mock.patch.object(antigravity, "_agy_binary_credentials", return_value=[], create=True))
        self.agy = self.enterContext(mock.patch.object(antigravity, "_run_agy_usage", return_value=_cli_result()))
        self.post = PostRecorder(self.respond)
        self.enterContext(mock.patch("curl_cffi.requests.post", new=self.post))
        self.provider = _build_providers()["gemini"]

    @staticmethod
    def response(payload, status=200):
        class Response:
            status_code = status
            content = json.dumps(payload).encode()

            def iter_content(self, chunk_size=65536):
                for offset in range(0, len(self.content), chunk_size):
                    yield self.content[offset:offset + chunk_size]

            def close(self):
                pass

            def json(self):
                return payload

        return Response()

    def respond(self, url, **kwargs):
        body = kwargs.get("json") or kwargs.get("data") or {}
        if url == "https://oauth2.googleapis.com/token":
            token = body["refresh_token"]
            return self.response({"access_token": token.replace("refresh", "access"), "expires_in": 3600})
        owner = kwargs["headers"]["Authorization"].split("-")[-1]
        if url.endswith(":loadCodeAssist"):
            return self.response({"cloudaicompanionProject": owner})
        if url.endswith(":retrieveUserQuotaSummary") and kwargs["json"] == {"project": owner}:
            return self.response({"groups": [{"displayName": "Gemini Models", "buckets": [{
                "bucketId": "gemini-5h", "remainingFraction": 0.25 if owner == "work" else 0.8,
                "resetTime": "1970-01-01T00:00:00Z",
            }]}]})
        raise AssertionError("Unexpected quota request")

    def cards(self):
        return _status_json(fetch_one("gemini", self.provider, None))["statuses"]

    def test_saved_accounts_use_independent_credentials_and_keep_titles_on_cache_hits(self):
        cards = self.cards()
        self.agy.assert_not_called()
        self.assertEqual([c["plan"] for c in cards], ["Work (EU)", "Gemini"])
        self.assertEqual([c["metrics"][0]["remaining"] for c in cards], [25, 80])
        for card, owner in zip(cards, ("work", "home")):
            fingerprint = key_fingerprint(f"refresh-{owner}")
            self.assertEqual(card["key"], "gemini")
            self.assertTrue(card["account"])
            self.assertEqual(card["workspace_id"], fingerprint)
            self.assertEqual(card["key_fingerprint"], fingerprint)
            self.assertEqual(card["identity"]["account_title"], card["plan"])
            self.assertEqual(card["source"], "oauth")
            self.assertEqual(card["freshness"]["file"], "gemini-accounts.json")
            self.assertEqual(card["metrics"][0]["pool"], "Gemini")
            token_file = self.cache / f"gemini-token-{fingerprint}.json"
            self.assertEqual(token_file.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(token_file.read_text())["access_token"], f"access-{owner}")
            self.assertNotIn("refresh-", token_file.read_text())
        for call in self.post.call_args_list:
            self.assertFalse(call.kwargs["allow_redirects"])
            self.assertGreaterEqual(call.kwargs["timeout"], 0.001)
            if "data" in call.kwargs:
                self.assertEqual(call.kwargs["data"]["client_secret"], "client-secret")
                self.assertEqual(call.kwargs["data"]["client_id"], "client-id")
                self.assertEqual(call.kwargs["data"]["grant_type"], "refresh_token")
        self.path.write_text(self.client + self.work.replace("Work (EU)", "LAB (US)") + self.home)
        self.post.reset_mock()
        renamed = self.cards()
        self.assertEqual(renamed[0]["plan"], "LAB (US)")
        self.assertEqual(renamed[0]["workspace_id"], cards[0]["workspace_id"])
        self.assertFalse(any("data" in call.kwargs for call in self.post.call_args_list))
        self.path.write_text("GEMINI_PLAN=Pro\n")
        fallback, = self.cards()
        self.assertEqual((fallback["key"], fallback["workspace_id"], fallback["plan"]), ("gemini", "", "Pro"))
        self.assertFalse(fallback["account"])
        self.assertEqual(self.agy.call_count, 1)
        self.assertEqual(list(self.cache.glob("gemini-token-*.json")), [])

    def test_cache_rejects_replaced_accounts_and_expired_access_tokens(self):
        self.cards()
        path = self.cache / f"gemini-token-{key_fingerprint('refresh-home')}.json"
        cached = json.loads(path.read_text())
        cached["expires_at"] = time.time() + 1
        path.write_text(json.dumps(cached))
        self.path.write_text(self.client + self.work.replace("refresh-work", "refresh-new") + self.home)
        self.post.reset_mock()
        self.assertEqual(self.cards()[0]["workspace_id"], key_fingerprint("refresh-new"))
        self.assertCountEqual([
            (call.kwargs.get("json") or call.kwargs.get("data"))["refresh_token"]
            for call in self.post.call_args_list
            if call.kwargs.get("json", {}).get("grant_type") == "refresh_token"
        ], ["refresh-new", "refresh-home"])

    def test_oauth_request_shape_host_fallback_user_agent_and_gemini_backfill(self):
        self.path.write_text(self.client + "GEMINI_REFRESH_TOKEN_1=refresh-work\nGEMINI_TITLE_1=Work\n")
        daily = "https://daily-cloudcode-pa.googleapis.com"
        prod = "https://cloudcode-pa.googleapis.com"

        def reply(url, **kwargs):
            if url == "https://oauth2.googleapis.com/token":
                self.assertEqual(kwargs["json"], {
                    "client_id": "client-id", "client_secret": "client-secret",
                    "refresh_token": "refresh-work", "grant_type": "refresh_token",
                })
                self.assertEqual(kwargs["impersonate"], "chrome")
                self.assertNotIn("data", kwargs)
                return self.response({"access_token": "access-work", "expires_in": 3600})
            self.assertEqual(kwargs["impersonate"], "chrome")
            if url.startswith(daily):
                raise OSError("daily unavailable")
            self.assertTrue(url.startswith(prod), url)
            if url.endswith("/v1internal:loadCodeAssist"):
                return self.response({"cloudaicompanionProject": "project-shape"})
            if url.endswith("/v1internal:retrieveUserQuotaSummary"):
                self.assertEqual(kwargs["json"], {"project": "project-shape"})
                return self.response({"groups": [{
                    "displayName": "Claude and GPT models",
                    "buckets": [{"bucketId": "c-5h", "remainingFraction": 0.8}],
                }]})
            if url.endswith("/v1internal:fetchAvailableModels"):
                self.assertEqual(kwargs["json"], {"project": "project-shape"})
                return self.response({"models": {"gemini-pro": {"quotaInfo": {
                    "remainingFraction": 0.4, "resetTime": "2026-12-20T00:00:00Z",
                }}}})
            raise AssertionError(url)

        self.post.side_effect = reply
        card, = self.cards()
        self.assertEqual(card["state"], "ok")
        self.assertEqual({m["label"]: m["remaining"] for m in card["metrics"]}, {
            "Gemini 5h": 40, "C/C 5h": 80,
        })
        calls = self.post.call_args_list
        self.assertEqual([c.args[0] for c in calls if "cloudcode" in c.args[0]], [
            daily + "/v1internal:loadCodeAssist",
            prod + "/v1internal:loadCodeAssist",
            daily + "/v1internal:retrieveUserQuotaSummary",
            prod + "/v1internal:retrieveUserQuotaSummary",
            daily + "/v1internal:fetchAvailableModels",
            prod + "/v1internal:fetchAvailableModels",
        ])
        cloud_calls = [call for call in calls if "cloudcode" in call.args[0]]
        user_agent = cloud_calls[0].kwargs["headers"]["User-Agent"]
        for call in cloud_calls:
            self.assertEqual(call.kwargs["headers"]["User-Agent"], user_agent)
            self.assertEqual(call.kwargs["headers"]["Authorization"], "Bearer access-work")
        self.assertTrue(user_agent.startswith("antigravity/cli/1.5.25 (aidev_client; os_type="))
        self.assertIn("auth_method=consumer)", user_agent)

    def test_binary_client_credentials_and_cli_project_fallback(self):
        self.path.write_text("GEMINI_REFRESH_TOKEN_1=refresh-work\n")
        self.project.write_text("cli-project\n")
        with mock.patch.object(
            antigravity, "_agy_binary_credentials", create=True,
            return_value=[("binary-client-id", "GOCSPX-binary-secret")],
        ):
            def reply(url, **kwargs):
                if url == "https://oauth2.googleapis.com/token":
                    self.assertEqual(kwargs["json"]["client_id"], "binary-client-id")
                    self.assertEqual(kwargs["json"]["client_secret"], "GOCSPX-binary-secret")
                    return self.response({"access_token": "access-work", "expires_in": 3600})
                if url.endswith(":loadCodeAssist"):
                    return self.response({})
                if url.endswith(":retrieveUserQuotaSummary"):
                    self.assertEqual(kwargs["json"], {"project": "cli-project"})
                    return self.response({"groups": [{
                        "displayName": "Claude and GPT models",
                        "buckets": [{"bucketId": "c-5h", "remainingFraction": 0.8}],
                    }]})
                if url.endswith(":fetchAvailableModels"):
                    return self.response({"models": {}})
                raise AssertionError(url)
            self.post.side_effect = reply
            card, = self.cards()
        self.assertEqual(card["state"], "ok")
        self.assertEqual(card["metrics"][0]["remaining"], 80)

    def test_rotated_refresh_token_is_persisted_and_keeps_card_identity(self):
        original_fingerprint = key_fingerprint("refresh-work")
        self.path.write_text(
            "# keep\n" + self.client + "GEMINI_REFRESH_TOKEN_1=refresh-work\nGEMINI_TITLE_1=Work (EU)\n"
        )
        token_requests = []

        def reply(url, **kwargs):
            body = kwargs.get("json") or kwargs.get("data") or {}
            if url == "https://oauth2.googleapis.com/token":
                token_requests.append(body.get("refresh_token"))
                if body.get("refresh_token") == "refresh-work":
                    return self.response({
                        "access_token": "access-work", "refresh_token": "rotated-refresh",
                        "expires_in": 3600,
                    })
                if body.get("refresh_token") == "rotated-refresh":
                    return self.response({"access_token": "access-rotated", "expires_in": 3600})
                raise AssertionError(body.get("refresh_token"))
            if url.endswith(":loadCodeAssist"):
                return self.response({"cloudaicompanionProject": "project-rotate"})
            if url.endswith(":retrieveUserQuotaSummary"):
                return self.response({"groups": [{
                    "displayName": "Claude and GPT models rotated-refresh access-work",
                    "buckets": [{"bucketId": "c-5h", "remainingFraction": 0.8}],
                }]})
            raise AssertionError(url)

        self.post.side_effect = reply
        first, = self.cards()
        self.assertEqual(first["state"], "ok")
        self.assertEqual(first["workspace_id"], original_fingerprint)
        self.assertEqual(first["key_fingerprint"], original_fingerprint)
        text = self.path.read_text()
        self.assertIn("# keep\n", text)
        self.assertIn("GEMINI_REFRESH_TOKEN_1=rotated-refresh\n", text)
        self.assertIn(f"GEMINI_ID_1={original_fingerprint}\n", text)
        self.assertIn("GEMINI_CLIENT_ID=client-id\n", text)
        quota_cache = (self.cache / "gemini-accounts.json").read_text()
        for secret in ("rotated-refresh", "access-work", "client-secret"):
            self.assertNotIn(secret, json.dumps(first))
            self.assertNotIn(secret, quota_cache)
        token_cache = self.cache / f"gemini-token-{original_fingerprint}.json"
        self.assertNotIn("rotated-refresh", token_cache.read_text())
        self.assertNotIn("refresh-work", token_cache.read_text())

        (self.cache / "gemini-accounts.json").unlink()
        for path in self.cache.glob("gemini-token-*.json"):
            path.unlink()
        second, = self.cards()
        self.assertEqual(second["workspace_id"], original_fingerprint)
        self.assertEqual(token_requests, ["refresh-work", "rotated-refresh"])
        self.assertEqual(second["state"], "ok")
        self.assertTrue((self.cache / f"gemini-token-{original_fingerprint}.json").exists())

    def test_replacing_token_while_keeping_id_invalidates_quota_cache(self):
        fingerprint = key_fingerprint("refresh-work")
        base = (
            self.client + f"GEMINI_ID_1={fingerprint}\n"
            "GEMINI_REFRESH_TOKEN_1={token}\nGEMINI_TITLE_1=Work\n"
        )
        self.path.write_text(base.format(token="refresh-work"))
        token_requests = []
        summary_requests = []

        def reply(url, **kwargs):
            body = kwargs.get("json") or {}
            if url == "https://oauth2.googleapis.com/token":
                token_requests.append(body.get("refresh_token"))
                suffix = "new" if body.get("refresh_token") == "refresh-new" else "work"
                return self.response({"access_token": f"access-{suffix}", "expires_in": 3600})
            if url.endswith(":loadCodeAssist"):
                return self.response({"cloudaicompanionProject": "project-replace"})
            if url.endswith(":retrieveUserQuotaSummary"):
                summary_requests.append(kwargs["headers"]["Authorization"])
                fraction = 0.2 if kwargs["headers"]["Authorization"] == "Bearer access-new" else 0.75
                return self.response({"groups": [{
                    "displayName": "Gemini Models",
                    "buckets": [{"bucketId": "gemini-5h", "remainingFraction": fraction}],
                }]})
            raise AssertionError(url)

        self.post.side_effect = reply
        first, = self.cards()
        self.assertEqual(first["metrics"][0]["remaining"], 75)
        self.path.write_text(base.format(token="refresh-new"))
        second, = self.cards()
        self.assertEqual(second["workspace_id"], fingerprint)
        self.assertEqual(second["metrics"][0]["remaining"], 20)
        self.assertEqual(token_requests, ["refresh-work", "refresh-new"])
        self.assertEqual(len(summary_requests), 2)

    def test_invalid_saved_id_falls_back_to_fingerprint_for_cache_path(self):
        fingerprint = key_fingerprint("refresh-work")
        self.path.write_text(
            self.client + "GEMINI_REFRESH_TOKEN_1=refresh-work\n"
            "GEMINI_ID_1=../../escape\nGEMINI_TITLE_1=Work\n"
        )
        card, = self.cards()
        self.assertEqual(card["state"], "ok")
        self.assertEqual(card["workspace_id"], fingerprint)
        self.assertTrue((self.cache / f"gemini-token-{fingerprint}.json").exists())
        self.assertEqual(list(self.cache.parent.rglob("escape.json")), [])
        self.assertIn(f"GEMINI_ID_1={fingerprint}\n", self.path.read_text())

    def test_in_flight_rotation_persists_during_grace_wait_after_deadline(self):
        self.path.write_text(self.client + self.work)
        release = threading.Event()

        def reply(url, **kwargs):
            if url == "https://oauth2.googleapis.com/token":
                release.wait(3)
                return self.response({
                    "access_token": "access-grace", "refresh_token": "rotated-grace",
                    "expires_in": 3600,
                })
            return self.respond(url, **kwargs)

        self.post.side_effect = reply
        timer = threading.Timer(0.8, release.set)
        timer.start()
        try:
            with mock.patch.object(gemini_accounts, "REFRESH_RESERVE_SECONDS", 0.05), \
                    mock.patch.object(antigravity, "ACCOUNT_FETCH_DEADLINE", 0.5):
                statuses = fetch_all({"gemini": self.provider}, None, timeout=4)
                text = self.path.read_text()
                fingerprint = key_fingerprint("refresh-work")
                self.assertIn("GEMINI_REFRESH_TOKEN_1=rotated-grace\n", text)
                self.assertIn(f"GEMINI_ID_1={fingerprint}\n", text)
                token_file = self.cache / f"gemini-token-{fingerprint}.json"
                self.assertTrue(token_file.exists())
                self.assertEqual(json.loads(token_file.read_text())["access_token"], "access-grace")
                self.assertEqual(len(statuses), 1)
                self.assertEqual(statuses[0].workspace_id, fingerprint)
        finally:
            release.set()
            timer.cancel()

    def test_unreadable_config_keeps_token_caches_and_does_not_use_agy(self):
        self.cards()
        tokens_before = {p.name: p.read_bytes() for p in self.cache.glob("gemini-token-*.json")}
        self.assertTrue(tokens_before)
        self.agy.reset_mock()
        self.post.reset_mock()
        self.path.write_bytes(b"GEMINI_REFRESH_TOKEN_1=refresh-work\nGEMINI_TITLE_1=\xff\n")
        card, = self.cards()
        self.assertEqual(card["state"], "net_err")
        self.assertIn("gemini.conf", card["error"])
        self.assertIn("read", card["error"])
        self.agy.assert_not_called()
        self.post.assert_not_called()
        self.assertEqual({p.name: p.read_bytes() for p in self.cache.glob("gemini-token-*.json")}, tokens_before)

        self.path.write_text(self.client + self.work)
        self.agy.reset_mock()
        with mock.patch.object(antigravity, "read_conf", side_effect=PermissionError("denied")):
            card, = self.cards()
        self.assertEqual(card["state"], "net_err")
        self.assertIn("gemini.conf", card["error"])
        self.agy.assert_not_called()
        self.assertEqual({p.name: p.read_bytes() for p in self.cache.glob("gemini-token-*.json")}, tokens_before)

    def test_missing_config_keeps_agy_fallback(self):
        self.path.unlink()
        card, = self.cards()
        self.assertEqual((card["key"], card["state"], card["workspace_id"]), ("gemini", "ok", ""))
        self.assertEqual(self.agy.call_count, 1)
        self.post.assert_not_called()

    def test_oauth_response_size_limit_is_enforced_before_decode(self):
        class OversizeResponse:
            status_code = 200
            closed = False

            def iter_content(self, chunk_size=65536):
                for _ in range(4 * 1024 * 1024 // chunk_size + 1):
                    yield b"x" * chunk_size

            def close(self):
                self.closed = True

            def json(self):
                raise AssertionError("response must not be decoded without a size limit")

        response = OversizeResponse()
        self.post.side_effect = lambda *_args, **_kwargs: response
        with self.assertRaisesRegex(antigravity._AccountError, "size limit"):
            antigravity._post(
                "https://oauth2.googleapis.com/token", time.monotonic() + 5, json={}
            )
        self.assertTrue(response.closed)

    def test_missing_client_credentials_do_not_run_agy_or_contact_google(self):
        self.path.write_text(self.work)
        card, = self.cards()
        self.assertEqual(card["state"], "auth_err")
        self.assertIn("GEMINI_CLIENT_ID", card["error"])
        self.assertEqual(card["workspace_id"], key_fingerprint("refresh-work"))
        self.post.assert_not_called()
        self.agy.assert_not_called()

    def test_errors_keep_identity_and_never_export_request_or_response_secrets(self):
        leak = "refresh-work access-work client-secret"
        def reply(url, **kwargs):
            body = kwargs.get("json") or kwargs.get("data") or {}
            if body.get("refresh_token") == "refresh-home":
                return self.response({"error": "refresh-home"}, 400)
            if url.endswith(":retrieveUserQuotaSummary"):
                return self.response({"groups": [{"displayName": leak, "buckets": [{
                    "bucketId": "other-5h", "remainingFraction": 0.6,
                }]}]})
            return self.respond(url, **kwargs)
        self.post.side_effect = reply
        cards = self.cards()
        self.assertEqual([c["state"] for c in cards], ["ok", "auth_err"])
        self.assertEqual(cards[1]["workspace_id"], key_fingerprint("refresh-home"))
        self.assertEqual(cards[1]["plan"], "Gemini")
        self.assertEqual(cards[1]["freshness"]["ttl_seconds"], 15)
        for text in (json.dumps(cards), (self.cache / "gemini-accounts.json").read_text()):
            for secret in leak.split() + ["refresh-home"]:
                self.assertNotIn(secret, text)

    def test_terminal_identifies_failed_accounts_and_preserves_literal_titles(self):
        self.path.write_text(self.work.replace("Work (EU)", "[blue]Work (EU)") + self.home)
        statuses = fetch_one("gemini", self.provider, None)
        console = Console(width=150)
        with console.capture() as output:
            console.print(render_tables(statuses, show_user=False))
        self.assertIn("[blue]Work (EU)", output.get())

    def test_adapter_failure_retains_account_identity_and_other_metrics(self):
        def adapt(item):
            if item["identity"]["plan"] == "Work (EU)":
                raise ValueError("invalid window")
            return _adapt_gemini(item)
        with mock.patch.object(self.provider, "adapt", side_effect=adapt):
            failed, healthy = self.cards()
        self.assertEqual(failed["state"], "net_err")
        self.assertEqual(failed["workspace_id"], key_fingerprint("refresh-work"))
        self.assertEqual(failed["plan"], "Work (EU)")
        self.assertEqual(healthy["state"], "ok")

    def test_client_change_invalidates_cached_errors_and_access_tokens(self):
        self.path.write_text(self.work)
        self.assertEqual(self.cards()[0]["state"], "auth_err")
        self.path.write_text(self.client + self.work)
        self.assertEqual(self.cards()[0]["state"], "ok")
        self.post.reset_mock()
        self.path.write_text(self.client.replace("client-id", "changed") + self.work)
        self.assertEqual(self.cards()[0]["state"], "ok")
        self.assertEqual(self.post.call_args_list[0].kwargs["json"]["client_id"], "changed")

    def test_standalone_cli_prints_each_title_and_reports_account_failures(self):
        with mock.patch("builtins.print") as output:
            antigravity.print_cli([
                {"identity": {"plan": "Work (EU)"}, "_error": {"message": "timed out"}},
                {"identity": {"plan": "Gemini"}, "groups": _parse_usage(SAMPLE_PAYLOAD)},
            ])
        text = str(output.call_args_list)
        self.assertIn("Work (EU)", text)
        self.assertIn("timed out", text)
        self.assertIn("Gemini 5h", text)

    def test_unauthorized_access_token_is_retried_once(self):
        self.path.write_text(self.client + self.work)
        def unauthorized(url, **kwargs):
            if url.endswith(":retrieveUserQuotaSummary"):
                return self.response({}, 401)
            return self.respond(url, **kwargs)
        self.post.side_effect = unauthorized
        card, = self.cards()
        self.assertEqual(card["state"], "auth_err")
        self.assertEqual(sum(call.kwargs.get("json", {}).get("grant_type") == "refresh_token"
                             for call in self.post.call_args_list), 2)

    def test_malformed_payloads_and_transport_errors_fail_per_account(self):
        def malformed(url, **kwargs):
            if kwargs.get("data", {}).get("refresh_token") == "refresh-work":
                raise RuntimeError("refresh-work client-secret")
            if url.endswith(":retrieveUserQuotaSummary"):
                return self.response({"groups": [{"buckets": [{"remainingFraction": False}]}]})
            return self.respond(url, **kwargs)
        self.post.side_effect = malformed
        cards = self.cards()
        self.assertEqual([c["state"] for c in cards], ["net_err", "net_err"])
        self.assertNotIn("refresh-work", json.dumps(cards))
        self.assertNotIn("client-secret", json.dumps(cards))

    def test_ten_cold_accounts_with_real_constants_all_succeed(self):
        self.path.write_text(self.client + "".join(
            f"GEMINI_REFRESH_TOKEN_{i}=refresh-{i}\nGEMINI_TITLE_{i}=Title{i}\n"
            for i in range(1, 11)
        ))

        def reply(url, **kwargs):
            body = kwargs.get("json") or {}
            if url == "https://oauth2.googleapis.com/token":
                token = body["refresh_token"]
                time.sleep(0.5)
                return self.response({"access_token": token.replace("refresh", "access"), "expires_in": 3600})
            owner = kwargs["headers"]["Authorization"].split("-")[-1]
            time.sleep(1.0)
            if url.endswith(":loadCodeAssist"):
                return self.response({"cloudaicompanionProject": f"project-{owner}"})
            if url.endswith(":retrieveUserQuotaSummary"):
                self.assertEqual(kwargs["json"], {"project": f"project-{owner}"})
                return self.response({"groups": [{
                    "displayName": "Gemini Models",
                    "buckets": [{"bucketId": "gemini-5h", "remainingFraction": 0.5}],
                }]})
            raise AssertionError(url)

        self.post.side_effect = reply
        statuses = fetch_all({"gemini": self.provider}, None)
        self.assertEqual(len(statuses), 10)
        self.assertEqual([s.state for s in statuses], ["ok"] * 10)
        self.assertEqual([s.plan for s in statuses], [f"Title{i}" for i in range(1, 11)])

    def test_cold_cache_slow_exchange_keeps_every_account_card(self):
        third = "GEMINI_REFRESH_TOKEN_3=refresh-third\nGEMINI_TITLE_3=Third\n"
        self.path.write_text(self.client + self.work + self.home + third)

        def reply(url, **kwargs):
            body = kwargs.get("json") or {}
            if url == "https://oauth2.googleapis.com/token" and body.get("refresh_token") == "refresh-work":
                time.sleep(0.6)
            return self.respond(url, **kwargs)

        self.post.side_effect = reply
        with mock.patch.object(antigravity, "ACCOUNT_FETCH_DEADLINE", 0.7), \
                mock.patch.object(gemini_accounts, "REFRESH_RESERVE_SECONDS", 0.2):
            statuses = fetch_all({"gemini": self.provider}, None, timeout=5)
        self.assertEqual([status.state for status in statuses], ["ok", "ok", "ok"])
        self.assertEqual([status.plan for status in statuses], ["Work (EU)", "Gemini", "Third"])
        self.assertEqual([status.workspace_id for status in statuses], [
            key_fingerprint("refresh-work"), key_fingerprint("refresh-home"),
            key_fingerprint("refresh-third"),
        ])

    def test_failed_account_rows_keep_provider_name_and_title(self):
        statuses = []
        for key, name in (("claude", "Claude"), ("codex", "Codex"), ("gemini", "Gemini")):
            status = ProviderStatus(key=key, name=name, mode="usage")
            status.state = "auth_err"
            status.error = "rejected"
            status.plan = "Work"
            status.account = True
            statuses.append(status)
        console = Console(width=180)
        with console.capture() as output:
            console.print(render_tables(statuses, show_user=False))
        text = output.get()
        for name in ("Claude", "Codex", "Gemini"):
            self.assertIn(f"{name} Work", text)

    def test_slow_account_does_not_replace_healthy_card_or_start_late_requests(self):
        release = threading.Event()
        def slow(url, **kwargs):
            if url.endswith(":retrieveUserQuotaSummary") and "work" in kwargs.get("headers", {}).get("Authorization", ""):
                release.wait(2)
            return self.respond(url, **kwargs)
        self.post.side_effect = slow
        self.cache.mkdir()
        (self.cache / "gemini-accounts.updating").touch()
        try:
            with mock.patch.object(gemini_accounts, "REFRESH_RESERVE_SECONDS", 0.05):
                statuses = fetch_all({"gemini": self.provider}, None, timeout=0.5)
            self.assertEqual([s.state for s in statuses], ["net_err", "ok"])
            self.assertEqual(statuses[0].workspace_id, key_fingerprint("refresh-work"))
            self.assertIn("timed out", statuses[0].error)
            self.assertLessEqual(max(c.kwargs["timeout"] for c in self.post.call_args_list), 0.25)
            calls = len(self.post.call_args_list)
        finally:
            release.set()
        time.sleep(0.03)
        self.assertEqual(len(self.post.call_args_list), calls)

    def test_concurrency_is_bounded_across_refreshes(self):
        self.path.write_text(self.client + ''.join(f'GEMINI_REFRESH_TOKEN_{i}=key{i}\n' for i in range(1, 11)))
        release = threading.Event()
        self.post.side_effect = lambda *args, **kwargs: release.wait(2)
        try:
            with mock.patch.object(common, "ACTIVE_PROVIDER_TIMEOUT", 0.2), \
                    mock.patch.object(gemini_accounts, "REFRESH_RESERVE_SECONDS", 0.05):
                for _ in range(2):
                    cards = self.cards()
                    self.assertEqual(len(cards), 10)
                    self.assertTrue(all("timed out" in card["error"] for card in cards))
                    os.utime(self.cache / "gemini-accounts.json", (0, 0))
                self.assertGreaterEqual(self.post.call_count, 1)
                self.assertLessEqual(self.post.call_count, antigravity.MAX_CONCURRENT_ACCOUNT_FETCHES)
                # A fresh refresh uses new accounts, but the earlier workers
                # hold the shared slots until their requests end.
                self.path.write_text(self.client + ''.join(f'GEMINI_REFRESH_TOKEN_{i}=other{i}\n' for i in range(1, 11)))
                self.assertEqual(len(self.cards()), 10)
                self.assertLessEqual(self.post.call_count, antigravity.MAX_CONCURRENT_ACCOUNT_FETCHES)
        finally:
            release.set()


if __name__ == "__main__":
    unittest.main()
