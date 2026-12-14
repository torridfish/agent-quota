import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from rich.console import Console

from agent_quota import (
    _WindowUsageLine,
    _adapt_gemini,
    _apply_provider_constraints,
    _build_providers,
    _classify,
    _plan_gemini,
    _status_json,
    _user_gemini,
    fetch_one,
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
        with mock.patch.object(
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


if __name__ == "__main__":
    unittest.main()
