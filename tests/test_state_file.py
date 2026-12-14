"""The DE-neutral state contract: JSON payload fields and the state file writer.

Issue #55: panels for KDE Plasma, XFCE, waybar, polybar and other desktops
consume the same data as the GNOME extension. This module pins

- the `--json` contract fields a panel needs (schema version, generation and
  cache freshness timestamps, account identities including key fingerprints),
- the atomic `--write-state` file writer (temp file + rename, so a concurrent
  reader never sees partial content),
- and the `--interval` loop mode, with argument validation and exit codes.

See docs/state-file.md for the documented contract.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import agent_quota
import common
from agent_quota import Metric, ProviderStatus, StateWriteError, _Provider


def fake_providers() -> dict[str, _Provider]:
    """Two providers: one usage card with identities, one error card."""

    def fetch_claude(browsers):
        return {
            "identity": {
                "plan": "Pro",
                "user_name": "Ada",
                "account_id": "acc-123",
                "workspace_id": "ws-1",
                "key_fingerprint": "fp:abcd",
            },
            "source": "browser",
        }

    def fetch_codex(browsers):
        raise RuntimeError("401 unauthorized")

    def adapt_claude(raw):
        return [Metric("5h", "72%", 72.0, "4h19m", is_remaining=True)]

    return {
        "claude": _Provider(
            name="Claude", mode="usage", fetch=fetch_claude, adapt=adapt_claude,
            plan=lambda raw: "Pro", user=lambda raw: "Ada",
        ),
        "codex": _Provider(name="Codex", mode="usage", fetch=fetch_codex, adapt=lambda raw: []),
    }


def run_main(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    # Point the cache away from the developer's ~/.cache so freshness fields
    # are deterministic (no cache files -> freshness is None) unless a test
    # patches common.CACHE_DIR itself.
    empty_cache = tempfile.TemporaryDirectory()
    with mock.patch.object(agent_quota, "_build_providers", lambda: fake_providers()), \
            mock.patch.object(agent_quota, "load_config", lambda: {"enabled": ["claude", "codex"]}), \
            mock.patch.object(common, "CACHE_DIR", Path(empty_cache.name)), \
            mock.patch.object(sys, "argv", ["agent-quota", *argv]), \
            contextlib.redirect_stdout(out), \
            contextlib.redirect_stderr(err):
        try:
            code = agent_quota.main()
        except SystemExit as exc:  # argparse usage errors exit(2)
            code = exc.code
    empty_cache.cleanup()
    return code, out.getvalue(), err.getvalue()


class JsonContractTests(unittest.TestCase):
    """Fields of the `--json` / state payload that external panels rely on."""

    def payload(self) -> dict:
        code, out, _ = run_main(["--json"])
        # codex reports auth_err, so the JSON run exits 1 while still printing
        # the full payload; provider errors are data, not a failed run.
        self.assertEqual(code, 1)
        return json.loads(out)

    def test_top_level_contract_fields(self) -> None:
        payload = self.payload()
        self.assertEqual(payload["schema_version"], agent_quota.STATE_SCHEMA_VERSION)
        # generated_at parses as ISO 8601 with a UTC offset; updated_at is the
        # historical alias and carries the same instant.
        generated = datetime.fromisoformat(payload["generated_at"])
        self.assertIsNotNone(generated.tzinfo)
        self.assertEqual(payload["updated_at"], payload["generated_at"])
        self.assertEqual(
            set(payload["display"]),
            {"warning_threshold", "critical_threshold"},
        )
        self.assertEqual([s["key"] for s in payload["statuses"]], ["claude", "codex"])

    def test_status_card_contract_fields(self) -> None:
        payload = self.payload()
        card = payload["statuses"][0]
        for field in (
            "key", "name", "mode", "plan", "user", "source", "workspace_id",
            "identity", "account_id", "key_fingerprint", "state", "error",
            "freshness", "metrics",
        ):
            self.assertIn(field, card, field)
        self.assertEqual(card["workspace_id"], "ws-1")
        self.assertEqual(card["account_id"], "acc-123")
        self.assertEqual(card["key_fingerprint"], "fp:abcd")
        # The identity block repeats the same ids so a panel can match cards
        # by whatever field the popup uses.
        self.assertEqual(card["identity"]["workspace_id"], "ws-1")
        self.assertEqual(card["identity"]["key_fingerprint"], "fp:abcd")

    def test_error_card_keeps_identity_and_state(self) -> None:
        payload = self.payload()
        failed = payload["statuses"][1]
        self.assertEqual(failed["state"], "auth_err")
        self.assertTrue(failed["error"])

    def test_freshness_reports_cache_file_age(self) -> None:
        with tempfile.TemporaryDirectory() as cache_dir:
            cache_file = Path(cache_dir) / "claude.json"
            cache_file.write_text("{}")
            with mock.patch.object(common, "CACHE_DIR", Path(cache_dir)), \
                    mock.patch.object(time, "time", lambda: cache_file.stat().st_mtime + 7.5):
                freshness = agent_quota._cache_freshness("claude")
            self.assertEqual(freshness["file"], "claude.json")
            self.assertAlmostEqual(freshness["age_seconds"], 7.5, places=2)
            self.assertEqual(freshness["ttl_seconds"], common.CACHE_TTL)
            self.assertFalse(freshness["stale"])
            updated = datetime.fromisoformat(freshness["updated_at"])
            self.assertEqual(updated.tzinfo, timezone.utc)

    def test_freshness_flags_stale_cache(self) -> None:
        with tempfile.TemporaryDirectory() as cache_dir:
            (Path(cache_dir) / "claude.json").write_text("{}")
            old = time.time() - common.CACHE_TTL - 1
            os.utime(Path(cache_dir) / "claude.json", (old, old))
            with mock.patch.object(common, "CACHE_DIR", Path(cache_dir)):
                freshness = agent_quota._cache_freshness("claude")
            self.assertTrue(freshness["stale"])

    def test_freshness_is_none_without_cache_file(self) -> None:
        with tempfile.TemporaryDirectory() as cache_dir:
            with mock.patch.object(common, "CACHE_DIR", Path(cache_dir)):
                self.assertIsNone(agent_quota._cache_freshness("claude"))

    def test_payload_freshness_field_is_none_without_cache(self) -> None:
        with tempfile.TemporaryDirectory() as cache_dir:
            with mock.patch.object(common, "CACHE_DIR", Path(cache_dir)):
                payload = self.payload()
        for card in payload["statuses"]:
            self.assertIsNone(card["freshness"])


class WriteStateFileTests(unittest.TestCase):
    """The atomic writer: temp file + rename into the target directory."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.directory = Path(self._tmp.name)

    def path(self, name: str = "state.json") -> Path:
        return self.directory / name

    def test_writes_payload_as_json_with_trailing_newline(self) -> None:
        target = self.path()
        agent_quota.write_state_file(target, {"statuses": []})
        raw = target.read_text(encoding="utf-8")
        self.assertTrue(raw.endswith("\n"))
        self.assertEqual(json.loads(raw), {"statuses": []})

    def test_created_file_is_readable_only_by_the_owner(self) -> None:
        target = self.path()
        agent_quota.write_state_file(target, {})
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

    def test_replace_keeps_previous_file_on_reader_side(self) -> None:
        target = self.path()
        agent_quota.write_state_file(target, {"version": 1})
        agent_quota.write_state_file(target, {"version": 2})
        self.assertEqual(json.loads(target.read_text()), {"version": 2})
        # No temp file survives a successful write.
        self.assertEqual(list(self.directory.iterdir()), [target])

    def test_creates_missing_parent_directories(self) -> None:
        target = self.directory / "nested" / "deeper" / "state.json"
        agent_quota.write_state_file(target, {"ok": True})
        self.assertEqual(json.loads(target.read_text()), {"ok": True})

    def test_unwritable_directory_raises_state_write_error(self) -> None:
        readonly = self.directory / "readonly"
        readonly.mkdir()
        readonly.chmod(0o500)
        self.addCleanup(readonly.chmod, 0o700)
        target = readonly / "state.json"
        with self.assertRaises(StateWriteError) as ctx:
            agent_quota.write_state_file(target, {})
        self.assertIn(str(target), str(ctx.exception))
        # The failed write left nothing behind, not even a temp file.
        self.assertEqual(list(readonly.iterdir()), [])

    def test_directory_target_raises_and_cleans_up(self) -> None:
        target = self.directory / "as-directory"
        target.mkdir()
        with self.assertRaises(StateWriteError):
            agent_quota.write_state_file(target, {})
        self.assertEqual([p.name for p in self.directory.iterdir()], ["as-directory"])

    def test_read_only_target_file_is_still_replaced(self) -> None:
        # Rename permissions come from the directory, not the target file, so
        # a read-only target does not block an update. The old content is
        # gone either way; directory-level refusals are the tested failure.
        target = self.path()
        agent_quota.write_state_file(target, {"version": 1})
        target.chmod(0o400)
        self.addCleanup(target.chmod, 0o600)
        agent_quota.write_state_file(target, {"version": 2})
        self.assertEqual(json.loads(target.read_text()), {"version": 2})

    def test_concurrent_readers_never_see_partial_content(self) -> None:
        target = self.path()
        payloads = [
            {"statuses": [{"key": f"p{i}", "metrics": [{"label": "5h"}]}]} for i in range(2)
        ]
        agent_quota.write_state_file(target, payloads[0])

        stop = threading.Event()
        seen: dict[str, int] = {"reads": 0, "bad": 0}
        read_errors: list[Exception] = []

        def writer(index: int) -> None:
            payload = payloads[index]
            while not stop.is_set():
                agent_quota.write_state_file(target, payload)

        def reader() -> None:
            while not stop.is_set():
                try:
                    raw = target.read_text(encoding="utf-8")
                    payload = json.loads(raw)
                    key = payload["statuses"][0]["key"]
                    if key not in ("p0", "p1"):
                        seen["bad"] += 1
                    else:
                        seen["reads"] += 1
                except Exception as exc:  # a torn or missing read
                    read_errors.append(exc)

        writers = [threading.Thread(target=writer, args=(i,)) for i in range(2)]
        readers = [threading.Thread(target=reader) for _ in range(4)]
        for thread in writers + readers:
            thread.start()
        time.sleep(0.4)
        stop.set()
        for thread in writers + readers:
            thread.join()

        self.assertEqual(read_errors, [], "a reader saw partial content")
        self.assertEqual(seen["bad"], 0, "a reader saw a file that never existed")
        self.assertGreater(seen["reads"], 0, "readers never got a valid sample")


class WriteStateCliTests(unittest.TestCase):
    """`--write-state` / `--interval` behavior and exit codes."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.directory = Path(self._tmp.name)

    def test_one_shot_writes_state_and_exits_zero(self) -> None:
        target = self.directory / "state.json"
        code, out, err = run_main(["--write-state", str(target)])
        self.assertEqual(code, 0)
        self.assertEqual(out, "")  # a state run stays quiet
        payload = json.loads(target.read_text())
        self.assertEqual([s["key"] for s in payload["statuses"]], ["claude", "codex"])
        # Provider problems are data, not a failed write: the codex card
        # reports auth_err and the run still exits 0.
        self.assertEqual(payload["statuses"][1]["state"], "auth_err")

    def test_one_shot_unwritable_path_exits_two_with_message(self) -> None:
        target = self.directory / "missing-dir" / "state.json"
        target.parent.mkdir()
        target.parent.chmod(0o000)
        self.addCleanup(target.parent.chmod, 0o700)
        try:
            code, _, err = run_main(["--write-state", str(target)])
        except PermissionError:
            self.skipTest("running as root ignores directory permissions")
        self.assertEqual(code, 2)
        self.assertIn("cannot write state file", err)
        self.assertIn(str(target), err)

    def test_state_file_matches_the_json_payload(self) -> None:
        target = self.directory / "state.json"
        code, out, _ = run_main(["--write-state", str(target)])
        self.assertEqual(code, 0)
        _, json_out, _ = run_main(["--json"])
        written = json.loads(target.read_text())
        printed = json.loads(json_out)
        # Same contract for both surfaces, up to the build instant: drop the
        # two timestamps, compare everything else field by field.
        del written["generated_at"], written["updated_at"]
        del printed["generated_at"], printed["updated_at"]
        self.assertEqual(written, printed)

    def test_interval_loop_rewrites_and_stops(self) -> None:
        target = self.directory / "state.json"
        rounds = {"n": 0}

        def stop() -> bool:
            rounds["n"] += 1
            return rounds["n"] > 2

        providers = agent_quota._build_providers()
        providers = {k: p for k, p in providers.items() if k == "claude"}
        with mock.patch.object(agent_quota, "fetch_all", lambda *a, **kw: [
            ProviderStatus(key="claude", name="Claude", mode="usage", state="ok")
        ]):
            code = agent_quota.run_state_loop(
                str(target), providers, None, None, 1, stop=stop
            )
        self.assertEqual(code, 0)
        payload = json.loads(target.read_text())
        self.assertEqual([s["key"] for s in payload["statuses"]], ["claude"])

    def test_interval_loop_survives_failed_writes(self) -> None:
        target = self.directory / "readonly-dir" / "state.json"
        target.parent.mkdir()
        target.parent.chmod(0o500)
        self.addCleanup(target.parent.chmod, 0o700)
        rounds = {"n": 0}

        def stop() -> bool:
            rounds["n"] += 1
            return rounds["n"] > 2

        providers = agent_quota._build_providers()
        err = io.StringIO()
        with mock.patch.object(agent_quota, "fetch_all", lambda *a, **kw: []), \
                contextlib.redirect_stderr(err):
            code = agent_quota.run_state_loop(
                str(target), providers, None, None, 1, stop=stop
            )
        self.assertEqual(code, 0)
        self.assertIn("cannot write state file", err.getvalue())

    def test_argument_combinations_are_rejected(self) -> None:
        cases = [
            (["--json", "--write-state", "x"], "--write-state cannot be combined with --json"),
            (["--watch", "--write-state", "x"], "--write-state cannot be combined with --watch"),
            (["--interval", "5"], "--interval requires --write-state"),
            (["--write-state", "x", "--interval", "0"], "--interval must be at least 1 second"),
            (["--write-state", "x", "setup"], "--write-state cannot be combined with a subcommand"),
        ]
        for argv, message in cases:
            with self.subTest(argv=argv):
                code, out, err = run_main(argv)
                self.assertEqual(code, 2)
                self.assertIn(message, err)
                self.assertEqual(out, "")


class ExampleConsumerTests(unittest.TestCase):
    """The waybar example consumes the state contract end to end."""

    SCRIPT = Path(__file__).resolve().parent.parent / "examples" / "waybar" / "agent-quota-waybar.sh"

    def setUp(self) -> None:
        if shutil.which("jq") is None:
            self.skipTest("jq is not installed")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = Path(self._tmp.name) / "state.json"

    def run_script(self) -> subprocess.CompletedProcess:
        env = dict(os.environ, AGENT_QUOTA_STATE=str(self.state))
        return subprocess.run(
            ["/bin/sh", str(self.SCRIPT)],
            capture_output=True, text=True, env=env, timeout=10,
        )

    def write_sample(self) -> None:
        agent_quota.write_state_file(self.state, {
            "schema_version": 1,
            "statuses": [
                {
                    "key": "claude", "name": "Claude", "state": "ok",
                    "freshness": {"age_seconds": 5.0},
                    "metrics": [
                        {"label": "5h", "remaining": 72.0, "state": "ok"},
                        {"label": "7d", "remaining": 8.0, "state": "critical"},
                    ],
                },
                {
                    "key": "zen", "name": "OpenCode Zen", "state": "ok",
                    "freshness": {"age_seconds": 5.0},
                    "metrics": [{"label": "Balance", "remaining": None, "state": "ok"}],
                },
            ],
        })

    def test_reports_worst_metric_and_class(self) -> None:
        self.write_sample()
        result = self.run_script()
        self.assertEqual(result.returncode, 0)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["text"], "Claude 7d 8%")
        self.assertEqual(payload["class"], "critical")
        self.assertIn("Claude 5h: 72% (ok)", payload["tooltip"])

    def test_reports_stale_state_when_no_refresh(self) -> None:
        self.write_sample()
        result = subprocess.run(
            ["/bin/sh", str(self.SCRIPT)],
            capture_output=True, text=True,
            env=dict(os.environ, AGENT_QUOTA_STATE=str(self.state), AGENT_QUOTA_MAX_AGE="0"),
            timeout=10,
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["class"], "warning")
        self.assertIn("stale", payload["text"])

    def test_missing_state_file_is_reported_not_raised(self) -> None:
        result = self.run_script()
        self.assertEqual(result.returncode, 0)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["class"], "critical")
        self.assertIn(str(self.state), payload["tooltip"])

if __name__ == "__main__":
    unittest.main()