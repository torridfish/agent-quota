"""The DE-neutral state contract: JSON payload fields and the state file writer.

Issue #55: panels for KDE Plasma, XFCE, waybar, polybar and other desktops
consume the same data as the GNOME extension. This module pins

- the `--json` contract fields a panel needs (schema version, generation and
  cache freshness timestamps, account identities including key fingerprints),
- credential redaction in every serialized field,
- the atomic `--write-state` file writer (temp file + rename, so a concurrent
  reader never sees partial content) and its single-writer lock,
- the `--interval` loop (fixed-cadence scheduling, retry, argument validation,
  exit codes),
- and the waybar example end to end (one-line JSON output, read-time
  staleness).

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
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import agent_quota
import common
from agent_quota import Metric, ProviderStatus, StateWriteError, _Provider
from tests.isolated_home import IsolatedHome


_HOME = IsolatedHome()
setUpModule = _HOME.start
tearDownModule = _HOME.stop


# Distinct synthetic credentials. None of these substrings may survive into a
# serialized payload, whatever field the provider put them in.
SECRET_API_KEY = "sk-or-v1-0123456789abcdef0123456789abcdef"
SECRET_BEARER = "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N"
SECRET_COOKIE = "session=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJjb29raWUifQ.abcdefghijklmnopqrstuvwxyz"
SECRET_GOOGLE = "AIzaSyD-0123456789abcdefghijklmnopqrstu"
SECRET_RAW_TOKEN = "tok_live_0123456789abcdef"
ALL_SECRETS = (
    SECRET_API_KEY,
    SECRET_BEARER,
    SECRET_COOKIE,
    SECRET_GOOGLE,
    SECRET_RAW_TOKEN,
)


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
                # Not whitelisted: must never reach the payload.
                "api_key": SECRET_API_KEY,
            },
            "source": "browser",
        }

    def fetch_codex(browsers):
        raise RuntimeError(
            f"HTTP 401: invalid token {SECRET_RAW_TOKEN}; "
            f"Authorization: {SECRET_BEARER}; {SECRET_COOKIE}"
        )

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
    # are deterministic (no cache events -> freshness is None) unless a test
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


def cache_provider(key: str, name: str, fetch) -> _Provider:
    """A provider whose fetch goes through common.get_cached_or_fetch."""
    return _Provider(name=name, mode="usage", fetch=fetch, adapt=lambda raw: [])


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

    def test_freshness_is_none_without_a_cache_event(self) -> None:
        payload = self.payload()
        for card in payload["statuses"]:
            self.assertIsNone(card["freshness"])


class CredentialRedactionTests(unittest.TestCase):
    """Finding 1: no provider text may leak a credential into the payload."""

    def assert_no_secrets(self, text: str) -> None:
        # The cookie string contains its own "session=" prefix; check the value
        # part separately as well.
        cookie_value = SECRET_COOKIE.split("=", 1)[1]
        for secret in ALL_SECRETS + (cookie_value,):
            self.assertNotIn(secret, text, f"credential leaked: {secret}")

    def test_redact_secrets_covers_labelled_and_bare_shapes(self) -> None:
        message = (
            f"HTTP 401: invalid token {SECRET_RAW_TOKEN}; "
            f"Authorization: {SECRET_BEARER}; {SECRET_COOKIE}; "
            f"api_key={SECRET_GOOGLE}; key {SECRET_API_KEY}"
        )
        redacted = agent_quota.redact_secrets(message)
        self.assert_no_secrets(redacted)
        self.assertIn("[redacted]", redacted)

    def test_redact_secrets_keeps_ordinary_errors_readable(self) -> None:
        for message in (
            "401 unauthorized",
            "no cookie file found (searched: chrome)",
            "Network error: timed out",
        ):
            self.assertEqual(agent_quota.redact_secrets(message), message)

    def test_json_payload_contains_no_credentials(self) -> None:
        code, out, _ = run_main(["--json"])
        self.assertEqual(code, 1)
        self.assert_no_secrets(out)
        payload = json.loads(out)
        # The identity block is whitelisted: it keeps the ids, drops unknown
        # fields such as "api_key", and repeats the safe ids at the top level.
        self.assertEqual(
            set(payload["statuses"][0]["identity"]),
            {"plan", "user_name", "account_id", "workspace_id", "key_fingerprint"},
        )
        self.assertEqual(payload["statuses"][0]["account_id"], "acc-123")

    def test_state_file_contains_no_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "state.json"
            code, _, _ = run_main(["--write-state", str(target)])
            self.assertEqual(code, 0)
            raw = target.read_text(encoding="utf-8")
        self.assert_no_secrets(raw)

    def test_identity_values_are_redacted_too(self) -> None:
        status = ProviderStatus(
            key="claude", name="Claude", mode="usage", plan="Pro", user="Ada",
            identity={"plan": "Pro", "account_name": f"token {SECRET_RAW_TOKEN}"},
        )
        payload = agent_quota._status_json([status])
        self.assert_no_secrets(json.dumps(payload))


class RedactionMatrixTests(unittest.TestCase):
    """Round 2, finding 1: every representation of a labelled credential.

    The round-1 pattern missed a standalone `key`, quoted JSON values, the
    second assignment in a Cookie header, and a trailing value after an
    already-redacted one. These are the reviewer's reproductions.
    """

    SECRET = "synthetic-key"

    def redacted(self, body: str, *extra: str) -> str:
        redacted = agent_quota.redact_secrets(body)
        self.assertNotIn(self.SECRET, redacted, f"leaked from {body!r}")
        for secret in extra:
            self.assertNotIn(secret, redacted, f"leaked {secret} from {body!r}")
        return redacted

    def test_standalone_key_query_parameter(self) -> None:
        self.redacted("https://example.test/?key=synthetic-key")

    def test_quoted_json_credential_value(self) -> None:
        self.redacted('{"api_key":"synthetic-key"}')
        self.redacted('{"key": "synthetic-key"}')

    def test_multiple_cookie_assignments(self) -> None:
        self.redacted("Cookie: lang=en; sid=synthetic-key")
        self.redacted("Set-Cookie: a=1; b=synthetic-key; c=3")

    def test_mixed_credential_representations(self) -> None:
        body = (
            '{"api_key":"synthetic-key"} '
            "https://example.test/?key=synthetic-key "
            "Cookie: a=x; b=synthetic-key "
            "invalid token sk-abcdefgh synthetic-key"
        )
        self.redacted(body, "sk-abcdefgh")

    def test_redaction_does_not_swallow_a_following_safe_field(self) -> None:
        # A redacted value must not consume a later, unrelated assignment: an
        # early version dropped everything after the first credential clause.
        redacted = self.redacted("invalid token sk-abc, other=1")
        self.assertIn("other=1", redacted)

    def test_short_labelled_secret_is_not_left_to_length(self) -> None:
        self.redacted("key=abc123", "abc123")
        self.redacted("token=xy", "xy")

    def test_payload_and_state_file_redact_a_composite_body(self) -> None:
        # Defense in depth: even if a provider (or a future one) exports an
        # arbitrary body, neither surface may contain the secret.
        body = (
            '{"api_key":"synthetic-key"} '
            "?key=synthetic-key Cookie: a=x; b=synthetic-key"
        )
        status = ProviderStatus(
            key="openrouter", name="OpenRouter", mode="payg",
            state="auth_err", error=f"HTTP 401: {body}",
        )
        payload = agent_quota._status_json([status])
        self.assertNotIn(self.SECRET, json.dumps(payload))
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "state.json"
            agent_quota.write_state_file(target, payload)
            self.assertNotIn(self.SECRET, target.read_text(encoding="utf-8"))


class ProviderErrorBoundaryTests(unittest.TestCase):
    """Round 2, finding 1: providers stop exporting response bodies."""

    BODY = '{"api_key":"synthetic-key", "message":"invalid token synthetic-key"}'

    def http_error(self, code: int = 401) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(
            "https://example.test/", code, "Unauthorized", {},
            io.BytesIO(self.BODY.encode()),
        )

    def assert_controlled(self, call) -> None:
        with self.assertRaises(Exception) as ctx:
            call()
        message = str(ctx.exception)
        self.assertNotIn("synthetic-key", message)
        # A controlled description keeps the status and a safe reason.
        self.assertIn("HTTP 401", message)
        self.assertIn("Unauthorized", message)

    def test_openrouter(self) -> None:
        from providers import openrouter

        with mock.patch("urllib.request.urlopen", side_effect=self.http_error()):
            self.assert_controlled(
                lambda: openrouter._api_get(openrouter.CREDITS_URL, "token")
            )

    def test_deepseek(self) -> None:
        from providers import deepseek

        with mock.patch("urllib.request.urlopen", side_effect=self.http_error()):
            self.assert_controlled(
                lambda: deepseek._api_get(deepseek.BALANCE_URL, "token")
            )

    def test_moonshot(self) -> None:
        from providers import moonshot

        with mock.patch("urllib.request.urlopen", side_effect=self.http_error()):
            self.assert_controlled(
                lambda: moonshot._api_get(moonshot._balance_url(None), "token")
            )

    def test_zai(self) -> None:
        from providers import zai

        with mock.patch("urllib.request.urlopen", side_effect=self.http_error()):
            self.assert_controlled(lambda: zai._api_get(zai.QUOTA_URL, "token"))

    def test_copilot(self) -> None:
        from providers import copilot

        with mock.patch("urllib.request.urlopen", side_effect=self.http_error()):
            self.assert_controlled(
                lambda: copilot._github_get(
                    f"{copilot.GITHUB_API_BASE}/user", "token"
                )
            )

    def test_known_token_is_removed_from_server_message(self) -> None:
        from providers import zai

        token = "short-lived-token"
        response = {"success": False, "msg": f"invalid token {token} for org"}

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return json.dumps(response).encode()

        with mock.patch("urllib.request.urlopen", return_value=Response()):
            with self.assertRaises(RuntimeError) as ctx:
                zai._fetch_zai_quota_uncached(token)
        self.assertNotIn(token, str(ctx.exception))
        self.assertIn("[redacted]", str(ctx.exception))


class MetricRedactionTests(unittest.TestCase):
    """Round 2, finding 2: metric strings are externally supplied text too."""

    def test_deepseek_adapter_rejects_a_credential_in_a_balance(self) -> None:
        # The real adapter path the reviewer used: a numeric field carrying a
        # synthetic sk- credential.
        raw = {
            "balances": [
                {
                    "currency": "USD",
                    "total_balance": "sk-abcdefgh12345678",
                    "granted_balance": "1.0",
                    "topped_up_balance": "2.0",
                }
            ]
        }
        metrics = agent_quota._adapt_deepseek(raw)
        status = ProviderStatus(
            key="deepseek", name="DeepSeek", mode="payg", metrics=metrics
        )
        payload = agent_quota._status_json([status])
        self.assertNotIn("sk-abcdefgh12345678", json.dumps(payload))
        self.assertIn("0 total", payload["statuses"][0]["metrics"][0]["value"])

    def test_label_value_and_reset_are_redacted(self) -> None:
        secret = "sk-abcdefgh12345678"
        status = ProviderStatus(
            key="deepseek", name="DeepSeek", mode="payg",
            metrics=[
                Metric(
                    label=f"sk-{secret}",
                    value=f"total sk-{secret}",
                    pct=50.0,
                    reset=f"reset sk-{secret}",
                    is_remaining=True,
                )
            ],
        )
        payload = agent_quota._status_json([status])
        self.assertNotIn(secret, json.dumps(payload))

    def test_written_state_file_redacts_metric_text(self) -> None:
        secret = "sk-abcdefgh12345678"
        status = ProviderStatus(
            key="deepseek", name="DeepSeek", mode="payg",
            metrics=[Metric("USD", f"total sk-{secret}", None, "—")],
        )
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "state.json"
            agent_quota.write_state_file(target, agent_quota._status_json([status]))
            raw = target.read_text(encoding="utf-8")
        self.assertNotIn(secret, raw)

    def test_malformed_metric_percentage_does_not_escape(self) -> None:
        # Metric.__post_init__ rejects a non-numeric pct, but a future adapter
        # object (or a shim) must not make the serializer raise either.
        class BadMetric:
            label = "USD"
            value = "1.0"
            pct = f"token {SECRET_RAW_TOKEN}"
            reset = "—"
            is_remaining = True
            muted = False
            insufficient = False
            pool = ""

        status = ProviderStatus(
            key="deepseek", name="DeepSeek", mode="payg", metrics=[BadMetric()]
        )
        payload = agent_quota._status_json([status])
        metric = payload["statuses"][0]["metrics"][0]
        self.assertIsNone(metric["pct"])
        self.assertIsNone(metric["remaining"])
        self.assertEqual(metric["state"], "ok")
        self.assertNotIn(SECRET_RAW_TOKEN, json.dumps(payload))


class QuotedRedactionTests(unittest.TestCase):
    """Round 3, finding 2: quoted values and prose tails."""

    def redacted(self, body: str) -> str:
        out = agent_quota.redact_secrets(body)
        self.assertNotIn("synthetic-key", out, f"leaked from {body!r}")
        return out

    def test_quoted_value_with_spaces_and_safe_field(self) -> None:
        out = self.redacted('{"api_key":"alpha synthetic-key", "safe":1}')
        self.assertIn('"safe":1', out)

    def test_quoted_value_with_hash(self) -> None:
        self.redacted('{"api_key":"abc#synthetic-key"}')

    def test_escaped_quote_inside_quoted_value(self) -> None:
        self.redacted('{"api_key":"abc\\" synthetic-key"}')

    def test_prose_redaction_keeps_a_following_assignment(self) -> None:
        out = self.redacted("invalid token sk-abcdefgh synthetic-key other=1")
        self.assertIn("other=1", out)

    def test_complete_recursive_serialization_is_clean(self) -> None:
        status = ProviderStatus(
            key="openrouter", name="OpenRouter", mode="payg", state="net_err",
            error=(
                '{"api_key":"alpha synthetic-key", "safe":1} '
                "invalid token sk-abcdefgh synthetic-key other=1"
            ),
        )
        payload = agent_quota._status_json([status])
        text = json.dumps(payload)
        self.assertNotIn("synthetic-key", text)
        self.assertNotIn("sk-abcdefgh", text)
        self.assertIn('other=1', text)


class MalformedSuccessResponseTests(unittest.TestCase):
    """Round 3, finding 1: a successful response can still carry a credential."""

    SECRET = "synthetic-key"

    def response(self, payload: dict | list):
        body = json.dumps(payload).encode()

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return body

        return Response()

    def assert_controlled(self, call, field: str) -> None:
        with self.assertRaises(Exception) as ctx:
            call()
        message = str(ctx.exception)
        self.assertNotIn(self.SECRET, message)
        self.assertIn(field, message)

    def test_openrouter_total_credits(self) -> None:
        from providers import openrouter

        payload = {"data": {"total_credits": self.SECRET, "total_usage": 1}}
        with mock.patch("urllib.request.urlopen", return_value=self.response(payload)):
            self.assert_controlled(
                lambda: openrouter._fetch_openrouter_balance_uncached("token"),
                "total_credits",
            )

    def test_moonshot_available_balance(self) -> None:
        from providers import moonshot

        payload = {
            "status": True,
            "code": 0,
            "data": {
                "available_balance": self.SECRET,
                "voucher_balance": 0,
                "cash_balance": 0,
            },
        }
        with mock.patch("urllib.request.urlopen", return_value=self.response(payload)):
            self.assert_controlled(
                lambda: moonshot._fetch_moonshot_balance_uncached("token", None),
                "available_balance",
            )

    def test_zai_percentage_reaches_no_output(self) -> None:
        raw = {
            "limits": [
                {"type": "TOKENS_LIMIT", "unit": 3, "percentage": self.SECRET}
            ]
        }
        with self.assertRaises(RuntimeError) as ctx:
            agent_quota._adapt_zai(raw)
        self.assertNotIn(self.SECRET, str(ctx.exception))
        self.assertIn("percentage", str(ctx.exception))

        provider = _Provider(
            name="Z.ai", mode="usage",
            fetch=lambda browsers: raw, adapt=agent_quota._adapt_zai,
        )
        (status,) = agent_quota.fetch_one("zai", provider, None)
        payload = agent_quota._status_json([status])
        self.assertNotIn(self.SECRET, json.dumps(payload))
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "state.json"
            agent_quota.write_state_file(target, payload)
            self.assertNotIn(self.SECRET, target.read_text(encoding="utf-8"))

    def test_deepseek_currency(self) -> None:
        raw = {
            "balances": [
                {
                    "currency": self.SECRET,
                    "total_balance": "1.5",
                    "granted_balance": "0",
                    "topped_up_balance": "1.5",
                }
            ]
        }
        metrics = agent_quota._adapt_deepseek(raw)
        status = ProviderStatus(
            key="deepseek", name="DeepSeek", mode="payg", metrics=metrics
        )
        payload = agent_quota._status_json([status])
        self.assertNotIn(self.SECRET, json.dumps(payload))
        self.assertEqual(payload["statuses"][0]["metrics"][0]["label"], "?")
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "state.json"
            agent_quota.write_state_file(target, payload)
            self.assertNotIn(self.SECRET, target.read_text(encoding="utf-8"))


class ZaiMetadataCredentialTests(unittest.TestCase):
    """Round 4: Z.ai response metadata must not export the credential.

    `data.level` becomes the plan and an unknown `limits[].type` becomes a
    metric label. Formatting (capitalize, replace separators) can change a
    recognizable credential before pattern redaction runs, so the exact
    configured value is removed before formatting and before caching.
    """

    OPAQUE = "Synthetic123456789"
    OPAQUE_WITH_PERIOD = "Opaque.Secret.ABC"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cache_dir = Path(self._tmp.name)
        self._cache_patch = mock.patch.object(common, "CACHE_DIR", self.cache_dir)
        self._cache_patch.start()
        self.addCleanup(self._cache_patch.stop)
        self.addCleanup(common.take_cache_events)

    def response(self, payload: dict):
        body = json.dumps(payload).encode()

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return body

        return Response()

    def zai_payload(self, credential: str) -> dict:
        return {
            "success": True,
            "data": {
                "level": f"Pro {credential}",
                "limits": [
                    {"type": credential, "unit": 1, "percentage": 10},
                    {"type": "TOKENS_LIMIT", "unit": 3, "percentage": 10},
                ],
            },
        }

    def normalized_payload(self, credential: str) -> dict:
        """The shape the provider caches (already parsed), not the raw body."""
        token_window = {"type": "TOKENS_LIMIT", "unit": 3, "percentage": 10}
        return {
            "limits": [
                {"type": credential, "unit": 1, "percentage": 10},
                token_window,
            ],
            "token_limit": token_window,
            "weekly_limit": None,
            "time_limit": None,
            "level": f"Pro {credential}",
        }

    def statuses(self, token: str) -> list[ProviderStatus]:
        from providers import zai

        provider = _Provider(
            name="Z.ai", mode="usage",
            fetch=lambda browsers: zai.get_zai_quota(token),
            adapt=agent_quota._adapt_zai,
            plan=agent_quota._plan_zai,
        )
        return agent_quota.fetch_one("zai", provider, None)

    def assert_output_clean(self, statuses: list[ProviderStatus], *secrets: str) -> dict:
        payload = agent_quota._status_json(statuses)
        text = json.dumps(payload, allow_nan=False)
        for secret in secrets:
            # Formatting can change case before redaction runs; a case-changed
            # secret is still the same credential.
            self.assertNotIn(secret.lower(), text.lower())
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "state.json"
            agent_quota.write_state_file(target, payload)
            written = target.read_text(encoding="utf-8")
        for secret in secrets:
            self.assertNotIn(secret.lower(), written.lower())
        return payload

    def test_successful_response_level_and_unknown_type_are_scrubbed(self) -> None:
        token = self.OPAQUE
        payload = self.zai_payload(token)
        with mock.patch("urllib.request.urlopen", return_value=self.response(payload)):
            statuses = self.statuses(token)
        result = self.assert_output_clean(statuses, self.OPAQUE)
        self.assertEqual(result["statuses"][0]["plan"], "Pro [redacted]")
        labels = [metric["label"] for metric in result["statuses"][0]["metrics"]]
        self.assertIn("[Redacted]", labels)
        cached = (self.cache_dir / "zai-v2.json").read_text(encoding="utf-8")
        self.assertNotIn(self.OPAQUE.lower(), cached.lower())

    def test_period_credential_is_scrubbed_before_formatting(self) -> None:
        token = self.OPAQUE_WITH_PERIOD
        payload = self.zai_payload(token)
        with mock.patch("urllib.request.urlopen", return_value=self.response(payload)):
            statuses = self.statuses(token)
        result = self.assert_output_clean(statuses, self.OPAQUE_WITH_PERIOD)
        self.assertEqual(result["statuses"][0]["plan"], "Pro [redacted]")
        labels = [metric["label"] for metric in result["statuses"][0]["metrics"]]
        self.assertIn("[Redacted]", labels)
        cached = (self.cache_dir / "zai-v2.json").read_text(encoding="utf-8")
        self.assertNotIn(self.OPAQUE_WITH_PERIOD.lower(), cached.lower())

    def test_cached_response_is_scrubbed_on_read(self) -> None:
        token = self.OPAQUE
        # An older writer cached the credential before the scrub existed.
        cache_file = self.cache_dir / "zai-v2.json"
        cache_file.write_text(json.dumps(self.normalized_payload(token)))
        with mock.patch("urllib.request.urlopen") as urlopen:
            statuses = self.statuses(token)
            urlopen.assert_not_called()
        # The old on-disk cache may still hold the value; what matters is that
        # reading it cannot export it.
        self.assert_output_clean(statuses, self.OPAQUE)

    def test_partial_credential_is_fully_removed(self) -> None:
        token = self.OPAQUE
        payload = {
            "success": True,
            "data": {
                "level": "Team",
                "limits": [
                    {"type": f"BONUS_{token}_WINDOW", "unit": 1, "percentage": 5}
                ],
            },
        }
        with mock.patch("urllib.request.urlopen", return_value=self.response(payload)):
            statuses = self.statuses(token)
        result = self.assert_output_clean(statuses, self.OPAQUE)
        self.assertEqual(result["statuses"][0]["plan"], "Team")

    def test_credential_as_a_dict_key_in_level_is_scrubbed(self) -> None:
        token = self.OPAQUE
        payload = {
            "success": True,
            "data": {
                # A malformed level object whose key is the credential; the
                # plan formatter stringifies it.
                "level": {token: "Pro"},
                "limits": [
                    {"type": "TOKENS_LIMIT", "unit": 3, "percentage": 10}
                ],
            },
        }
        with mock.patch("urllib.request.urlopen", return_value=self.response(payload)):
            statuses = self.statuses(token)
        result = self.assert_output_clean(statuses, self.OPAQUE)
        # The dict is formatted as text; only the redaction marker may remain.
        plan = result["statuses"][0]["plan"].lower()
        self.assertIn("[redacted]", plan)

    def test_lowercase_password_in_provider_error_is_scrubbed(self) -> None:
        # The actual Z.ai error path: the provider redacts its own message,
        # then fetch_one stores and serializes what is left.
        from providers import zai

        response = {
            "success": False,
            "msg": (
                "invalid token configured-key-123 other=1 "
                "password summerhouse sessionKey=abc123"
            ),
        }

        def fetch(browsers):
            with mock.patch(
                "urllib.request.urlopen", return_value=self.response(response)
            ):
                return zai.get_zai_quota(self.OPAQUE)

        provider = _Provider(
            name="Z.ai", mode="usage", fetch=fetch,
            adapt=agent_quota._adapt_zai, plan=agent_quota._plan_zai,
        )
        (status,) = agent_quota.fetch_one("zai", provider, None)
        self.assertNotIn("summerhouse", status.error)
        self.assertNotIn("abc123", status.error)
        self.assert_output_clean([status], "summerhouse", "abc123")

    def test_date_prefix_password_in_provider_error_is_scrubbed(self) -> None:
        from providers import zai

        response = {
            "success": False,
            "msg": (
                "Session 2026-04-14 other=1 "
                "password summerhouse sessionKey=abc123"
            ),
        }

        def fetch(browsers):
            with mock.patch(
                "urllib.request.urlopen", return_value=self.response(response)
            ):
                return zai.get_zai_quota(self.OPAQUE)

        provider = _Provider(
            name="Z.ai", mode="usage", fetch=fetch,
            adapt=agent_quota._adapt_zai, plan=agent_quota._plan_zai,
        )
        (status,) = agent_quota.fetch_one("zai", provider, None)
        # The date and the safe assignment survive; both credentials do not.
        self.assertIn("Session 2026-04-14", status.error)
        self.assertIn("other=1", status.error)
        self.assertNotIn("summerhouse", status.error)
        self.assertNotIn("abc123", status.error)
        self.assert_output_clean([status], "summerhouse", "abc123")

    def test_password_with_equals_in_provider_error_is_scrubbed(self) -> None:
        from providers import zai

        response = {
            "success": False,
            "msg": (
                "token expired other=1 password sunset=1234 "
                "sessionKey=abc123"
            ),
        }

        def fetch(browsers):
            with mock.patch(
                "urllib.request.urlopen", return_value=self.response(response)
            ):
                return zai.get_zai_quota(self.OPAQUE)

        provider = _Provider(
            name="Z.ai", mode="usage", fetch=fetch,
            adapt=agent_quota._adapt_zai, plan=agent_quota._plan_zai,
        )
        (status,) = agent_quota.fetch_one("zai", provider, None)
        self.assertNotIn("sunset=1234", status.error)
        self.assertIn("other=1", status.error)
        self.assertIn("sessionKey=[redacted]", status.error)
        self.assert_output_clean([status], "sunset=1234")

    def test_base64_token_in_provider_error_is_scrubbed(self) -> None:
        from providers import zai

        response = {
            "success": False,
            "msg": "invalid token abcd1234EfGh== other=1 sessionKey=abc123",
        }

        def fetch(browsers):
            with mock.patch(
                "urllib.request.urlopen", return_value=self.response(response)
            ):
                return zai.get_zai_quota(self.OPAQUE)

        provider = _Provider(
            name="Z.ai", mode="usage", fetch=fetch,
            adapt=agent_quota._adapt_zai, plan=agent_quota._plan_zai,
        )
        (status,) = agent_quota.fetch_one("zai", provider, None)
        self.assertNotIn("abcd1234EfGh==", status.error)
        self.assertIn("other=1", status.error)
        self.assertIn("sessionKey=[redacted]", status.error)
        self.assert_output_clean([status], "abcd1234EfGh==")


class DeepSeekBalancePrecisionTests(unittest.TestCase):
    """Round 3, finding 3: valid balances keep their precision."""

    def test_valid_decimals_are_not_rounded(self) -> None:
        cases = (
            ("12345.67", "12345.67"),
            ("999999.99", "999999.99"),
            ("0.12345678", "0.12345678"),
            (12345.67, "12345.67"),
        )
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(agent_quota._balance_text(value), expected)

    def test_non_finite_balances_render_as_zero(self) -> None:
        for value in ("NaN", "Infinity", "-Infinity", float("nan"), float("inf")):
            with self.subTest(value=value):
                self.assertEqual(agent_quota._balance_text(value), "0")

    def test_adapter_keeps_precision_in_metric_text(self) -> None:
        metrics = agent_quota._adapt_deepseek(
            {
                "balances": [
                    {
                        "currency": "USD",
                        "total_balance": "12345.67",
                        "granted_balance": "0.12345678",
                        "topped_up_balance": "999999.99",
                    }
                ]
            }
        )
        self.assertEqual(metrics[0].label, "USD")
        self.assertIn("12345.67 total", metrics[0].value)
        self.assertIn("0.12345678 granted", metrics[0].value)
        self.assertIn("999999.99 topped up", metrics[0].value)


class NonFinitePercentageTests(unittest.TestCase):
    """Round 3, finding 4: non-finite percentages become JSON null."""

    def status_with_pct(self, pct: object) -> ProviderStatus:
        class BadMetric:
            label = "USD"
            value = "1.0"
            reset = "—"
            is_remaining = True
            muted = False
            insufficient = False
            pool = ""

        metric = BadMetric()
        metric.pct = pct
        return ProviderStatus(
            key="deepseek", name="DeepSeek", mode="payg", metrics=[metric]
        )

    def test_non_finite_percentages_serialize_as_null(self) -> None:
        for pct in ("NaN", "Infinity", "-Infinity", "1e999", float("nan")):
            with self.subTest(pct=pct):
                payload = agent_quota._status_json([self.status_with_pct(pct)])
                metric = payload["statuses"][0]["metrics"][0]
                self.assertIsNone(metric["pct"])
                self.assertIsNone(metric["remaining"])
                # Strict JSON: the payload never contains NaN/Infinity.
                json.dumps(payload, allow_nan=False)

    def test_written_state_file_rejects_non_finite_numbers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "state.json"
            with self.assertRaises(ValueError):
                agent_quota.write_state_file(target, {"pct": float("nan")})
            self.assertFalse(target.exists())


class RecursiveRedactionTests(unittest.TestCase):
    """Second-opinion P1-a: dict keys bypass recursive redaction."""

    OPAQUE = "Synth" + "etic123" + "456789"

    def test_known_secret_in_dict_keys_is_removed(self) -> None:
        value = {self.OPAQUE: {"nested": self.OPAQUE}, "safe": 1}
        cleaned = common.redact_known_secret_json(value, self.OPAQUE)
        text = json.dumps(cleaned)
        self.assertNotIn(self.OPAQUE.lower(), text.lower())
        self.assertEqual(cleaned["safe"], 1)

    def test_pattern_redaction_covers_dict_keys(self) -> None:
        secret = "sk-abcdefgh1234"
        cleaned = agent_quota._redact_json({secret: secret, "safe": 1})
        text = json.dumps(cleaned)
        self.assertNotIn(secret, text)
        self.assertEqual(cleaned["safe"], 1)

    def test_serialized_payload_redacts_nested_metric_dict_keys(self) -> None:
        # A provider-supplied object can smuggle a credential in a key; the
        # final pass must clean it before JSON serialization.
        secret = "sk-abcdefgh1234"
        payload = agent_quota._redact_json({"level": {secret: "Pro"}})
        self.assertNotIn(secret, json.dumps(payload))


class ContextScannerTests(unittest.TestCase):
    """Round 8: iterative scanning, label chains, quoted values, date scope."""

    def test_repeated_prose_does_not_recurse(self) -> None:
        # 500 repetitions is ~7 KB, which raised RecursionError when the
        # scanner used mutual recursion.
        redacted = agent_quota.redact_secrets("token expired " * 500)
        self.assertEqual(len(redacted), 7000)

    def test_scan_work_scales_linearly(self) -> None:
        # Deterministic instrumentation of the context scanner: doubling the
        # input must at most double the scanned characters (the round-10
        # pre-fix scanner re-matched the whole suffix, which was quadratic).
        common.reset_scan_count()
        common.redact_secrets("token expired " * 1000)
        one = common.scan_char_count()
        self.assertGreater(one, 0)
        common.reset_scan_count()
        common.redact_secrets("token expired " * 2000)
        two = common.scan_char_count()
        self.assertGreater(two, one)
        self.assertLess(two, one * 2.5)

    def test_context_match_is_bounded_by_label_and_value(self) -> None:
        text = "token expired " * 2000
        match = common._CONTEXT_SECRET_RE.search(text, 0)
        self.assertLess(len(match.group(0)), 30)

    def test_redacted_clause_scan_is_linear(self) -> None:
        # Many redacted credentials with assignments inside one clause: the
        # clause end is computed once and reused, and the assignment search
        # resumes after each value, so work grows linearly.
        common.reset_scan_count()
        common.redact_secrets("token aaaa1111 other=1 " * 250)
        small = common.scan_char_count()
        self.assertGreater(small, 0)
        common.reset_scan_count()
        common.redact_secrets("token aaaa1111 other=1 " * 500)
        large = common.scan_char_count()
        self.assertGreater(large, small)
        self.assertLess(large, small * 2.5)

    def test_scan_count_is_thread_local(self) -> None:
        common.reset_scan_count()
        common.redact_secrets("token expired " * 100)
        main_count = common.scan_char_count()
        self.assertGreater(main_count, 0)
        result: dict[str, int] = {}

        def worker() -> None:
            common.reset_scan_count()
            common.redact_secrets("token expired " * 5)
            result["worker"] = common.scan_char_count()

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()
        self.assertGreater(result["worker"], 0)
        self.assertNotEqual(result["worker"], main_count)
        # The worker's reset/scan must not touch this thread's counter.
        self.assertEqual(common.scan_char_count(), main_count)

    def test_adjacent_labels_redact_the_real_value(self) -> None:
        for text in (
            "token password summerhouse",
            "Session password summerhouse",
        ):
            with self.subTest(text=text):
                redacted = agent_quota.redact_secrets("API error: " + text)
                self.assertNotIn("summerhouse", redacted)
                self.assertIn("[redacted]", redacted)

    def test_quoted_password_value_is_redacted(self) -> None:
        redacted = agent_quota.redact_secrets('API error: password "summerhouse"')
        self.assertNotIn("summerhouse", redacted)
        self.assertIn("[redacted]", redacted)

    def test_finding_two_shapes_never_reach_json_or_state_file(self) -> None:
        status = ProviderStatus(
            key="zai", name="Z.ai", mode="usage", state="auth_err",
            error=(
                "API error: token password summerhouse; "
                'Session password summerhouse; password "summerhouse"'
            ),
        )
        payload = agent_quota._status_json([status])
        text = json.dumps(payload)
        self.assertNotIn("summerhouse", text)
        self.assertIn("[redacted]", text)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "state.json"
            agent_quota.write_state_file(target, payload)
            written = target.read_text(encoding="utf-8")
        self.assertNotIn("summerhouse", written)

    def test_credential_label_with_date_is_redacted(self) -> None:
        # The date exemption is for display-name prose (Session <date>), not
        # for a credential label followed by a date.
        for text in ("access_token 2026-04-14", "key 2026-04-14"):
            with self.subTest(text=text):
                redacted = agent_quota.redact_secrets(text)
                self.assertNotIn("2026-04-14", redacted)
                self.assertIn("[redacted]", redacted)

    def test_display_label_with_date_stays_readable(self) -> None:
        self.assertEqual(
            agent_quota.redact_secrets("Session 2026-04-14"),
            "Session 2026-04-14",
        )


class ProseRedactionTests(unittest.TestCase):
    """Second-opinion P2-2 / P3-2: sessionKey and prose tails."""

    def test_session_key_assignment_is_redacted(self) -> None:
        for text in ("sessionKey=abc123", "session_key=abc123", "session-key=abc123"):
            with self.subTest(text=text):
                redacted = agent_quota.redact_secrets(text)
                self.assertNotIn("abc123", redacted)
                self.assertIn("[redacted]", redacted)

    def test_later_credential_in_the_same_clause_is_redacted(self) -> None:
        redacted = agent_quota.redact_secrets(
            "invalid token sk-abcdefgh other=1 password secret123"
        )
        self.assertNotIn("sk-abcdefgh", redacted)
        self.assertNotIn("secret123", redacted)
        self.assertIn("other=1", redacted)

    def test_date_prose_is_not_a_credential(self) -> None:
        for text in (
            "Session 2026-04-14",
            "Session 2026-04-14T10:30:00Z",
            "session 2026-04-14 10:30",
        ):
            with self.subTest(text=text):
                self.assertEqual(agent_quota.redact_secrets(text), text)

    def test_lowercase_password_values_are_redacted(self) -> None:
        # A password label names its value explicitly: no length, case or
        # digit heuristic may leave a plain lowercase word readable.
        cases = (
            ("other=1 password secret sessionKey=abc123", "secret"),
            ("other=1 password summerhouse sessionKey=abc123", "summerhouse"),
            ("Password huntergreen", "huntergreen"),
            ("passwd vowelhouse", "vowelhouse"),
        )
        for fragment, secret in cases:
            with self.subTest(fragment=fragment):
                redacted = agent_quota.redact_secrets("API error: " + fragment)
                self.assertNotIn(secret, redacted)
                self.assertIn("[redacted]", redacted)
                if "other=1" in fragment:
                    self.assertIn("other=1", redacted)

    def test_lowercase_password_does_not_reach_json_or_state_file(self) -> None:
        status = ProviderStatus(
            key="zai", name="Z.ai", mode="usage", state="auth_err",
            error=(
                "API error: invalid token sk-abcdefgh "
                "other=1 password summerhouse sessionKey=abc123"
            ),
        )
        payload = agent_quota._status_json([status])
        text = json.dumps(payload)
        self.assertNotIn("summerhouse", text)
        self.assertIn("other=1", text)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "state.json"
            agent_quota.write_state_file(target, payload)
            written = target.read_text(encoding="utf-8")
        self.assertNotIn("summerhouse", written)

    def test_password_values_with_equals_are_redacted(self) -> None:
        # An explicitly labeled password may contain an equals sign; only a
        # following `name=` assignment is not part of the value.
        for value in ("summerhouse==", "sunset=1234"):
            with self.subTest(value=value):
                redacted = agent_quota.redact_secrets(
                    "API error: token expired other=1 password "
                    f"{value} sessionKey=abc123"
                )
                self.assertNotIn(value, redacted)
                self.assertIn("other=1", redacted)
                self.assertIn("sessionKey=[redacted]", redacted)

    def test_password_with_equals_does_not_reach_json_or_state_file(self) -> None:
        status = ProviderStatus(
            key="zai", name="Z.ai", mode="usage", state="auth_err",
            error=(
                "API error: token expired other=1 "
                "password sunset=1234 sessionKey=abc123"
            ),
        )
        payload = agent_quota._status_json([status])
        text = json.dumps(payload)
        self.assertNotIn("sunset=1234", text)
        self.assertIn("other=1", payload["statuses"][0]["error"])
        self.assertIn("sessionKey=[redacted]", text)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "state.json"
            agent_quota.write_state_file(target, payload)
            written = target.read_text(encoding="utf-8")
        self.assertNotIn("sunset=1234", written)

    def test_bare_prose_values_with_equals_are_redacted(self) -> None:
        # Base64 tokens often end in '=' or '=='; an equals sign inside a
        # bare prose value is part of the credential, not an assignment.
        cases = (
            ("API error: invalid token abc123=", "abc123="),
            ("API error: token abc=def", "abc=def"),
            ("API error: invalid token abcd1234EfGh==", "abcd1234EfGh=="),
        )
        for text, secret in cases:
            with self.subTest(secret=secret):
                redacted = agent_quota.redact_secrets(text)
                self.assertNotIn(secret, redacted)
                self.assertIn("[redacted]", redacted)
        kept = agent_quota.redact_secrets(
            "API error: invalid token abcd1234EfGh== other=1"
        )
        self.assertNotIn("abcd1234EfGh==", kept)
        self.assertIn("other=1", kept)

    def test_equals_and_base64_tokens_do_not_reach_json_or_state_file(self) -> None:
        for secret in ("abc123=", "abc=def", "abcd1234EfGh=="):
            with self.subTest(secret=secret):
                status = ProviderStatus(
                    key="zai", name="Z.ai", mode="usage", state="auth_err",
                    error=f"API error: invalid token {secret} other=1",
                )
                payload = agent_quota._status_json([status])
                text = json.dumps(payload)
                self.assertNotIn(secret, text)
                self.assertIn("other=1", payload["statuses"][0]["error"])
                with tempfile.TemporaryDirectory() as directory:
                    target = Path(directory) / "state.json"
                    agent_quota.write_state_file(target, payload)
                    written = target.read_text(encoding="utf-8")
                self.assertNotIn(secret, written)

    def test_date_prefix_does_not_hide_a_later_password(self) -> None:
        redacted = agent_quota.redact_secrets(
            "API error: Session 2026-04-14 other=1 "
            "password summerhouse sessionKey=abc123"
        )
        self.assertIn("Session 2026-04-14", redacted)
        self.assertIn("other=1", redacted)
        self.assertNotIn("summerhouse", redacted)
        self.assertNotIn("abc123", redacted)

    def test_expired_token_prose_does_not_hide_a_later_password(self) -> None:
        redacted = agent_quota.redact_secrets(
            "API error: token expired other=1 "
            "password summerhouse sessionKey=abc123"
        )
        self.assertIn("token expired", redacted)
        self.assertIn("other=1", redacted)
        self.assertNotIn("summerhouse", redacted)
        self.assertNotIn("abc123", redacted)

    def test_date_prefix_password_is_absent_from_json_and_state_file(self) -> None:
        status = ProviderStatus(
            key="zai", name="Z.ai", mode="usage", state="auth_err",
            error=(
                "API error: Session 2026-04-14 other=1 "
                "password summerhouse sessionKey=abc123"
            ),
        )
        payload = agent_quota._status_json([status])
        text = json.dumps(payload)
        error = payload["statuses"][0]["error"]
        self.assertIn("Session 2026-04-14", error)
        self.assertIn("other=1", error)
        self.assertNotIn("summerhouse", text)
        self.assertNotIn("abc123", text)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "state.json"
            agent_quota.write_state_file(target, payload)
            written = target.read_text(encoding="utf-8")
        self.assertNotIn("summerhouse", written)
        self.assertNotIn("abc123", written)


class DecimalBoundTests(unittest.TestCase):
    """Second-opinion P1-b: a huge Decimal exponent must not exhaust memory."""

    def test_huge_exponents_render_none(self) -> None:
        for value in ("1e10000", "1e-10000", "9" * 2000):
            with self.subTest(value=value[:12]):
                self.assertIsNone(common.decimal_text(value))

    def test_zero_with_a_large_exponent_renders_zero(self) -> None:
        self.assertEqual(common.decimal_text("0E-10000"), "0")

    def test_normal_values_still_keep_precision(self) -> None:
        self.assertEqual(common.decimal_text("12345.67"), "12345.67")
        self.assertEqual(common.decimal_text("0.12345678"), "0.12345678")


class CacheWriteFailureTests(unittest.TestCase):
    """Second-opinion P2-1: a failed cache write reports the fetch time."""

    def setUp(self) -> None:
        import time as _time

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cache_dir = Path(self._tmp.name)
        self._patch = mock.patch.object(common, "CACHE_DIR", self.cache_dir)
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.addCleanup(common.take_cache_events)
        self._time = _time

    def test_failed_write_keeps_the_fetch_time(self) -> None:
        cache_file = self.cache_dir / "write-failure-probe.json"
        cache_file.write_text(json.dumps({"old": True}))
        old = self._time.time() - 3600
        os.utime(cache_file, (old, old))
        # Main's cache writer opens the file with os.open(O_CREAT, 0600), so a
        # read-only file is tightened and overwritten. Fail the open itself to
        # exercise the write-failure path.
        real_open = os.open

        def deny_cache_open(path, *args, **kwargs):
            if Path(path) == cache_file:
                raise OSError(13, "Permission denied")
            return real_open(path, *args, **kwargs)

        err = io.StringIO()
        with mock.patch.object(common.os, "open", deny_cache_open), \
                contextlib.redirect_stderr(err):
            data = common.get_cached_or_fetch(
                "write-failure-probe", lambda: {"fresh": True}, ttl=0
            )
        self.assertEqual(data, {"fresh": True})
        events = common.take_cache_events()
        self.assertEqual(events[-1].name, "write-failure-probe")
        self.assertLess(abs(self._time.time() - events[-1].mtime), 5)
        self.assertIn("could not write cache", err.getvalue())


class PlatformImportTests(unittest.TestCase):
    """Second-opinion P2-4: non-POSIX platforms must still import the CLI."""

    ROOT = Path(__file__).resolve().parent.parent

    def run_python(self, code: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(self.ROOT), capture_output=True, text=True, timeout=30,
        )

    def test_import_succeeds_without_fcntl(self) -> None:
        result = self.run_python(
            "import sys; sys.modules['fcntl'] = None; import agent_quota; print('ok')"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ok", result.stdout)

    def test_lock_reports_a_controlled_error_without_fcntl(self) -> None:
        code = (
            "import sys, tempfile, pathlib\n"
            "sys.modules['fcntl'] = None\n"
            "import agent_quota\n"
            "with tempfile.TemporaryDirectory() as d:\n"
            "    try:\n"
            "        with agent_quota.state_writer_lock(pathlib.Path(d) / 'state.json'):\n"
            "            pass\n"
            "    except agent_quota.StateWriteError:\n"
            "        print('controlled')\n"
        )
        result = self.run_python(code)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("controlled", result.stdout)


class AccountCardContractTests(unittest.TestCase):
    """Post-merge contract: multi-account cards keep freshness and identities."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cache_dir = Path(self._tmp.name)
        self._patch = mock.patch.object(common, "CACHE_DIR", self.cache_dir)
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.addCleanup(common.take_cache_events)

    def fetch_accounts(self, key: str, cache_name: str, items: list[dict]) -> list:
        def fetch(browsers):
            return common.get_cached_or_fetch(cache_name, lambda: items, ttl=120)

        provider = cache_provider(key, key.title(), fetch)
        return agent_quota.fetch_one(key, provider, None)

    def test_codex_account_cards_keep_freshness_and_identity_account(self) -> None:
        items = [
            {
                "identity": {
                    "plan": "Work",
                    "account": True,
                    "workspace_id": "fp:aaa",
                    "key_fingerprint": "fp:aaa",
                    "account_title": "Work",
                    "credential_digest": "d1",
                    "source": "codex.conf",
                }
            },
            {
                "identity": {
                    "plan": "Personal",
                    "account": True,
                    "workspace_id": "fp:bbb",
                    "key_fingerprint": "fp:bbb",
                    "account_title": "Personal",
                    "credential_digest": "d2",
                    "source": "codex.conf",
                }
            },
        ]
        statuses = self.fetch_accounts("codex", "codex:conf", items)
        self.assertEqual(len(statuses), 2)
        payload = agent_quota._status_json(statuses)
        for card, fingerprint, title in zip(
            payload["statuses"], ("fp:aaa", "fp:bbb"), ("Work", "Personal")
        ):
            self.assertEqual(card["workspace_id"], fingerprint)
            self.assertEqual(card["key_fingerprint"], fingerprint)
            self.assertIs(card["account"], True)
            self.assertIs(card["identity"]["account"], True)
            self.assertEqual(card["identity"]["account_title"], title)
            # credential_digest is an internal cache id, not exported.
            self.assertNotIn("credential_digest", card["identity"])
            self.assertIsNotNone(card["freshness"])
            self.assertEqual(card["freshness"]["file"], "codex:conf.json")
            self.assertEqual(card["freshness"]["ttl_seconds"], 120)
            self.assertFalse(card["freshness"]["stale"])

    def test_claude_account_cards_keep_freshness_and_fingerprint_identity(self) -> None:
        items = [
            {
                "identity": {
                    "plan": "Claude",
                    "workspace_id": "fp:c1",
                    "key_fingerprint": "fp:c1",
                    "source": "session key",
                }
            },
            {
                "identity": {
                    "plan": "Claude 2",
                    "workspace_id": "fp:c2",
                    "key_fingerprint": "fp:c2",
                    "source": "session key",
                }
            },
        ]
        statuses = self.fetch_accounts("claude", "claude-accounts", items)
        self.assertEqual(len(statuses), 2)
        payload = agent_quota._status_json(statuses)
        for card, fingerprint in zip(
            payload["statuses"], ("fp:c1", "fp:c2")
        ):
            self.assertEqual(card["workspace_id"], fingerprint)
            self.assertEqual(card["key_fingerprint"], fingerprint)
            self.assertIs(card["account"], False)
            self.assertNotIn("account", card["identity"])
            self.assertEqual(card["identity"]["workspace_id"], fingerprint)
            self.assertEqual(card["identity"]["key_fingerprint"], fingerprint)
            self.assertIsNotNone(card["freshness"])
            self.assertEqual(card["freshness"]["file"], "claude-accounts.json")
            self.assertEqual(card["freshness"]["ttl_seconds"], 120)


class FreshnessTests(unittest.TestCase):
    """Finding 4: freshness comes from the cache the fetch actually used."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cache_dir = Path(self._tmp.name)
        self._patch = mock.patch.object(common, "CACHE_DIR", self.cache_dir)
        self._patch.start()
        self.addCleanup(self._patch.stop)
        self.addCleanup(common.take_cache_events)

    def write_cache(self, name: str, age: float) -> Path:
        path = self.cache_dir / f"{name}.json"
        path.write_text(json.dumps({"data": name}))
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))
        return path

    def fetch_with_cache(self, key: str, cache_name: str, ttl: int,
                         ttl_for=None, policy_ttl=None) -> ProviderStatus:
        def fetch(browsers):
            return common.get_cached_or_fetch(
                cache_name, lambda: {"data": cache_name}, ttl=ttl,
                ttl_for=ttl_for, policy_ttl=policy_ttl,
            )

        providers = {key: cache_provider(key, key.title(), fetch)}
        (status,) = agent_quota.fetch_one(key, providers[key], None)
        return status

    def test_records_the_actual_file_and_effective_ttl(self) -> None:
        self.write_cache("gemini", age=75)
        status = self.fetch_with_cache("gemini", "gemini", ttl=120)
        self.assertEqual(status.cache.path.name, "gemini.json")
        self.assertEqual(status.cache.ttl, 120)
        # 75 s old is valid under the real 120 s policy, even though the old
        # glob-based code assumed the shared 60 s TTL and called it stale.
        freshness = agent_quota._freshness_json(status.cache, now=status.cache.mtime + 75)
        self.assertEqual(freshness["ttl_seconds"], 120)
        self.assertFalse(freshness["stale"])
        stale = agent_quota._freshness_json(status.cache, now=status.cache.mtime + 130)
        self.assertTrue(stale["stale"])

    def test_go_error_ttl_is_fifteen_seconds(self) -> None:
        self.write_cache("go", age=5)
        status = self.fetch_with_cache("go", "go", ttl=120, ttl_for=lambda data: 15)
        self.assertEqual(status.cache.ttl, 15)

    def test_forced_refresh_keeps_the_policy_ttl(self) -> None:
        self.write_cache("zen-balance", age=1)
        status = self.fetch_with_cache(
            "zen", "zen-balance", ttl=0, policy_ttl=120
        )
        self.assertEqual(status.cache.ttl, 120)
        self.assertEqual(status.cache.path.name, "zen-balance.json")

    def test_browser_scoped_cache_is_not_confused_with_another_browser(self) -> None:
        self.write_cache("claude:chrome", age=1)
        self.write_cache("claude:firefox", age=90)
        status = self.fetch_with_cache("claude", "claude:firefox", ttl=60)
        # The old glob picked the newest file of any browser; the fetch event
        # pins the file this run actually read.
        self.assertEqual(status.cache.path.name, "claude:firefox.json")
        freshness = agent_quota._freshness_json(status.cache, now=status.cache.mtime + 90)
        self.assertTrue(freshness["stale"])

    def test_auxiliary_user_cache_is_ignored(self) -> None:
        self.write_cache("copilot_user", age=1)
        self.write_cache("copilot", age=120)

        def fetch(browsers):
            common.get_cached_or_fetch(
                "copilot_user", lambda: {"login": "ada"}, ttl=3600
            )
            return common.get_cached_or_fetch(
                "copilot", lambda: {"used": 1}, ttl=60
            )

        provider = cache_provider("copilot", "Copilot", fetch)
        (status,) = agent_quota.fetch_one("copilot", provider, None)
        self.assertEqual(status.cache.name, "copilot")
        self.assertEqual(status.cache.path.name, "copilot.json")
        self.assertEqual(status.cache.ttl, 60)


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
        snapshot_a = {
            "writer": "a",
            "statuses": [
                {"key": f"a{i}", "metrics": [{"label": f"l{i}", "remaining": i * 1.5}]}
                for i in range(50)
            ],
        }
        snapshot_b = {
            "writer": "b",
            "statuses": [
                {"key": f"b{i}", "metrics": [{"label": f"m{i}", "remaining": i * 2.5}]}
                for i in range(50)
            ],
        }
        agent_quota.write_state_file(target, snapshot_a)

        stop = threading.Event()
        writer_errors: list[BaseException] = []
        writer_counts = {"a": 0, "b": 0}
        seen = {"a": 0, "b": 0, "unknown": 0}
        read_errors: list[BaseException] = []
        expected = (snapshot_a, snapshot_b)

        def writer(marker: str, payload: dict) -> None:
            try:
                for _ in range(200):
                    agent_quota.write_state_file(target, payload)
                    writer_counts[marker] += 1
            except BaseException as exc:  # surface any writer failure
                writer_errors.append(exc)

        def reader() -> None:
            while not stop.is_set():
                try:
                    payload = json.loads(target.read_text(encoding="utf-8"))
                    if payload == snapshot_a:
                        seen["a"] += 1
                    elif payload == snapshot_b:
                        seen["b"] += 1
                    else:
                        seen["unknown"] += 1
                except Exception as exc:  # a torn or missing read
                    read_errors.append(exc)

        writers = [
            threading.Thread(target=writer, args=("a", snapshot_a)),
            threading.Thread(target=writer, args=("b", snapshot_b)),
        ]
        readers = [threading.Thread(target=reader) for _ in range(4)]
        for thread in writers + readers:
            thread.start()
        for thread in writers:
            thread.join()
        stop.set()
        for thread in readers:
            thread.join()

        self.assertEqual(writer_errors, [])
        self.assertEqual(writer_counts, {"a": 200, "b": 200})
        self.assertGreater(seen["a"], 0, "readers never saw writer a's snapshot")
        self.assertGreater(seen["b"], 0, "readers never saw writer b's snapshot")
        self.assertEqual(seen["unknown"], 0, "a reader saw a payload never written")
        self.assertEqual(read_errors, [], "a reader saw partial content")
        # The final file is one of the complete snapshots, not a mixture.
        self.assertIn(json.loads(target.read_text()), expected)


class WriterLockTests(unittest.TestCase):
    """Finding 5: a second writer must not race the first."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.directory = Path(self._tmp.name)
        self.target = self.directory / "state.json"

    def test_lock_is_exclusive_within_a_process(self) -> None:
        with agent_quota.state_writer_lock(self.target):
            with self.assertRaises(StateWriteError) as ctx:
                with agent_quota.state_writer_lock(self.target):
                    pass
        self.assertIn("another agent-quota writer", str(ctx.exception))
        lock = self.directory / "state.json.lock"
        self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o600)

    def test_lock_is_released_after_use(self) -> None:
        with agent_quota.state_writer_lock(self.target):
            pass
        # Same process, fresh open: must succeed once the first fd is closed.
        with agent_quota.state_writer_lock(self.target):
            pass

    def test_one_shot_refuses_when_locked(self) -> None:
        with agent_quota.state_writer_lock(self.target):
            code, _, err = run_main(["--write-state", str(self.target)])
        self.assertEqual(code, 2)
        self.assertIn("another agent-quota writer", err)
        self.assertFalse(self.target.exists())

    def test_loop_refuses_when_locked(self) -> None:
        providers = agent_quota._build_providers()
        with agent_quota.state_writer_lock(self.target):
            with self.assertRaises(StateWriteError):
                agent_quota.run_state_loop(
                    str(self.target), providers, None, None, 1,
                    stop=lambda: True,
                )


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
        code, _, _ = run_main(["--write-state", str(target)])
        self.assertEqual(code, 0)
        _, json_out, _ = run_main(["--json"])
        written = json.loads(target.read_text())
        printed = json.loads(json_out)
        # Same contract for both surfaces, up to the build instant: drop the
        # two timestamps, compare everything else field by field.
        del written["generated_at"], written["updated_at"]
        del printed["generated_at"], printed["updated_at"]
        self.assertEqual(written, printed)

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

    def test_directory_and_empty_state_paths_are_controlled_errors(self) -> None:
        for path in (".", "/", ""):
            with self.subTest(path=path):
                code, out, err = run_main(["--write-state", path])
                self.assertEqual(code, 2, err)
                self.assertIn("cannot write state file", err)
                self.assertIn("not a state file path", err)
                self.assertEqual(out, "")

    def test_write_state_file_rejects_a_directory_target(self) -> None:
        with self.assertRaises(StateWriteError) as ctx:
            agent_quota.write_state_file(".", {})
        self.assertIn("not a state file path", str(ctx.exception))


class FakeClock:
    """Monotonic clock plus a sleeper, advanced only by recorded work."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += max(0.0, seconds)


class StateLoopTests(unittest.TestCase):
    """Finding 5 and 6: fixed cadence, retry, and real write attempts."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.target = Path(self._tmp.name) / "state.json"
        self.clock = FakeClock()

    def run_loop(self, *, fetch_cost: float = 0.0, interval: int = 60,
                 write_failures: int = 0, rounds: int = 2):
        """Run the loop for `rounds` write attempts with a fake clock.

        Returns (code, write_attempts, stderr, sleeps).
        """
        attempts: list[dict] = []
        failures = {"left": write_failures}
        real_write = agent_quota.write_state_file

        def fetch(*args, **kwargs):
            self.clock.now += fetch_cost
            return [ProviderStatus(key="claude", name="Claude", mode="usage")]

        def write_state_file(path, payload):
            self.clock.now += 1.0  # writing costs time too
            attempts.append(payload)
            if failures["left"] > 0:
                failures["left"] -= 1
                raise StateWriteError(f"{path}: injected failure")
            real_write(path, payload)

        providers = agent_quota._build_providers()
        err = io.StringIO()

        def stop() -> bool:
            return len(attempts) >= rounds

        with mock.patch.object(agent_quota, "fetch_all", fetch), \
                mock.patch.object(agent_quota, "write_state_file", write_state_file), \
                contextlib.redirect_stderr(err):
            code = agent_quota.run_state_loop(
                str(self.target), providers, None, None, interval,
                stop=stop, clock=self.clock.clock, sleeper=self.clock.sleep,
            )
        return code, len(attempts), err.getvalue(), self.clock.sleeps

    def test_loop_writes_every_round(self) -> None:
        code, attempts, _, _ = self.run_loop(rounds=3)
        self.assertEqual(code, 0)
        self.assertEqual(attempts, 3)  # not one write, as the old tests allowed
        self.assertTrue(self.target.exists())

    def test_loop_schedules_from_a_fixed_deadline(self) -> None:
        # Fetch takes 10 s and writing 1 s. With --interval 60 the start of
        # each round stays 60 s apart: sleep 49, not the full 60 plus work.
        code, attempts, _, sleeps = self.run_loop(
            fetch_cost=10.0, interval=60, rounds=3
        )
        self.assertEqual(code, 0)
        self.assertEqual(attempts, 3)
        self.assertEqual(sleeps, [49.0, 49.0])

    def test_loop_skips_missed_deadlines(self) -> None:
        # A 70 s fetch overruns the first 60 s deadline. The loop skips the
        # missed slot and waits for the next one instead of bursting.
        code, attempts, _, sleeps = self.run_loop(
            fetch_cost=70.0, interval=60, rounds=2
        )
        self.assertEqual(code, 0)
        self.assertEqual(attempts, 2)
        self.assertEqual(sleeps, [49.0])

    def test_failed_write_is_reported_once_and_retried(self) -> None:
        # Three rounds: two failures then success. The warning appears once,
        # every attempt is made, and the final file exists.
        code, attempts, err, _ = self.run_loop(
            rounds=3, write_failures=2
        )
        self.assertEqual(code, 0)
        self.assertEqual(attempts, 3)
        self.assertEqual(err.count("cannot write state file"), 1)
        self.assertTrue(self.target.exists())

    def test_failed_write_is_retried_until_success(self) -> None:
        code, attempts, err, _ = self.run_loop(
            rounds=2, write_failures=1
        )
        self.assertEqual(code, 0)
        self.assertEqual(attempts, 2)
        self.assertEqual(err.count("cannot write state file"), 1)
        self.assertEqual(
            json.loads(self.target.read_text())["statuses"][0]["key"], "claude"
        )


class ExampleConsumerTests(unittest.TestCase):
    """Findings 2 and 3: the waybar example emits one line and read-time age."""

    SCRIPT = Path(__file__).resolve().parent.parent / "examples" / "waybar" / "agent-quota-waybar.sh"

    def setUp(self) -> None:
        if shutil.which("jq") is None:
            self.skipTest("jq is not installed")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = Path(self._tmp.name) / "state.json"

    def run_script(self, **env_extra: str) -> subprocess.CompletedProcess:
        env = dict(os.environ, AGENT_QUOTA_STATE=str(self.state), **env_extra)
        return subprocess.run(
            ["/bin/sh", str(self.SCRIPT)],
            capture_output=True, text=True, env=env, timeout=10,
        )

    def one_line_payload(self, result: subprocess.CompletedProcess) -> dict:
        # Waybar parses each output line on its own: exactly one line, and it
        # must be valid JSON by itself.
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(len(lines), 1, f"not one line: {result.stdout!r}")
        self.assertTrue(lines[0].strip(), "empty module payload")
        return json.loads(lines[0])

    def write_sample(self, generated_at: str | None = None,
                     age: float = 5.0, ttl: int = 60,
                     worst_state: str = "critical") -> None:
        agent_quota.write_state_file(self.state, {
            "schema_version": 1,
            "generated_at": generated_at or datetime.now(timezone.utc).isoformat(),
            "statuses": [
                {
                    "key": "claude", "name": "Claude", "state": "ok",
                    "freshness": {"age_seconds": age, "ttl_seconds": ttl},
                    "metrics": [
                        {"label": "5h", "remaining": 72.0, "state": "ok"},
                        {"label": "7d", "remaining": 8.0, "state": worst_state},
                    ],
                },
                {
                    "key": "zen", "name": "OpenCode Zen", "state": "ok",
                    "freshness": {"age_seconds": age, "ttl_seconds": ttl},
                    "metrics": [{"label": "Balance", "remaining": None, "state": "ok"}],
                },
            ],
        })

    def test_reports_worst_metric_and_class_on_one_line(self) -> None:
        self.write_sample()
        payload = self.one_line_payload(self.run_script())
        self.assertEqual(payload["text"], "Claude 7d 8%")
        self.assertEqual(payload["class"], "critical")
        self.assertIn("Claude 5h: 72% (ok)", payload["tooltip"])

    def test_stopped_writer_is_detected_despite_fresh_cache_ages(self) -> None:
        # The recorded cache age is small (fresh snapshot), but generated_at is
        # old: the writer stopped, so the module must go stale. The old script
        # read only the frozen age and stayed green forever.
        self.write_sample(generated_at="2020-01-01T00:00:00+00:00", age=1.0)
        payload = self.one_line_payload(self.run_script())
        self.assertEqual(payload["class"], "warning")
        self.assertIn("stale", payload["text"])

    def test_stale_provider_data_is_warning(self) -> None:
        self.write_sample(age=120.0, ttl=60, worst_state="ok")
        payload = self.one_line_payload(self.run_script())
        self.assertEqual(payload["class"], "warning")
        self.assertIn("stale provider data", payload["tooltip"])

    def test_all_providers_failed_is_an_error_not_ok(self) -> None:
        agent_quota.write_state_file(self.state, {
            "schema_version": 1,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "statuses": [
                {
                    "key": "claude", "name": "Claude", "state": "auth_err",
                    "error": "401 no cookie", "metrics": [],
                },
                {
                    "key": "codex", "name": "Codex", "state": "net_err",
                    "error": "timed out", "metrics": [],
                },
            ],
        })
        payload = self.one_line_payload(self.run_script())
        self.assertEqual(payload["class"], "critical")
        self.assertIn("error", payload["text"])
        self.assertIn("Claude: auth_err: 401 no cookie", payload["tooltip"])
        self.assertIn("Codex: net_err: timed out", payload["tooltip"])

    def test_failed_provider_appears_in_tooltip_with_metrics(self) -> None:
        self.write_sample()
        raw = json.loads(self.state.read_text())
        raw["statuses"].append({
            "key": "codex", "name": "Codex", "state": "auth_err",
            "error": "401 no cookie", "metrics": [],
        })
        agent_quota.write_state_file(self.state, raw)
        payload = self.one_line_payload(self.run_script())
        self.assertEqual(payload["class"], "critical")
        self.assertIn("Claude 7d 8%", payload["text"])
        self.assertIn("Codex: auth_err: 401 no cookie", payload["tooltip"])

    def test_missing_state_file_is_valid_json_for_odd_paths(self) -> None:
        odd = Path(self._tmp.name) / 'weird"name\\state.json'
        result = subprocess.run(
            ["/bin/sh", str(self.SCRIPT)],
            capture_output=True, text=True,
            env=dict(os.environ, AGENT_QUOTA_STATE=str(odd)),
            timeout=10,
        )
        payload = self.one_line_payload(result)
        self.assertEqual(payload["class"], "critical")
        self.assertIn(str(odd), payload["tooltip"])


if __name__ == "__main__":
    unittest.main()
