"""Unit tests for the local Agent Quota settings server.

The HTTP layer is exercised manually against a temporary GSettings backend;
these tests cover the security-sensitive helpers: credential-file parsing,
write-only secret storage, layout validation, and metadata parsing.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import re
import stat
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree

REPO = Path(__file__).resolve().parent.parent
SERVER_PATH = REPO / "gnome-shell-extension" / "settings_server.py"

spec = importlib.util.spec_from_file_location("agent_quota_settings_server", SERVER_PATH)
server = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(server)
# settings_server puts the directory holding toml_edit.py on sys.path itself,
# which is also what makes it importable from a checkout.
toml_edit = importlib.import_module("toml_edit")
go_accounts = importlib.import_module("go_accounts")
claude_accounts = importlib.import_module("claude_accounts")
codex_accounts = importlib.import_module("codex_accounts")
gemini_accounts = importlib.import_module("gemini_accounts")
common = importlib.import_module("common")

_HOME = tempfile.TemporaryDirectory()
# The lock directory comes from the home directory (XDG_CACHE_HOME is ignored),
# so redirect HOME; XDG_CACHE_HOME points elsewhere to prove it plays no part.
_CACHE_PATCH = mock.patch.dict(
    os.environ,
    {"HOME": _HOME.name, "XDG_CACHE_HOME": os.path.join(_HOME.name, "xdg-cache-ignored")},
)


_CACHE_DIR_PATCH = mock.patch.object(
    common, "CACHE_DIR", Path(_HOME.name) / ".cache" / "agent-quota"
)


def setUpModule() -> None:
    # Lock files live under ~/.cache; keep tests out of the real one.
    _CACHE_PATCH.start()
    _CACHE_DIR_PATCH.start()


def tearDownModule() -> None:
    _CACHE_DIR_PATCH.stop()
    _CACHE_PATCH.stop()
    _HOME.cleanup()


PROVIDERS = [
    {
        "id": "copilot",
        "title": "GitHub Copilot",
        "secret": {"key": "GITHUB_TOKEN", "label": "GitHub personal access token"},
    },
    {
        "id": "zai",
        "title": "Z.ai",
        "secret": {"key": "ZAI_TOKEN", "label": "API token"},
    },
]


class AssignmentTests(unittest.TestCase):
    """The credential-file helpers live in toml_edit and are shared with the CLI."""

    def test_last_assignment_wins(self) -> None:
        contents = "GITHUB_TOKEN=old\nOTHER=x\nGITHUB_TOKEN = new  \n"
        self.assertEqual(toml_edit.find_secret_value(contents, "GITHUB_TOKEN"), "new")

    def test_upsert_replaces_duplicates_and_preserves_other_lines(self) -> None:
        contents = "# comment\nA=1\nGITHUB_TOKEN=old\nB=2\nGITHUB_TOKEN=older\n"
        updated = toml_edit.upsert_secret_value(contents, "GITHUB_TOKEN", "new")
        self.assertEqual(updated.count("GITHUB_TOKEN="), 1)
        self.assertIn("A=1", updated)
        self.assertIn("B=2", updated)
        self.assertIn("GITHUB_TOKEN=new", updated)
        self.assertNotIn("old", updated)

    def test_upsert_appends_to_empty_file(self) -> None:
        self.assertEqual(toml_edit.upsert_secret_value("", "ZAI_TOKEN", "abc"), "ZAI_TOKEN=abc\n")

    def test_the_server_keeps_no_copy_of_the_helpers(self) -> None:
        for name in ("read_assignment", "upsert_assignment", "split_config_lines"):
            self.assertFalse(hasattr(server, name), name)


class MetadataTests(unittest.TestCase):
    def test_metric_options_group_and_dedupe(self) -> None:
        grouped = server.metric_options(["claude:5h", "claude:7d", "claude:5h", "bad", "codex:5h"])
        self.assertEqual(grouped["claude"], ["5h", "7d"])
        self.assertEqual(grouped["codex"], ["5h"])

    def test_workspace_options_ignore_invalid_json(self) -> None:
        options = server.workspace_options([
            json.dumps({"id": "ws-1", "label": "Business"}),
            "not-json",
            json.dumps({"id": "", "label": "ignored"}),
            json.dumps({"id": "ws-1", "label": "duplicate"}),
        ])
        self.assertEqual(options, [{"id": "ws-1", "label": "Business"}])


class LayoutValidationTests(unittest.TestCase):
    def test_layout_is_normalized_and_unknown_fields_are_dropped(self) -> None:
        raw = server.validate_layout({
            "version": 99,
            "columns": 3,
            "providers": [{
                "id": "copilot",
                "gaugeColumns": 2,
                "order": ["5h", "7d"],
                "col": 1,
                "row": 2,
                "w": 99,
                "h": 99,
                "unknown": True,
            }],
        }, {"copilot"})
        layout = json.loads(raw)
        self.assertEqual(layout["version"], 1)
        self.assertEqual(layout["columns"], 3)
        self.assertNotIn("w", layout["providers"][0])
        self.assertNotIn("unknown", layout["providers"][0])

    def test_layout_keeps_custom_card_titles_and_drops_empty_ones(self) -> None:
        raw = server.validate_layout({"columns": 3, "providers": [
            {"id": "copilot", "gaugeColumns": 1, "order": [], "title": "  Work\nCopilot  "},
            {"id": "codex", "gaugeColumns": 1, "order": [], "title": "   "},
        ]}, {"copilot", "codex"})
        providers = json.loads(raw)["providers"]
        self.assertEqual(providers[0]["title"], "Work Copilot")
        # An empty override is not stored: the card keeps its derived label.
        self.assertNotIn("title", providers[1])

    def test_custom_card_title_stays_a_single_trimmed_line_at_any_length(self) -> None:
        # The page normalizes the same value, so both sides must agree: no
        # trailing space, no doubled space, at the bound and below it.  A lone
        # surrogate is rejected outright (see the invalid-title test); the page
        # drops it before saving, so the server never sees one here.
        for text, expected in (("a" * 118 + "  b", "a" * 118 + " b"),):
            with self.subTest(text=text):
                raw = server.validate_layout({"columns": 3, "providers": [
                    {"id": "copilot", "gaugeColumns": 1, "order": [], "title": text}]},
                    {"copilot"})
                self.assertEqual(json.loads(raw)["providers"][0]["title"], expected)

    def test_layout_rejects_invalid_custom_card_titles(self) -> None:
        # The settings page normalises the same value, so both bounds must match.
        match = re.search(
            r"MAX_CARD_TITLE_LENGTH\s*=\s*(\d+);",
            (REPO / "gnome-shell-extension" / "layout-model.js").read_text(),
        )
        self.assertIsNotNone(match)
        self.assertEqual(int(match.group(1)), server.MAX_CARD_TITLE_LENGTH)
        for title in (12, ["work"], "\ud83d", "x" * (server.MAX_CARD_TITLE_LENGTH + 1)):
            with self.subTest(title=title):
                with self.assertRaises(ValueError):
                    server.validate_layout({"columns": 3, "providers": [
                        {"id": "copilot", "gaugeColumns": 1, "order": [], "title": title}]}, {"copilot"})

    def test_custom_card_title_length_counts_code_points(self) -> None:
        emoji = "\U0001F600"
        at_limit = emoji * server.MAX_CARD_TITLE_LENGTH
        raw = server.validate_layout({"columns": 3, "providers": [
            {"id": "copilot", "gaugeColumns": 1, "order": [], "title": at_limit}]}, {"copilot"})
        self.assertEqual(json.loads(raw)["providers"][0]["title"], at_limit)
        with self.assertRaises(ValueError):
            server.validate_layout({"columns": 3, "providers": [
                {"id": "copilot", "gaugeColumns": 1, "order": [],
                 "title": at_limit + emoji}]}, {"copilot"})

    def test_layout_rejects_unknown_provider(self) -> None:
        with self.assertRaises(ValueError):
            server.validate_layout({"columns": 3, "providers": [{"id": "nope", "gaugeColumns": 1, "order": []}]}, {"copilot"})

    def test_layout_accepts_per_workspace_ids_of_known_providers(self) -> None:
        ids = ["codex:ws-1", "codex:#2", "codex:ws-1#2", "codex:org_A.b@c"]
        raw = server.validate_layout({"columns": 3, "providers": [
            {"id": identifier, "gaugeColumns": 2, "order": ["5h"], "col": 1, "row": 0}
            for identifier in ids
        ]}, {"codex"})
        self.assertEqual([item["id"] for item in json.loads(raw)["providers"]], ids)

    def test_layout_rejects_bad_workspace_ids(self) -> None:
        for identifier in ("codex:", "other:ws", ":ws", "codex:a b", "codex:a/b", "codex:" + "x" * 65, "codexx", "codex:\n"):
            with self.subTest(identifier=identifier):
                with self.assertRaises(ValueError):
                    server.validate_layout({"columns": 3, "providers": [
                        {"id": identifier, "gaugeColumns": 1, "order": []}]}, {"codex"})

    def test_workspace_ids_keep_row_col_validation(self) -> None:
        with self.assertRaises(ValueError):
            server.validate_layout({"columns": 3, "providers": [
                {"id": "codex:ws", "gaugeColumns": 1, "order": [], "row": server.MAX_LAYOUT_ROW + 1}]}, {"codex"})

    def test_row_limit_matches_the_layout_model_grid(self) -> None:
        # layout-model.js packs into MAX_GRID_ROWS rows, so rows up to there
        # must be saveable (a tall stack of workspace cards).
        self.assertEqual(server.MAX_LAYOUT_ROW, 1000)
        for row, accepted in ((0, True), (1000, True), (1001, False), (-1, False)):
            with self.subTest(row=row):
                layout = {"columns": 3, "providers": [
                    {"id": "codex:ws", "gaugeColumns": 1, "order": [], "row": row}]}
                if accepted:
                    raw = server.validate_layout(layout, {"codex"})
                    self.assertEqual(json.loads(raw)["providers"][0]["row"], row)
                else:
                    with self.assertRaises(ValueError):
                        server.validate_layout(layout, {"codex"})

    def test_largest_realistic_layout_fits_the_byte_cap(self) -> None:
        # The most cards allowed, each with 8 gauges that have long labels.
        providers = [
            {"id": f"codex:workspace-{n:03d}", "gaugeColumns": 2, "col": n % 5, "row": n * 9,
             "order": [f"a-rather-long-gauge-label-{g}" for g in range(8)]}
            for n in range(server.MAX_LAYOUT_PROVIDERS)
        ]
        raw = server.validate_layout({"columns": 5, "providers": providers}, {"codex"})
        self.assertLess(len(raw.encode()), server.MAX_LAYOUT_BYTES)
        self.assertEqual(len(json.loads(raw)["providers"]), server.MAX_LAYOUT_PROVIDERS)

    def test_layout_rejects_out_of_range_columns(self) -> None:
        with self.assertRaises(ValueError):
            server.validate_layout({"columns": 6, "providers": []}, {"copilot"})


class TomlValueTests(unittest.TestCase):
    def test_the_helpers_come_from_toml_edit(self) -> None:
        # One TOML editor module: the server imports the renderer, never a copy.
        self.assertIs(server.toml_value, toml_edit.toml_value)
        self.assertIs(server.toml_string, toml_edit.toml_string)

    def test_scalars(self) -> None:
        self.assertEqual(server.toml_value(True), "true")
        self.assertEqual(server.toml_value(False), "false")
        self.assertEqual(server.toml_value(12), "12")
        self.assertEqual(server.toml_value("bar"), '"bar"')

    def test_strings_are_escaped(self) -> None:
        self.assertEqual(server.toml_value('say "hi"'), '"say \\"hi\\""')
        self.assertEqual(server.toml_value("back\\slash"), '"back\\\\slash"')

    def test_non_bmp_and_control_characters_round_trip(self) -> None:
        for text in ("Team \U0001F680", "caf\u00e9 \u4e2d\u6587", "tab\there", "nl\nx", "bell\x07 del\x7f", 'q"\\'):
            with self.subTest(text=text):
                parsed = tomllib.loads(f"v = {server.toml_value(text)}\n")
                self.assertEqual(parsed["v"], text)
        workspace = json.dumps({"id": "w1", "label": "Team \U0001F680"})
        self.assertEqual(tomllib.loads(f"v = {server.toml_value([workspace])}\n")["v"], [workspace])

    def test_lone_surrogate_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            server.toml_value("\ud83d")

    def test_lists(self) -> None:
        self.assertEqual(server.toml_value(["claude", "codex"]), '["claude", "codex"]')
        self.assertEqual(server.toml_value([]), "[]")

    def test_unsupported_type_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            server.toml_value({"nope": 1})


class GoAccountStoreTests(unittest.TestCase):
    def store(self, directory: Path, providers=None) -> "server.SecretStore":
        return server.SecretStore(
            providers or [{"id": "go", "title": "OpenCode Go"}], directory
        )

    def test_add_rename_remove_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            store = self.store(directory)
            self.assertEqual(store.go_accounts(), [])
            self.assertEqual(
                store.set_go_accounts([{"key": "k1", "title": "Personal"}], []),
                [{"index": 1, "title": "Personal", "workspaceId": go_accounts.key_fingerprint("k1")}],
            )
            self.assertEqual(
                store.set_go_accounts([{"index": 1, "title": "Work"}, {"key": "k2"}],
                    [{"index": 1, "title": "Personal"}]),
                [
                    {"index": 1, "title": "Work", "workspaceId": go_accounts.key_fingerprint("k1")},
                    {"index": 2, "title": "Go", "workspaceId": go_accounts.key_fingerprint("k2")},
                ],
            )
            self.assertEqual(
                store.go_accounts(),
                [
                    {"index": 1, "title": "Work", "workspaceId": go_accounts.key_fingerprint("k1")},
                    {"index": 2, "title": "Go", "workspaceId": go_accounts.key_fingerprint("k2")},
                ],
            )
            text = (directory / "go.conf").read_text(encoding="utf-8")
            self.assertIn("GO_API_KEY_1=k1", text)
            self.assertIn("GO_API_KEY_2=k2", text)
            for account in store.go_accounts():
                self.assertNotIn("key", account)
            self.assertEqual(
                store.set_go_accounts([], [{"index": 1, "title": "Work"}, {"index": 2, "title": "Go"}]),
                [],
            )
            text = (directory / "go.conf").read_text(encoding="utf-8")
            self.assertNotIn("GO_API_KEY_1", text)
            self.assertNotIn("k1", text)

    def test_unknown_index_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.store(Path(tmp))
            with self.assertRaisesRegex(ValueError, "unknown account index"):
                store.set_go_accounts([{"index": 4, "title": "Work"}], [])

    def test_bad_saved_title_names_its_account(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "go.conf").write_text(
                "GO_API_KEY_1=k1\nGO_TITLE_1=ok\n"
                f"GO_API_KEY_2=k2\nGO_TITLE_2={'x' * 50}\n",
                encoding="utf-8",
            )
            store = self.store(directory)
            expected = [
                {"index": 1, "title": "ok"},
                {"index": 2, "title": "x" * 50},
            ]
            with self.assertRaisesRegex(ValueError, r"account 2: .*longer than"):
                store.set_go_accounts([{"index": 2, "title": "x" * 50}], expected)

    def test_expected_is_required(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.store(Path(tmp))
            with self.assertRaisesRegex(ValueError, "expected must be"):
                store.set_go_accounts([{"key": "k1", "title": "A"}])
            store.set_go_accounts([{"key": "k1", "title": "A"}], [])
            with self.assertRaisesRegex(ValueError, "expected must be"):
                store.set_go_accounts([{"index": 1, "title": "B"}])

    def test_duplicate_or_boolean_index_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.store(Path(tmp))
            store.set_go_accounts(
                [{"key": "k1", "title": "A"}, {"key": "k2", "title": "B"}], []
            )
            expected = [{"index": 1, "title": "A"}, {"index": 2, "title": "B"}]
            with self.assertRaisesRegex(ValueError, "duplicate account index"):
                store.set_go_accounts(
                    [{"index": 1, "title": "A"}, {"index": 1, "title": "B"}], expected
                )
            with self.assertRaisesRegex(ValueError, "unknown account index"):
                store.set_go_accounts([{"index": True, "title": "A"}], expected)

    def test_new_account_needs_a_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.store(Path(tmp))
            with self.assertRaisesRegex(ValueError, "needs an API key"):
                store.set_go_accounts([{"title": "Work"}], [])

    def test_title_limits_are_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.store(Path(tmp))
            with self.assertRaisesRegex(ValueError, r"new account: .*longer than"):
                store.set_go_accounts([{"key": "k", "title": "x" * 41}], [])
            with self.assertRaisesRegex(ValueError, r"new account: .*printable"):
                store.set_go_accounts([{"key": "k", "title": "a\nb"}], [])
            with self.assertRaisesRegex(ValueError, r"new account: .*printable"):
                store.set_go_accounts([{"key": "k", "title": "a\u2028b"}], [])

    def test_a_rejected_title_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            store = self.store(directory)
            store.set_go_accounts([{"key": "k1", "title": "ok"}], [])
            before = (directory / "go.conf").read_text(encoding="utf-8")
            with self.assertRaises(ValueError):
                store.set_go_accounts(
                    [{"index": 1, "title": "ok"}, {"key": "k2", "title": "a\u2028b"}],
                    [{"index": 1, "title": "ok"}],
                )
            self.assertEqual((directory / "go.conf").read_text(encoding="utf-8"), before)

    def test_stale_expected_list_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.store(Path(tmp))
            store.set_go_accounts([{"key": "k1", "title": "A"}], [])
            with self.assertRaisesRegex(ValueError, "changed since"):
                store.set_go_accounts([], [{"index": 1, "title": "B"}])
            self.assertEqual(
                store.set_go_accounts([{"index": 1, "title": "C"}], [{"index": 1, "title": "A"}]),
                [{"index": 1, "title": "C", "workspaceId": go_accounts.key_fingerprint("k1")}],
            )

    def test_account_limit_is_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.store(Path(tmp))
            with self.assertRaisesRegex(ValueError, "at most"):
                store.set_go_accounts(
                    [{"key": f"k{index}"} for index in range(go_accounts.MAX_ACCOUNTS + 1)],
                    [],
                )

    def test_provider_without_go_has_no_accounts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.store(Path(tmp), providers=[{"id": "zai"}])
            self.assertEqual(store.go_accounts(), [])
            with self.assertRaisesRegex(ValueError, "not a known provider"):
                store.set_go_accounts([])


class CodexAccountStoreTests(unittest.TestCase):
    def store(self, directory: Path, providers=None) -> "server.SecretStore":
        return server.SecretStore(
            providers or [{"id": "codex", "title": "Codex"}], directory
        )

    def test_add_rename_remove_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            store = self.store(directory)
            self.assertEqual(store.codex_accounts(), [])
            added = store.set_codex_accounts([{"title": "Personal"}], [])
            self.assertEqual(len(added), 1)
            first_id = added[0]["workspaceId"]
            self.assertTrue(first_id)
            self.assertEqual(added[0]["title"], "Personal")
            self.assertTrue((directory / "codex-homes" / first_id).is_dir())
            renamed = store.set_codex_accounts(
                [{"index": 1, "title": "Work"}, {}], added
            )
            self.assertEqual(renamed[0]["workspaceId"], first_id)
            self.assertEqual(renamed[0]["title"], "Work")
            self.assertEqual(renamed[1]["title"], "Codex")
            second_id = renamed[1]["workspaceId"]
            self.assertNotEqual(second_id, first_id)
            self.assertEqual(store.codex_accounts(), renamed)
            for account in store.codex_accounts():
                self.assertNotIn("key", account)
            self.assertEqual(
                store.set_codex_accounts(
                    [{"index": 1, "title": "Home"}, {"index": 2, "title": "Codex"}],
                    renamed,
                )[0]["workspaceId"],
                first_id,
            )
            self.assertEqual(
                store.set_codex_accounts(
                    [], [{"index": 1, "title": "Home"}, {"index": 2, "title": "Codex"}]
                ),
                [],
            )
            self.assertFalse((directory / "codex-homes" / first_id).exists())
            self.assertFalse((directory / "codex-homes" / second_id).exists())

    def test_expected_is_required_and_stale_lists_are_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.store(Path(tmp))
            with self.assertRaisesRegex(ValueError, "expected must be"):
                store.set_codex_accounts([{"title": "A"}])
            first = store.set_codex_accounts([{"title": "A"}], [])
            with self.assertRaisesRegex(ValueError, "expected must be"):
                store.set_codex_accounts([{"index": 1, "title": "B"}])
            with self.assertRaisesRegex(ValueError, "changed since the page loaded"):
                store.set_codex_accounts(
                    [{"index": 1, "title": "C"}],
                    [{"index": 1, "title": "Other"}],
                )
            with self.assertRaisesRegex(ValueError, "changed since the page loaded"):
                store.set_codex_accounts(
                    [{"index": 1, "title": "C"}],
                    [{"index": 1, "title": "A", "workspaceId": "stale-id"}],
                )
            self.assertEqual(store.codex_accounts(), first)

    def test_pasted_credentials_are_rejected_and_titles_are_limited(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.store(Path(tmp))
            with self.assertRaisesRegex(ValueError, "pasted credentials"):
                store.set_codex_accounts([{"key": "tok"}], [])
            with self.assertRaisesRegex(ValueError, r"new account: .*longer than"):
                store.set_codex_accounts([{"title": "x" * 41}], [])
            with self.assertRaisesRegex(ValueError, r"new account: .*printable"):
                store.set_codex_accounts([{"title": "a\nb"}], [])

    def test_a_rejected_title_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            store = self.store(directory)
            saved = store.set_codex_accounts([{"title": "ok"}], [])
            homes = directory / "codex-homes"
            before = sorted(item.name for item in homes.iterdir())
            with self.assertRaises(ValueError):
                store.set_codex_accounts(
                    [{"index": 1, "title": "ok"}, {"title": "a\u2028b"}],
                    saved,
                )
            self.assertEqual(sorted(item.name for item in homes.iterdir()), before)

    def test_the_provider_reads_what_the_page_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            store = self.store(directory)
            saved = store.set_codex_accounts([{"title": "Work"}], [])
            accounts = codex_accounts.load_saved_accounts(directory / "codex.conf")
        self.assertEqual(accounts[0]["id"], saved[0]["workspaceId"])
        self.assertEqual(accounts[0]["title"], "Work")

    def test_provider_without_codex_has_no_accounts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.store(Path(tmp), providers=[{"id": "zai"}])
            self.assertEqual(store.codex_accounts(), [])
            with self.assertRaisesRegex(ValueError, "not a known provider"):
                store.set_codex_accounts([])

    def test_renaming_keeps_the_immutable_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.store(Path(tmp))
            created = store.set_codex_accounts([{"title": "Work"}], [])
            renamed = store.set_codex_accounts(
                [{"index": 1, "title": "Office"}], created
            )
        self.assertEqual(created[0]["workspaceId"], renamed[0]["workspaceId"])


class ZenWorkspaceStoreTests(unittest.TestCase):
    def test_requires_current_snapshot_including_workspace_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            toml_edit, "lock_dir", return_value=Path(tmp) / "locks"
        ):
            store = server.SecretStore([{"id": "zen"}], Path(tmp))
            entry = {"workspaceId": "wrk_123", "title": "Work"}
            saved = store.set_zen_workspaces([entry], [])
            self.assertEqual(saved, [{"index": 1, **entry}])
            for expected in (None, [], [{**saved[0], "workspaceId": "wrk_456"}],
                             [{**saved[0], "title": "Old"}]):
                with self.subTest(expected=expected), self.assertRaises(ValueError):
                    store.set_zen_workspaces([], expected)
                self.assertEqual(store.zen_workspaces(), saved)
            self.assertEqual(store.set_zen_workspaces([], saved), [])
            self.assertEqual(store.zen_workspaces(), [])

    def test_provider_without_zen_has_no_workspaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            toml_edit, "lock_dir", return_value=Path(tmp) / "locks"
        ):
            store = server.SecretStore([], Path(tmp))
            self.assertEqual(store.zen_workspaces(), [])
            with self.assertRaises(ValueError):
                store.set_zen_workspaces([], [])


class ClaudeAccountStoreTests(unittest.TestCase):
    def store(self, directory: Path, providers=None) -> "server.SecretStore":
        return server.SecretStore(
            providers or [{"id": "claude", "title": "Claude"}], directory
        )

    def test_add_rename_remove_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            store = self.store(directory)
            self.assertEqual(store.claude_accounts(), [])
            added = store.set_claude_accounts([{"title": "Personal"}], [])
            self.assertEqual(len(added), 1)
            first_id = added[0]["workspaceId"]
            self.assertTrue((directory / "claude-homes" / first_id).is_dir())
            renamed = store.set_claude_accounts(
                [{"index": 1, "title": "Work"}, {}], added
            )
            self.assertEqual(renamed[0]["workspaceId"], first_id)
            self.assertEqual(renamed[1]["title"], "Claude")
            second_id = renamed[1]["workspaceId"]
            self.assertEqual(store.claude_accounts(), renamed)
            for account in store.claude_accounts():
                self.assertNotIn("key", account)
            self.assertEqual(
                store.set_claude_accounts(
                    [], [{"index": 1, "title": "Work"}, {"index": 2, "title": "Claude"}]
                ),
                [],
            )
            self.assertFalse((directory / "claude-homes" / first_id).exists())
            self.assertFalse((directory / "claude-homes" / second_id).exists())

    def test_unknown_index_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.store(Path(tmp))
            with self.assertRaisesRegex(ValueError, "unknown account index"):
                store.set_claude_accounts([{"index": 4, "title": "Work"}], [])

    def test_stale_expected_list_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.store(Path(tmp))
            saved = store.set_claude_accounts([{"title": "A"}], [])
            with self.assertRaisesRegex(ValueError, "changed since"):
                store.set_claude_accounts([], [{"index": 1, "title": "B"}])
            with self.assertRaisesRegex(ValueError, "changed since"):
                store.set_claude_accounts(
                    [],
                    [{"index": 1, "title": "A", "workspaceId": "stale-id"}],
                )
            self.assertEqual(store.claude_accounts(), saved)

    def test_titles_must_be_unique_and_printable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.store(Path(tmp))
            with self.assertRaisesRegex(ValueError, "must be unique"):
                store.set_claude_accounts(
                    [{"title": "Work"}, {"title": "Work"}], []
                )
            with self.assertRaisesRegex(ValueError, r"new account: .*printable"):
                store.set_claude_accounts([{"title": "a\nb"}], [])

    def test_a_rejected_title_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            store = self.store(directory)
            saved = store.set_claude_accounts([{"title": "ok"}], [])
            homes = directory / "claude-homes"
            before = sorted(item.name for item in homes.iterdir())
            with self.assertRaises(ValueError):
                store.set_claude_accounts(
                    [{"index": 1, "title": "ok"}, {"title": "a\u2028b"}],
                    saved,
                )
            self.assertEqual(sorted(item.name for item in homes.iterdir()), before)

    def test_pasted_session_keys_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.store(Path(tmp))
            with self.assertRaisesRegex(ValueError, "pasted credentials"):
                store.set_claude_accounts([{"key": "sk-ant-old"}], [])

    def test_provider_without_claude_has_no_accounts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.store(Path(tmp), providers=[{"id": "zai"}])
            self.assertEqual(store.claude_accounts(), [])
            with self.assertRaisesRegex(ValueError, "not a known provider"):
                store.set_claude_accounts([])


class CliSignInTests(unittest.TestCase):
    def _store(self, directory: Path) -> "server.SecretStore":
        return server.SecretStore(
            [
                {"id": "claude", "title": "Claude"},
                {"id": "codex", "title": "Codex"},
            ],
            directory,
        )

    def _start(self, manager: "server.CliSignInManager", provider: str, **kwargs):
        if not kwargs.get("account_id"):
            store = manager.secrets
            if provider == "claude":
                saved = store.set_claude_accounts([{}], [])
            else:
                saved = store.set_codex_accounts([{}], [])
            kwargs["account_id"] = saved[0]["workspaceId"]
        return manager.start(provider, **kwargs)

    def test_env_removes_gateway_and_api_key_variables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manager = server.CliSignInManager(self._store(Path(tmp)))
            with mock.patch.dict(os.environ, {
                "ANTHROPIC_BASE_URL": "https://gateway.example",
                "ANTHROPIC_API_KEY": "sk-ant-secret",
                "OPENAI_API_KEY": "sk-openai-secret",
                "OPENAI_BASE_URL": "https://proxy.example",
                "CLAUDE_CONFIG_DIR": "/wrong",
                "CODEX_HOME": "/wrong",
                "HTTPS_PROXY": "http://proxy.local:8080",
            }):
                env = manager.env_for("claude", "/tmp/claude-home")
        for key in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
                    "OPENAI_BASE_URL", "CODEX_HOME"):
            self.assertNotIn(key, env)
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], "/tmp/claude-home")
        self.assertEqual(env["HTTPS_PROXY"], "http://proxy.local:8080")

    def test_start_surfaces_url_code_and_clears_them_when_cli_exits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            script = bin_dir / "claude"
            script.write_text(
                "#!/bin/sh\n"
                "echo 'Open https://claude.ai/oauth/authorize?state=xyz to continue'\n"
                "echo 'Paste code: ABCD-1234'\n"
                "echo 'token: sk-ant-should-not-leak'\n"
                "sleep 0.8\n"
                "exit 0\n",
                encoding="utf-8",
            )
            script.chmod(0o755)
            manager = server.CliSignInManager(self._store(root / "config"))
            with mock.patch.dict(os.environ, {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "ANTHROPIC_BASE_URL": "https://gateway.example",
            }):
                state = self._start(manager, "claude")
            self.assertEqual(state["state"], "waiting")
            self.assertEqual(state["url"], "https://claude.ai/oauth/authorize?state=xyz")
            self.assertEqual(state["code"], "ABCD-1234")
            self.assertTrue(state["command"].startswith("CLAUDE_CONFIG_DIR="))
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                state = manager.state("claude")
                if state["state"] == "done":
                    break
                time.sleep(0.05)
            self.assertEqual(state["state"], "done")
            self.assertEqual(state["url"], "")
            self.assertEqual(state["code"], "")
            self.assertNotIn("sk-ant-should-not-leak", json.dumps(state))
            self.assertNotIn("sk-ant-should-not-leak", json.dumps(manager.snapshot()))
            home = Path(state["home"])
            self.assertEqual(home.parent, root / "config" / "claude-homes")
            self.assertTrue(home.is_dir())

    def test_delayed_url_is_visible_while_cli_waits_and_retry_keeps_account(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            script = bin_dir / "claude"
            script.write_text(
                "#!/bin/sh\n"
                "sleep 0.8\n"
                "echo 'Open https://claude.ai/oauth/authorize?state=abc'\n"
                "sleep 5\n",
                encoding="utf-8",
            )
            script.chmod(0o755)
            manager = server.CliSignInManager(self._store(root / "config"))
            with mock.patch.dict(os.environ, {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            }):
                started = self._start(manager, "claude")
                self.assertEqual(started["state"], "running")
                self.assertEqual(started["url"], "")
                deadline = time.monotonic() + 3
                state = started
                while time.monotonic() < deadline:
                    state = manager.state("claude")
                    if state["url"]:
                        break
                    time.sleep(0.05)
                self.assertEqual(state["state"], "waiting")
                self.assertEqual(state["url"], "https://claude.ai/oauth/authorize?state=abc")
                account_id = state["accountId"]
                manager.cancel("claude")
                retried = manager.start("claude", account_id=account_id)
                manager.cancel("claude")
            self.assertEqual(len(manager.secrets.claude_accounts()), 1)
            self.assertEqual(retried["accountId"], account_id)

    def test_diagnostic_url_with_credentials_is_ignored_and_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            script = bin_dir / "claude"
            script.write_text(
                "#!/bin/sh\n"
                "echo 'diagnostic https://example.com/diag?access_token=SECRETTOKEN'\n"
                "echo 'bad https://claude.ai/oauth/authorize?access_token=SECRETTOKEN'\n"
                "echo 'alias https://user:URLSECRET@claude.ai/oauth/authorize'\n"
                "sleep 3\n",
                encoding="utf-8",
            )
            script.chmod(0o755)
            manager = server.CliSignInManager(self._store(root / "config"))
            with mock.patch.dict(os.environ, {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            }):
                self._start(manager, "claude")
                time.sleep(0.2)
                public = manager.state("claude")
                snapshot = json.dumps(manager.snapshot())
                manager.cancel("claude")
            self.assertEqual(public["url"], "")
            self.assertNotIn("SECRETTOKEN", snapshot)
            self.assertNotIn("SECRETTOKEN", json.dumps(public))
            self.assertNotIn("URLSECRET", snapshot)
            self.assertNotIn("URLSECRET", json.dumps(public))

    def test_credential_fragment_urls_are_rejected_in_every_public_field(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            script = bin_dir / "codex"
            variants = [
                "code=FRAGMENTCODE1",
                "CODE=FRAGMENTCODE2",
                "authorization-code=FRAGMENTCODE3",
                "authorization_code=FRAGMENTCODE4",
                "access-token=FRAGMENTCODE5",
                "Authorization-Code=FRAGMENTCODE6",
            ]
            lines = "\n".join(
                f"echo 'open https://auth.openai.com/oauth/authorize#{variant}'"
                for variant in variants
            )
            script.write_text(
                "#!/bin/sh\n" + lines + "\nsleep 3\n",
                encoding="utf-8",
            )
            script.chmod(0o755)
            manager = server.CliSignInManager(self._store(root / "config"))
            with mock.patch.dict(os.environ, {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            }):
                self._start(manager, "codex")
                time.sleep(0.2)
                snapshot = json.dumps(manager.snapshot())
                public = manager.state("codex")
                manager.cancel("codex")
            for index in range(1, 7):
                self.assertNotIn(f"FRAGMENTCODE{index}", snapshot)
                self.assertNotIn(f"FRAGMENTCODE{index}", json.dumps(public))
            self.assertEqual(public["url"], "")
            self.assertEqual(public["code"], "")

    def test_device_code_is_redacted_from_all_fields_after_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            script = bin_dir / "codex"
            script.write_text(
                "#!/bin/sh\n"
                "echo 'Device code: ZXCV-9876'\n"
                "sleep 0.7\n"
                "exit 2\n",
                encoding="utf-8",
            )
            script.chmod(0o755)
            manager = server.CliSignInManager(self._store(root / "config"))
            with mock.patch.dict(os.environ, {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            }):
                started = self._start(manager, "codex")
                self.assertEqual(started["code"], "ZXCV-9876")
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    state = manager.state("codex")
                    if state["state"] == "failed":
                        break
                    time.sleep(0.05)
                snapshot = json.dumps(manager.snapshot())
                public = manager.state("codex")
            self.assertEqual(state["state"], "failed")
            self.assertEqual(public["code"], "")
            self.assertEqual(public["url"], "")
            self.assertNotIn("ZXCV-9876", snapshot)
            self.assertNotIn("ZXCV-9876", json.dumps(public))
            self.assertIn("[redacted]", public["message"])
            self.assertIn("[redacted]", public["error"])

    def test_failed_cli_reports_status_without_credential_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            script = bin_dir / "codex"
            script.write_text(
                "#!/bin/sh\necho 'error token=sk-secret-value'\nexit 3\n",
                encoding="utf-8",
            )
            script.chmod(0o755)
            manager = server.CliSignInManager(self._store(root / "config"))
            with mock.patch.dict(os.environ, {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            }):
                state = self._start(manager, "codex")
            self.assertEqual(state["state"], "failed")
            self.assertIn("status 3", state["error"])
            self.assertNotIn("sk-secret-value", json.dumps(state))
            self.assertEqual(state["url"], "")
            self.assertEqual(state["code"], "")

    def test_removing_account_cancels_its_active_sign_in(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            script = bin_dir / "codex"
            script.write_text("#!/bin/sh\n/bin/sleep 5\n", encoding="utf-8")
            script.chmod(0o755)
            manager = server.CliSignInManager(self._store(root / "config"))
            with mock.patch.dict(os.environ, {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            }):
                state = self._start(manager, "codex")
                self.assertEqual(state["state"], "running")
                manager.cancel_if_removed("codex", [])
                self.assertEqual(manager.state("codex")["state"], "cancelled")

    def test_prepare_account_refuses_symlinked_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config"
            homes = config / "claude-homes"
            outside = root / "outside"
            outside.mkdir()
            homes.mkdir(parents=True)
            (homes / "linked").symlink_to(outside, target_is_directory=True)
            store = self._store(config)
            manager = server.CliSignInManager(store)
            state = manager.start("claude", account_id="linked")
            self.assertEqual(state["state"], "failed")
            self.assertIn("symbolic link", state["error"])
            self.assertFalse((outside / "account.json").exists())


class GeminiLabelStoreTests(unittest.TestCase):
    """The settings page reads and writes the Gemini plan and user labels."""

    def store(self, directory: Path, providers=None) -> "server.SecretStore":
        return server.SecretStore(
            providers if providers is not None else [{"id": "gemini", "title": "Gemini"}],
            directory,
        )

    def test_labels_come_from_one_read_of_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "gemini.conf"
            path.write_text("GEMINI_PLAN=Pro\nGEMINI_USER=me@example.com\n")
            store = self.store(Path(tmp))
            real_open = open
            opened: list[str] = []

            def counting_open(file, *args, **kwargs):
                opened.append(str(file))
                return real_open(file, *args, **kwargs)

            with mock.patch("builtins.open", side_effect=counting_open):
                labels = store.gemini_labels()
        self.assertEqual(labels, {"plan": "Pro", "user": "me@example.com"})
        self.assertEqual(opened, [str(path)])

    def test_labels_roundtrip_and_other_lines_are_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "config"
            store = self.store(directory)
            self.assertEqual(store.gemini_labels(), {"plan": "", "user": ""})
            self.assertEqual(
                store.set_gemini_labels({"plan": " Pro ", "user": "me@example.com"}),
                {"plan": "Pro", "user": "me@example.com"},
            )
            path = directory / "gemini.conf"
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            path.write_text("# keep\nGEMINI_CLIENT_ID=old\n" + path.read_text())
            self.assertEqual(
                store.set_gemini_labels({"plan": "Ultra", "user": ""}),
                {"plan": "Ultra", "user": ""},
            )
            text = path.read_text()
            self.assertIn("# keep\nGEMINI_CLIENT_ID=old\n", text)
            self.assertIn("GEMINI_PLAN=Ultra\n", text)
            self.assertIn("GEMINI_USER=\n", text)

    def test_the_provider_reads_what_the_page_writes(self) -> None:
        antigravity = importlib.import_module("providers.antigravity")
        with tempfile.TemporaryDirectory() as tmp:
            store = self.store(Path(tmp))
            store.set_gemini_labels({"plan": "Pro", "user": "me@example.com"})
            self.assertEqual(
                antigravity.load_gemini_config(Path(tmp) / "gemini.conf"),
                {"GEMINI_PLAN": "Pro", "GEMINI_USER": "me@example.com"},
            )

    def test_invalid_values_are_refused_and_nothing_is_written(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.store(Path(tmp))
            for labels in (
                None,
                [],
                {"plan": 1},
                {"plan": "a\nGEMINI_USER=x"},
                {"user": "a\u2028b"},
                {"plan": "\x07bell"},
                {"plan": "x" * 121},
            ):
                with self.subTest(labels=labels):
                    with self.assertRaises(ValueError):
                        store.set_gemini_labels(labels)
            with self.assertRaisesRegex(ValueError, r"^plan: longer than 120 characters$"):
                store.set_gemini_labels({"plan": "x" * 121})
            with self.assertRaisesRegex(ValueError, r"^user: must be printable text$"):
                store.set_gemini_labels({"user": "a\tb"})
            self.assertFalse((Path(tmp) / "gemini.conf").exists())

    def test_unreadable_file_reads_empty_and_is_not_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "gemini.conf"
            path.write_bytes(b"# \xff\nGEMINI_PLAN=Pro\n")
            store = self.store(Path(tmp))
            self.assertEqual(store.gemini_labels(), {"plan": "", "user": ""})
            with self.assertRaises(server.CredentialFileError):
                store.set_gemini_labels({"plan": "Ultra", "user": ""})
            self.assertEqual(path.read_bytes(), b"# \xff\nGEMINI_PLAN=Pro\n")

    def test_without_the_gemini_provider(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.store(Path(tmp), providers=[])
            self.assertEqual(store.gemini_labels(), {"plan": "", "user": ""})
            with self.assertRaises(ValueError):
                store.set_gemini_labels({"plan": "Pro", "user": ""})


class GnomeSectionTests(unittest.TestCase):
    def test_replace_appends_when_missing(self) -> None:
        updated = server.replace_gnome_section('enabled = ["claude"]\n', {"meter-style": "bar"})
        parsed = tomllib.loads(updated)
        self.assertEqual(parsed["enabled"], ["claude"])
        self.assertEqual(parsed["gnome"], {"meter-style": "bar"})

    def test_replace_updates_in_place_and_keeps_unmanaged_keys(self) -> None:
        contents = (
            'enabled = ["claude"]\n\n[gnome]\n'
            "# hand written\n"
            'meter-style = "circle"\n'
            "circle-radius = 20\n"
            "warning-threshold = 25\n"
        )
        updated = server.replace_gnome_section(contents, {"meter-style": "bar"})
        parsed = tomllib.loads(updated)
        self.assertEqual(parsed["enabled"], ["claude"])
        # The mirror owns meter-style only; the rest of the table survives.
        self.assertEqual(
            parsed["gnome"],
            {"meter-style": "bar", "circle-radius": 20, "warning-threshold": 25},
        )
        self.assertIn("# hand written", updated)

    def test_replace_keeps_quoted_keys_untouched(self) -> None:
        contents = '[gnome]\n"warning-threshold" = 40\n"meter-style" = "bar"\n'
        updated = server.replace_gnome_section(contents, {"meter-style": "circle"})
        parsed = tomllib.loads(updated)
        self.assertEqual(parsed["gnome"], {"warning-threshold": 40, "meter-style": "circle"})

    def test_replace_appends_missing_keys_inside_the_table(self) -> None:
        contents = '[gnome]\nwarning-threshold = 25\n\n[other]\nb = "x"\n'
        updated = server.replace_gnome_section(contents, {"meter-style": "bar", "popup-width": 480})
        parsed = tomllib.loads(updated)
        self.assertEqual(
            parsed["gnome"],
            {"warning-threshold": 25, "meter-style": "bar", "popup-width": 480},
        )
        self.assertEqual(parsed["other"], {"b": "x"})

    def test_replace_preserves_later_tables(self) -> None:
        contents = '[gnome]\na = 1\n\n[other]\nb = "x"\n'
        updated = server.replace_gnome_section(contents, {"a": 2})
        parsed = tomllib.loads(updated)
        self.assertEqual(parsed["gnome"], {"a": 2})
        self.assertEqual(parsed["other"], {"b": "x"})

    def test_array_of_tables_after_gnome_ends_the_section(self) -> None:
        contents = '[gnome]\na = 1\n\n[[servers]]\nname = "x"\n\n[[servers]]\nname = "y"\n'
        updated = server.replace_gnome_section(contents, {"a": 2, "b": 3})
        parsed = tomllib.loads(updated)
        self.assertEqual(parsed["gnome"], {"a": 2, "b": 3})
        self.assertEqual(parsed["servers"], [{"name": "x"}, {"name": "y"}])

    def test_new_keys_stay_above_the_next_tables_comment(self) -> None:
        contents = "[gnome]\nlayout-gap = 12\n\n# [other] settings\n[other]\nx = 1\n"
        updated = server.replace_gnome_section(contents, {"layout-gap": 12, "popup-width": 480})
        self.assertEqual(
            updated,
            "[gnome]\nlayout-gap = 12\npopup-width = 480\n\n# [other] settings\n[other]\nx = 1\n",
        )
        self.assertEqual(tomllib.loads(updated)["gnome"], {"layout-gap": 12, "popup-width": 480})

    def test_comment_directly_above_next_table_is_not_separated(self) -> None:
        contents = "[gnome]\na = 1\n# about other\n[other]\nx = 1\n"
        updated = server.replace_gnome_section(contents, {"a": 1, "b": 2})
        self.assertEqual(updated, "[gnome]\na = 1\nb = 2\n# about other\n[other]\nx = 1\n")

    def test_comment_under_the_last_key_stays_with_gnome(self) -> None:
        contents = "[gnome]\na = 1\n# about a\n\n# about other\n[other]\nx = 1\n"
        updated = server.replace_gnome_section(contents, {"a": 1, "b": 2})
        self.assertEqual(
            updated, "[gnome]\na = 1\n# about a\nb = 2\n\n# about other\n[other]\nx = 1\n")

    def test_comments_inside_gnome_and_at_end_of_file_are_kept(self) -> None:
        contents = "[gnome]\n# first\na = 1\n\n# middle\nb = 2\n# last note\n"
        updated = server.replace_gnome_section(contents, {"a": 1, "b": 2, "c": 3})
        self.assertEqual(updated, "[gnome]\n# first\na = 1\n\n# middle\nb = 2\n# last note\nc = 3\n")

    def test_empty_gnome_table_keeps_next_tables_comment(self) -> None:
        contents = "[gnome]\n# about other\n[other]\nx = 1\n"
        updated = server.replace_gnome_section(contents, {"a": 1})
        self.assertEqual(updated, "[gnome]\na = 1\n# about other\n[other]\nx = 1\n")

    def test_header_with_spaces_ends_the_section(self) -> None:
        contents = '[gnome]\na = 1\n\n[ other ]\nb = "x"\n'
        updated = server.replace_gnome_section(contents, {"c": 3})
        parsed = tomllib.loads(updated)
        self.assertEqual(parsed["gnome"], {"a": 1, "c": 3})
        self.assertEqual(parsed["other"], {"b": "x"})

    def test_spaced_gnome_header_is_found(self) -> None:
        updated = server.replace_gnome_section("[ gnome ]\na = 1\n", {"a": 2})
        self.assertEqual(tomllib.loads(updated), {"gnome": {"a": 2}})

    def test_multiline_array_in_gnome_is_replaced_whole(self) -> None:
        contents = (
            '[gnome]\nhidden = [\n  "a",\n  "b", # note\n]\nkeep = 1\n\n[other]\nx = 1\n'
        )
        updated = server.replace_gnome_section(contents, {"hidden": ["c"]})
        parsed = tomllib.loads(updated)
        self.assertEqual(parsed["gnome"], {"hidden": ["c"], "keep": 1})
        self.assertEqual(parsed["other"], {"x": 1})
        self.assertNotIn('"b"', updated)

    def test_multiline_string_in_gnome_is_replaced_whole(self) -> None:
        contents = '[gnome]\ntext = """\n[not-a-header]\nline\n"""\nkeep = 1\n'
        updated = server.replace_gnome_section(contents, {"text": "new"})
        self.assertEqual(tomllib.loads(updated)["gnome"], {"text": "new", "keep": 1})

    def test_bracket_line_inside_multiline_array_is_not_a_header(self) -> None:
        contents = '[gnome]\nvals = [\n  [1, 2],\n  [3],\n]\n'
        updated = server.replace_gnome_section(contents, {"extra": 1})
        self.assertEqual(tomllib.loads(updated)["gnome"], {"vals": [[1, 2], [3]], "extra": 1})

    def test_write_does_not_create_the_file_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            self.assertFalse(server.write_gnome_section(path, {"meter-style": "bar"}))
            self.assertFalse(path.exists())

    def test_write_leaves_unparseable_file_alone(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"\n')
            with self.assertRaises(ValueError):
                server.write_gnome_section(path, {"meter-style": "bar"})
            self.assertEqual(path.read_text(), 'enabled = ["claude"\n')

    def test_write_preserves_header_and_enabled_with_unicode_label(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('# header\nenabled = ["claude"]\n')
            label = json.dumps({"id": "w", "label": "Team \U0001F680"})
            server.write_gnome_section(path, {"codex-workspace-options": [label]})
            server.write_gnome_section(path, {"meter-style": "bar"})
            text = path.read_text(encoding="utf-8")
            self.assertTrue(text.startswith('# header\nenabled = ["claude"]\n'))
            data = tomllib.loads(text)
            self.assertEqual(data["enabled"], ["claude"])
            self.assertEqual(data["gnome"]["codex-workspace-options"], [label])
            self.assertEqual(server.read_gnome_section(path)["meter-style"], "bar")

    def test_concurrent_writes_stay_valid(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            errors: list[BaseException] = []

            def work(index: int) -> None:
                try:
                    for step in range(20):
                        server.write_gnome_section(path, {f"k{index}": step})
                except BaseException as error:  # pragma: no cover
                    errors.append(error)

            threads = [threading.Thread(target=work, args=(index,)) for index in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(errors, [])
            gnome = tomllib.loads(path.read_text())["gnome"]
            self.assertEqual(gnome, {f"k{index}": 19 for index in range(8)})
            self.assertEqual(sorted(item.name for item in Path(temporary).iterdir()), ["config.toml"])

    def test_write_merges_and_roundtrips(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            server.write_gnome_section(path, {"meter-style": "bar", "popup-width": 480})
            self.assertEqual(tomllib.loads(path.read_text())["gnome"], {"meter-style": "bar", "popup-width": 480})
            server.write_gnome_section(path, {"meter-style": "circle"})
            # Saving one key must not drop the others.
            self.assertEqual(
                tomllib.loads(path.read_text())["gnome"],
                {"meter-style": "circle", "popup-width": 480},
            )

    def test_write_keeps_keys_it_does_not_manage(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text(
                'enabled = ["claude"]\n'
                "\n"
                "[gnome]\n"
                "warning-threshold = 25\n"
                "critical-threshold = 5\n"
            )
            server.write_gnome_section(path, {"refresh-seconds": 120})
            data = tomllib.loads(path.read_text())
            self.assertEqual(
                data["gnome"],
                {"warning-threshold": 25, "critical-threshold": 5, "refresh-seconds": 120},
            )
            self.assertEqual(data["enabled"], ["claude"])

    def test_read_section(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            self.assertIsNone(server.read_gnome_section(path))
            path.write_text('enabled = ["a"]\n')
            self.assertEqual(server.read_gnome_section(path), {})
            path.write_text('enabled = ["a"]\n[gnome]\n"refresh-seconds" = 30\n')
            self.assertEqual(server.read_gnome_section(path), {"refresh-seconds": 30})
            path.write_text("this is not toml [")
            with self.assertRaises(tomllib.TOMLDecodeError):
                server.read_gnome_section(path)


class GnomeSectionUnsupportedFormTests(unittest.TestCase):
    """`gnome` defined other than as a [gnome] header table is refused, not corrupted."""

    HINT = "convert it to a [gnome] table"

    def test_root_inline_table_is_refused(self) -> None:
        contents = 'enabled = ["a"]\ngnome = {x = 1}\n'
        with self.assertRaisesRegex(ValueError, "as an inline table") as raised:
            server.replace_gnome_section(contents, {"layout-gap": 5})
        self.assertIn(self.HINT, str(raised.exception))

    def test_root_dotted_keys_are_refused(self) -> None:
        for contents in ('gnome.x = 1\nenabled = ["a"]\n', '"gnome".x = 1\n', "gnome . x = 1\n", "'gnome'.x.y = 1\n"):
            with self.subTest(contents=contents):
                with self.assertRaisesRegex(ValueError, "as dotted keys") as raised:
                    server.replace_gnome_section(contents, {"layout-gap": 5})
                self.assertIn(self.HINT, str(raised.exception))

    def test_array_of_tables_is_refused(self) -> None:
        with self.assertRaisesRegex(ValueError, r"\[\[gnome\]\]"):
            server.replace_gnome_section("[[gnome]]\nx = 1\n", {"layout-gap": 5})

    def test_root_gnome_in_a_later_table_is_not_the_root_one(self) -> None:
        contents = "[other]\ngnome.x = 1\n"
        updated = server.replace_gnome_section(contents, {"layout-gap": 5})
        self.assertEqual(tomllib.loads(updated)["gnome"], {"layout-gap": 5})

    def test_subtable_of_gnome_is_still_supported(self) -> None:
        updated = server.replace_gnome_section("[gnome.sub]\na = 1\n", {"layout-gap": 5})
        self.assertEqual(tomllib.loads(updated)["gnome"], {"layout-gap": 5, "sub": {"a": 1}})

    def test_nothing_to_write_leaves_such_a_file_alone(self) -> None:
        contents = "gnome = {x = 1}\n"
        self.assertEqual(server.replace_gnome_section(contents, {}), contents)

    def test_dotted_keys_of_unmanaged_settings_inside_the_table_are_kept(self) -> None:
        contents = "[gnome]\nfoo.bar = 1\nfoo2 = 2\n"
        updated = server.replace_gnome_section(contents, {"layout-gap": 5})
        self.assertEqual(tomllib.loads(updated)["gnome"], {"foo": {"bar": 1}, "foo2": 2, "layout-gap": 5})

    def test_dotted_keys_under_a_managed_setting_are_refused(self) -> None:
        for line in ("layout-gap.x = 1", '"layout-gap".x = 1', "layout-gap . x = 1"):
            with self.subTest(line=line):
                with self.assertRaisesRegex(ValueError, "layout-gap with dotted keys"):
                    server.replace_gnome_section(f"[gnome]\n{line}\n", {"layout-gap": 5})
        with self.assertRaisesRegex(ValueError, "popup-layout with dotted keys"):
            server.replace_gnome_section("[gnome]\npopup-layout.x = 1\n", {}, remove=["popup-layout"])

    def test_write_leaves_the_file_untouched_and_raises(self) -> None:
        for contents in ('gnome = {x = 1}\n', "gnome.x = 1\n", "[gnome]\nlayout-gap.x = 1\n"):
            with self.subTest(contents=contents), tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary) / "config.toml"
                path.write_text(contents)
                with self.assertRaisesRegex(ValueError, "gnome|layout-gap"):
                    server.write_gnome_section(path, {"layout-gap": 5})
                self.assertEqual(path.read_text(), contents)

    def test_other_quoted_key_forms_are_still_replaced(self) -> None:
        contents = "[gnome]\n'layout-gap'=1\n\"popup-width\" = 2 # note\n"
        updated = server.replace_gnome_section(contents, {"layout-gap": 5, "popup-width": 6})
        self.assertEqual(tomllib.loads(updated)["gnome"], {"layout-gap": 5, "popup-width": 6})


class GnomeSectionOutsideTableTests(unittest.TestCase):
    """Text outside [gnome] comes back byte for byte (see replace_gnome_section)."""

    def test_blank_lines_and_comments_around_other_tables_are_kept(self) -> None:
        for newline in ("\n", "\r\n"):
            with self.subTest(newline=repr(newline)):
                before = newline.join(["", "", "# top comment", 'enabled = ["claude"]', "", "[other]", "x = 1", ""])
                after = newline.join(["", "[tail]", "y = 2", "", "", ""])
                contents = before + newline + newline.join(["[gnome]", 'meter-style = "circle"']) + newline + after
                updated = server.replace_gnome_section(contents, {"meter-style": "bar"})
                self.assertEqual(
                    updated,
                    before + newline + newline.join(["[gnome]", 'meter-style = "bar"']) + newline + after,
                )

    def test_appending_keeps_leading_and_trailing_blank_lines(self) -> None:
        contents = '\n\n# c\nenabled = ["claude"]\n\n\n'
        updated = server.replace_gnome_section(contents, {"meter-style": "bar"})
        self.assertEqual(updated, contents + '[gnome]\nmeter-style = "bar"\n')
        crlf = contents.replace("\n", "\r\n")
        self.assertEqual(
            server.replace_gnome_section(crlf, {"meter-style": "bar"}),
            crlf + '[gnome]\r\nmeter-style = "bar"\r\n',
        )

    def test_appending_separates_the_table_from_a_non_blank_last_line(self) -> None:
        updated = server.replace_gnome_section('enabled = ["claude"]', {"meter-style": "bar"})
        self.assertEqual(updated, 'enabled = ["claude"]\n\n[gnome]\nmeter-style = "bar"\n')

    def test_text_after_the_table_keeps_a_missing_final_newline(self) -> None:
        contents = '[gnome]\nmeter-style = "circle"\n[other]\nx = 1'
        updated = server.replace_gnome_section(contents, {"meter-style": "bar"})
        self.assertEqual(updated, '[gnome]\nmeter-style = "bar"\n[other]\nx = 1')

    def test_a_table_that_ends_the_file_gets_its_final_newline(self) -> None:
        updated = server.replace_gnome_section('[gnome]\nmeter-style = "circle"', {"meter-style": "bar"})
        self.assertEqual(updated, '[gnome]\nmeter-style = "bar"\n')

    def test_write_gnome_section_leaves_the_outside_byte_identical_on_disk(self) -> None:
        contents = b'\n\n# top\nenabled = ["claude"]\n\n[gnome]\nmeter-style = "circle"\n\n[other]\nx = 1\n\n\n'
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_bytes(contents)
            self.assertTrue(server.write_gnome_section(path, {"meter-style": "bar"}))
            self.assertEqual(path.read_bytes(), contents.replace(b'"circle"', b'"bar"'))


class GnomeSectionOwnedKeysTests(unittest.TestCase):
    LEAKED = (
        'enabled = ["claude"]\n\n[gnome]\n'
        "# keep me\n"
        'meter-style = "bar"\n'
        'codex-workspace-options = [\n'
        '    "Pro \u00b7 someone@example.com|ws-1",\n'
        '    "Team \u00b7 other@example.com|ws-2",\n'
        "]\n"
        "warning-threshold = 25 # inline\n"
        '"metric-options" = ["claude:5h"]\n'
        'popup-layout = """\n{"a": 1}"""\n'
        "\n[other]\nb = 1\n"
    )

    def write(self, directory: str, text: str) -> Path:
        path = Path(directory) / "config.toml"
        path.write_text(text, encoding="utf-8")
        return path

    def test_leaked_owned_keys_are_removed_with_multiline_values(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = self.write(temporary, self.LEAKED)
            self.assertTrue(server.write_gnome_section(
                path, {"meter-style": "bar"}, remove=server.EXTENSION_OWNED_KEYS))
            text = path.read_text(encoding="utf-8")
            parsed = tomllib.loads(text)
            self.assertEqual(
                parsed["gnome"], {"meter-style": "bar", "warning-threshold": 25})
            self.assertEqual(parsed["other"], {"b": 1})
            self.assertNotIn("example.com", text)
            self.assertIn("# keep me", text)
            self.assertIn("# inline", text)

    def test_removed_key_is_not_removed_when_handed_a_value(self) -> None:
        updated = server.replace_gnome_section(
            self.LEAKED, {"popup-layout": "x"}, remove=server.EXTENSION_OWNED_KEYS)
        self.assertEqual(tomllib.loads(updated)["gnome"]["popup-layout"], "x")

    def test_only_listed_keys_are_removed(self) -> None:
        updated = server.replace_gnome_section(self.LEAKED, {}, remove={"metric-options"})
        gnome = tomllib.loads(updated)["gnome"]
        self.assertNotIn("metric-options", gnome)
        self.assertIn("codex-workspace-options", gnome)
        self.assertIn("popup-layout", gnome)

    def test_no_gnome_table_and_nothing_to_write_leaves_text_alone(self) -> None:
        contents = 'enabled = ["claude"]\n\n\n'
        self.assertEqual(
            server.replace_gnome_section(contents, {}, remove=server.EXTENSION_OWNED_KEYS), contents)

    def test_no_write_when_nothing_changes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = self.write(temporary, 'enabled = ["claude"]\n\n[gnome]\nmeter-style = "bar"\n')
            before = path.stat().st_mtime_ns
            with mock.patch.object(server, "atomic_write_text") as write:
                self.assertFalse(server.write_gnome_section(
                    path, {"meter-style": "bar"}, remove=server.EXTENSION_OWNED_KEYS))
            write.assert_not_called()
            self.assertEqual(path.stat().st_mtime_ns, before)

    def test_unicode_line_separators_in_comments_and_strings(self) -> None:
        for separator in ("\u2028", "\u2029", "\u0085"):
            with self.subTest(separator=hex(ord(separator))), tempfile.TemporaryDirectory() as temporary:
                path = self.write(
                    temporary,
                    f'enabled = ["claude"]\n\n[gnome]\n# note{separator}tail of comment\n'
                    f'meter-style = "circle"\nlabel = "a{separator}b"\n',
                )
                self.assertTrue(server.write_gnome_section(path, {"meter-style": "bar"}))
                text = path.read_text(encoding="utf-8")
                parsed = tomllib.loads(text)
                self.assertEqual(parsed["gnome"], {"meter-style": "bar", "label": f"a{separator}b"})
                self.assertIn(f"# note{separator}tail of comment\n", text)

    def test_unicode_separator_after_the_table_is_preserved(self) -> None:
        contents = '[gnome]\nmeter-style = "circle"\n\n[other]\n# x\u2028y\nname = "p\u2029q"\n'
        updated = server.replace_gnome_section(contents, {"meter-style": "bar"})
        self.assertEqual(updated, contents.replace('"circle"', '"bar"'))

    def test_crlf_style_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_bytes(b'enabled = ["claude"]\r\n\r\n[gnome]\r\n# c\r\nmeter-style = "circle"\r\n')
            server.write_gnome_section(path, {"meter-style": "bar", "layout-gap": 4})
            data = path.read_bytes()
            self.assertNotIn(b"\r\r", data)
            self.assertEqual(data.count(b"\n"), data.count(b"\r\n"))
            self.assertEqual(
                tomllib.loads(data.decode())["gnome"], {"meter-style": "bar", "layout-gap": 4})

    def test_lf_file_stays_lf(self) -> None:
        updated = server.replace_gnome_section('[gnome]\na = 1\n', {"b": 2})
        self.assertNotIn("\r", updated)


class FakeBackend:
    keys = {
        "popup-width", "meter-style", "popup-layout", "hidden-metrics",
        "metric-options", "codex-workspace-options", "codex-workspaces", "layout-gap", "layout-columns",
        "provider-order", "providers", "override-providers", "hidden-accounts",
        "pool-options", "hidden-pools",
    }
    ranges = {"popup-width": (50, 720), "layout-gap": (0, 32), "layout-columns": (1, 5)}
    choices = {"meter-style": {"circle", "bar"}}

    def __init__(self) -> None:
        self.values: dict[str, object] = {
            "popup-width": 400, "meter-style": "circle", "popup-layout": "",
            "hidden-metrics": ["claude:5h"], "metric-options": ["claude:5h"],
            "codex-workspace-options": [], "codex-workspaces": [], "layout-gap": 12, "layout-columns": 3,
            "provider-order": [], "providers": ["claude"], "override-providers": False,
            "hidden-accounts": [], "pool-options": [], "hidden-pools": [],
        }
        self.ranges = dict(type(self).ranges)
        self.writes: list[str] = []
        self.fail_on: str | None = None
        self.applies = 0
        self.reverts = 0
        self.in_batch = False
        self.syncs = 0
        self.sync_raises = False

    def sync(self) -> None:
        self.syncs += 1
        if self.sync_raises:
            raise RuntimeError("dconf unavailable")

    def validate(self, key: str, value: object) -> object:
        if key not in self.keys:
            raise ValueError(f"unknown setting: {key}")
        if key == "override-providers" and not isinstance(value, bool):
            raise ValueError(f"{key} expects a boolean")
        if key in {"providers", "provider-order", "hidden-metrics", "codex-workspaces", "hidden-accounts"} and (
            not isinstance(value, list) or not all(isinstance(item, str) for item in value)
        ):
            raise ValueError(f"{key} expects a string array")
        if key in self.ranges and isinstance(value, int):
            lower, upper = self.ranges[key]
            if not lower <= value <= upper:
                raise ValueError(f"{key} must be between {lower} and {upper}")
        if key in self.choices and value not in self.choices[key]:
            raise ValueError(f"{key} is not an allowed value")
        return value

    def set(self, key: str, value: object) -> object:
        if key == "popup-width" and isinstance(value, int) and not -(2**31) <= value < 2**31:
            raise OverflowError("out of range")
        self.validate(key, value)
        if key == self.fail_on:
            raise ValueError(f"{key} rejected")
        self.writes.append(key)
        self.values[key] = value
        return value

    def get(self, key: str) -> object:
        return self.values[key]

    @contextlib.contextmanager
    def batch(self):
        """Models SettingsBackend.batch: all-or-nothing, counted."""
        snapshot = dict(self.values)
        self.in_batch = True
        try:
            yield
        except BaseException:
            self.values = snapshot
            self.reverts += 1
            raise
        else:
            self.applies += 1
        finally:
            self.in_batch = False

    def type_string(self, key: str) -> str:
        return "s"

    def all(self) -> dict[str, object]:
        return dict(self.values)


class ApplyCliConfigTests(unittest.TestCase):
    def app(self, path: Path) -> "server.App":
        app = object.__new__(server.App)
        app.backend = FakeBackend()
        app.cli_config_path = path
        app.provider_ids = {"claude", "codex"}
        return app

    def test_unparseable_file_is_left_alone(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"\n[gnome]\n')
            self.app(path)._apply_cli_config()
            self.assertEqual(path.read_text(), 'enabled = ["claude"\n[gnome]\n')

    def test_missing_file_is_not_created(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            self.app(path)._apply_cli_config()
            self.assertFalse(path.exists())

    def test_out_of_range_int_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n[gnome]\npopup-width = 99999999999\nmeter-style = "bar"\n')
            app = self.app(path)
            app._apply_cli_config()
            self.assertEqual(app.backend.values["meter-style"], "bar")
            self.assertEqual(app.backend.values["popup-width"], 400)
            # The rejected key stays in the file as the user wrote it.
            self.assertEqual(tomllib.loads(path.read_text())["gnome"]["popup-width"], 99999999999)

    def test_out_of_range_and_bad_choice_are_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n[gnome]\npopup-width = 5\nmeter-style = "bogus"\n')
            app = self.app(path)
            app._apply_cli_config()
            self.assertEqual(app.backend.values["popup-width"], 400)
            self.assertEqual(app.backend.values["meter-style"], "circle")

    def test_rejected_file_values_are_never_rewritten(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            original = (
                'enabled = ["claude"]\n\n[gnome]\n'
                "# keep me\n"
                "layout-gap = 99\n"
                'meter-style = "bogus"\n'
                "popup-width = 500\n"
            )
            path.write_text(original)
            app = self.app(path)
            with mock.patch.object(server.sys, "stderr", io.StringIO()) as stderr:
                app._apply_cli_config()
            gnome = tomllib.loads(path.read_text())["gnome"]
            self.assertEqual(gnome["layout-gap"], 99)
            self.assertEqual(gnome["meter-style"], "bogus")
            self.assertIn("# keep me", path.read_text())
            self.assertEqual(app.backend.values["layout-gap"], 12)
            self.assertEqual(app.backend.values["popup-width"], 500)
            self.assertIn("layout-gap", stderr.getvalue())
            self.assertIn("meter-style", stderr.getvalue())
            # Genuinely absent keys are still topped up from dconf.
            self.assertEqual(gnome["layout-columns"], 3)

    def test_push_logs_only_values_that_change_dconf(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text(
                'enabled = ["claude"]\n\n[gnome]\nlayout-gap = 12\nmeter-style = "bar"\n'
                "popup-width = 500\n")
            app = self.app(path)
            with mock.patch.object(server.sys, "stderr", io.StringIO()) as stderr:
                app._apply_cli_config()
            lines = [line for line in stderr.getvalue().splitlines() if line.startswith("settings-server:")]
            self.assertEqual(sorted(lines), [
                "settings-server: config.toml sets meter-style = 'bar' (was 'circle')",
                "settings-server: config.toml sets popup-width = 500 (was 400)",
            ])  # layout-gap already matched dconf: silent
            self.assertEqual(app.backend.values["popup-width"], 500)
            # A second start finds dconf already matching the file: no output.
            with mock.patch.object(server.sys, "stderr", io.StringIO()) as stderr:
                app._apply_cli_config()
            self.assertEqual(stderr.getvalue(), "")

    def test_push_log_truncates_long_values(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            ids = [f"provider-{n:03d}" for n in range(40)]
            path.write_text("enabled = []\n[gnome]\nproviders = " + json.dumps(ids) + "\n")
            app = self.app(path)
            app.provider_ids = {"claude", *ids}
            with mock.patch.object(server.sys, "stderr", io.StringIO()) as stderr:
                app._apply_cli_config()
            line = next(l for l in stderr.getvalue().splitlines() if l.startswith("settings-server:"))
            self.assertIn("...", line)
            self.assertIn("(was ['claude'])", line)
            self.assertLess(len(line), 200)

    def test_rejected_key_survives_saving_other_settings(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n\n[gnome]\npopup-width = 20\nmeter-style = "bar"\n')
            app = self.app(path)
            with mock.patch.object(server.sys, "stderr", io.StringIO()):
                app._apply_cli_config()
            app.set_setting("layout-gap", 8)
            app.set_setting("meter-style", "circle")
            gnome = tomllib.loads(path.read_text())["gnome"]
            self.assertEqual(gnome["popup-width"], 20)
            self.assertEqual(gnome["layout-gap"], 8)
            self.assertEqual(gnome["meter-style"], "circle")
            self.assertEqual(app.backend.values["popup-width"], 400)

    def test_rejected_key_is_released_by_an_explicit_write(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n\n[gnome]\npopup-width = 20\nlayout-gap = 99\n')
            app = self.app(path)
            app.provider_ids = {"claude"}
            with mock.patch.object(server.sys, "stderr", io.StringIO()):
                app._apply_cli_config()
            # A rejected write does not release the key.
            with self.assertRaises(ValueError):
                app.set_setting("popup-width", 10)
            app.set_setting("meter-style", "bar")
            self.assertEqual(tomllib.loads(path.read_text())["gnome"]["popup-width"], 20)
            app.set_setting("popup-width", 300)
            gnome = tomllib.loads(path.read_text())["gnome"]
            self.assertEqual(gnome["popup-width"], 300)
            # Other rejected keys stay protected; set_layout releases its own.
            self.assertEqual(gnome["layout-gap"], 99)
            layout = {"columns": 3, "providers": [{"id": "claude", "gaugeColumns": 1, "order": []}]}
            app.set_layout({"layout": layout, "settings": {"layout-gap": 8}})
            self.assertEqual(tomllib.loads(path.read_text())["gnome"]["layout-gap"], 8)

    def test_set_setting_blocks_the_extension_owned_keys_the_user_does_not_pick(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = self.app(Path(temporary) / "config.toml")
            for key in server.EXTENSION_OWNED_KEYS - server.USER_WRITABLE_OWNED_KEYS:
                with self.subTest(key=key), self.assertRaises(ValueError):
                    app.set_setting(key, "x")
            self.assertEqual(app.set_setting("meter-style", "bar"), "bar")

    def test_selected_workspaces_are_owned_but_still_settable_and_never_mirrored(self) -> None:
        self.assertIn("codex-workspaces", server.EXTENSION_OWNED_KEYS)
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            self.assertEqual(app.set_setting("codex-workspaces", ["ws-1"]), ["ws-1"])
            self.assertEqual(app.backend.values["codex-workspaces"], ["ws-1"])
            self.assertNotIn("ws-1", path.read_text())
            self.assertNotIn("codex-workspaces", tomllib.loads(path.read_text()).get("gnome", {}))

    def test_hidden_accounts_are_owned_but_still_settable_and_never_mirrored(self) -> None:
        self.assertIn("hidden-accounts", server.EXTENSION_OWNED_KEYS)
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            self.assertEqual(app.set_setting("hidden-accounts", ["go:Work"]), ["go:Work"])
            self.assertEqual(app.backend.values["hidden-accounts"], ["go:Work"])
            self.assertNotIn("go:Work", path.read_text())
            layout = {"columns": 3, "providers": [{"id": "codex:Work", "gaugeColumns": 1, "order": []}]}
            app.set_layout({"layout": layout, "settings": {"hidden-accounts": ["go:Home"]}})
            self.assertEqual(app.backend.values["hidden-accounts"], ["go:Home"])
            self.assertNotIn("hidden-accounts", tomllib.loads(path.read_text()).get("gnome", {}))
            with self.assertRaises(ValueError):
                app.set_layout({"layout": layout, "settings": {"hidden-accounts": ["go:a", 1]}})
            self.assertEqual(app.backend.values["hidden-accounts"], ["go:Home"])

    def test_selected_workspaces_in_the_file_are_not_pushed_and_are_removed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text(
                'enabled = ["claude"]\n[gnome]\ncodex-workspaces = ["ws-leaked"]\nmeter-style = "bar"\n')
            app = self.app(path)
            app._apply_cli_config()
            self.assertEqual(app.backend.values["codex-workspaces"], [])
            self.assertNotIn("ws-leaked", path.read_text())
            self.assertEqual(tomllib.loads(path.read_text())["gnome"]["meter-style"], "bar")

    def test_file_is_untouched_when_every_key_is_present_or_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            backend_keys = sorted(FakeBackend.keys - {"layout-gap"} - server.EXTENSION_OWNED_KEYS)
            lines = ['enabled = ["claude"]', "", "[gnome]", "layout-gap = 99"]
            for key in backend_keys:
                lines.append(f"{key} = {server.toml_value(FakeBackend().values[key])}")
            path.write_text("\n".join(lines) + "\n")
            before = path.read_text()
            with mock.patch.object(server.sys, "stderr", io.StringIO()):
                self.app(path)._apply_cli_config()
            self.assertEqual(path.read_text(), before)

    def test_hidden_metrics_in_file_is_pushed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n[gnome]\nhidden-metrics = ["claude:weekly", "codex:5h"]\n')
            app = self.app(path)
            app._apply_cli_config()
            self.assertEqual(app.backend.values["hidden-metrics"], ["claude:weekly", "codex:5h"])
            gnome = tomllib.loads(path.read_text())["gnome"]
            self.assertEqual(gnome["hidden-metrics"], ["claude:weekly", "codex:5h"])

    def test_invalid_hidden_metrics_in_file_is_rejected_and_left_alone(self) -> None:
        bad_values = [
            '"claude:5h"',
            "[1, 2]",
            "[" + ", ".join('"claude:%d"' % i for i in range(server.MAX_HIDDEN_METRICS + 1)) + "]",
            '["' + "x" * (server.MAX_HIDDEN_METRIC_LENGTH + 1) + '"]',
            '[""]',
        ]
        for bad in bad_values:
            with self.subTest(bad=bad[:30]), tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary) / "config.toml"
                path.write_text(f'enabled = ["claude"]\n[gnome]\nhidden-metrics = {bad}\n')
                app = self.app(path)
                with mock.patch.object(server.sys, "stderr", io.StringIO()) as stderr:
                    app._apply_cli_config()
                self.assertEqual(app.backend.values["hidden-metrics"], ["claude:5h"])
                self.assertNotIn("hidden-metrics", app.backend.writes)
                self.assertIn("hidden-metrics", stderr.getvalue())
                self.assertIn(f"hidden-metrics = {bad}", path.read_text())

    def test_provider_id_lists_in_file_are_pushed_when_valid(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text(
                'enabled = ["claude"]\n[gnome]\nproviders = ["codex"]\nprovider-order = ["codex", "claude"]\n'
            )
            app = self.app(path)
            app._apply_cli_config()
            self.assertEqual(app.backend.values["providers"], ["codex"])
            self.assertEqual(app.backend.values["provider-order"], ["codex", "claude"])

    def test_removed_provider_references_in_file_are_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text(
                'enabled = ["claude", "removed-provider"]\n[gnome]\n'
                'providers = ["removed-provider", "codex"]\n'
                'provider-order = ["codex", "removed-provider", "claude"]\n'
                'hidden-metrics = ["removed-provider:Balance", "codex:5h"]\n'
                'show-reset-when-full-removed-provider = true\n'
            )
            app = self.app(path)
            app._apply_cli_config()
            self.assertEqual(app.backend.values["providers"], ["codex"])
            self.assertEqual(app.backend.values["provider-order"], ["codex", "claude"])
            self.assertEqual(app.backend.values["hidden-metrics"], ["codex:5h"])
            self.assertNotIn("show-reset-when-full-removed-provider", path.read_text())

    def test_invalid_provider_lists_in_file_are_rejected_and_left_alone(self) -> None:
        for key in ("providers", "provider-order"):
            for bad in ('"claude"', "[1]"):
                with self.subTest(key=key, bad=bad), tempfile.TemporaryDirectory() as temporary:
                    path = Path(temporary) / "config.toml"
                    path.write_text(f'enabled = ["claude"]\n[gnome]\n{key} = {bad}\n')
                    app = self.app(path)
                    before = app.backend.values[key]
                    with mock.patch.object(server.sys, "stderr", io.StringIO()) as stderr:
                        app._apply_cli_config()
                    self.assertEqual(app.backend.values[key], before)
                    self.assertNotIn(key, app.backend.writes)
                    self.assertIn(key, stderr.getvalue())
                    self.assertIn(f"{key} = {bad}", path.read_text())
                    self.assertIn(key, app._rejected_file_keys)
                    # Saving another setting must not overwrite the protected line.
                    app.set_setting("layout-gap", 8)
                    self.assertEqual(tomllib.loads(path.read_text())["gnome"][key], tomllib.loads(f"x = {bad}")["x"])

    def test_set_setting_checks_hidden_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = self.app(Path(temporary) / "config.toml")
            with self.assertRaises(ValueError):
                app.set_setting("hidden-metrics", [""])
            self.assertEqual(app.backend.values["hidden-metrics"], ["claude:5h"])

    def test_set_setting_rejects_unknown_provider_ids(self) -> None:
        for key in ("providers", "provider-order"):
            for bad in (["bogus"], ["claude", "../x"], ["codex:ws-1"], [""]):
                with self.subTest(key=key, bad=bad), tempfile.TemporaryDirectory() as temporary:
                    path = Path(temporary) / "config.toml"
                    path.write_text('enabled = ["claude"]\n')
                    app = self.app(path)
                    app.provider_ids = {"claude", "codex"}
                    before = dict(app.backend.values)
                    with self.assertRaisesRegex(ValueError, "unknown provider"):
                        app.set_setting(key, bad)
                    self.assertEqual(app.backend.writes, [])
                    self.assertEqual(app.backend.values, before)
                    self.assertNotIn("gnome", tomllib.loads(path.read_text()))

    def test_set_setting_accepts_known_provider_ids(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = self.app(Path(temporary) / "config.toml")
            app.provider_ids = {"claude", "codex"}
            self.assertEqual(app.set_setting("providers", ["codex"]), ["codex"])
            self.assertEqual(app.set_setting("provider-order", ["codex", "claude"]), ["codex", "claude"])
            self.assertEqual(app.set_setting("provider-order", []), [])

    def test_extension_owned_keys_are_not_pushed_and_are_removed_from_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            hostile = json.dumps({"version": 1, "columns": 3, "providers": [
                {"id": "claude", "gaugeColumns": 1, "order": [], "row": 1000000000}]})
            path.write_text(
                'enabled = ["claude"]\n[gnome]\n'
                'metric-options = ["claude:old-label"]\n'
                f"popup-layout = {server.toml_value(hostile)}\n"
                'codex-workspace-options = ["stale"]\n'
                'meter-style = "bar"\n'
            )
            app = self.app(path)
            app._apply_cli_config()
            self.assertEqual(app.backend.values["metric-options"], ["claude:5h"])
            self.assertEqual(app.backend.values["popup-layout"], "")
            self.assertEqual(app.backend.values["codex-workspace-options"], [])
            self.assertEqual(app.backend.values["meter-style"], "bar")
            self.assertNotIn("popup-layout", app.backend.writes)
            gnome = tomllib.loads(path.read_text())["gnome"]
            # The file copies are dropped, not refreshed from dconf.
            for key in server.EXTENSION_OWNED_KEYS:
                self.assertNotIn(key, gnome)
            self.assertEqual(gnome["meter-style"], "bar")
            self.assertIn("hidden-metrics", gnome)  # user-facing keys still topped up

    def test_owned_keys_are_never_topped_up_from_dconf(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n[gnome]\nmeter-style = "bar"\n')
            app = self.app(path)
            app.backend.values["codex-workspace-options"] = ["Pro · someone@example.com|ws-1"]
            app._apply_cli_config()
            text = path.read_text()
            for key in server.EXTENSION_OWNED_KEYS:
                self.assertNotIn(key, tomllib.loads(text)["gnome"])
            self.assertNotIn("someone@example.com", text)
            self.assertIn("layout-gap", tomllib.loads(text)["gnome"])

    def test_startup_removes_leaked_owned_keys_even_with_nothing_to_top_up(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            keys = sorted(FakeBackend.keys - server.EXTENSION_OWNED_KEYS)
            lines = ['enabled = ["claude"]', "", "[gnome]", "# mine"]
            lines += [f"{key} = {server.toml_value(FakeBackend().values[key])}" for key in keys]
            lines.append('codex-workspace-options = ["Pro · someone@example.com|ws-1"]')
            path.write_text("\n".join(lines) + "\n")
            self.app(path)._apply_cli_config()
            text = path.read_text()
            self.assertNotIn("someone@example.com", text)
            self.assertIn("# mine", text)
            self.assertEqual(sorted(tomllib.loads(text)["gnome"]), keys)

    def test_startup_push_is_one_batch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n[gnome]\nmeter-style = "bar"\nlayout-gap = 8\npopup-width = 5\n')
            app = self.app(path)
            with mock.patch.object(server.sys, "stderr", io.StringIO()):
                app._apply_cli_config()
            self.assertEqual((app.backend.applies, app.backend.reverts), (1, 0))
            self.assertEqual(sorted(app.backend.writes), ["layout-gap", "meter-style"])
            self.assertEqual(app.backend.values["popup-width"], 400)  # rejected, rest applied


class SetLayoutTests(unittest.TestCase):
    def app(self, path: Path) -> "server.App":
        app = object.__new__(server.App)
        app.backend = FakeBackend()
        app.cli_config_path = path
        app.provider_ids = {"claude"}
        return app

    layout = {"columns": 3, "providers": [{"id": "claude", "gaugeColumns": 1, "order": []}]}

    def test_hidden_pools_are_owned_but_still_settable_and_never_mirrored(self) -> None:
        self.assertIn("hidden-pools", server.EXTENSION_OWNED_KEYS)
        self.assertIn("hidden-pools", server.USER_WRITABLE_OWNED_KEYS)
        self.assertIn("hidden-pools", server.LAYOUT_STRING_LIST_SETTINGS)
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            app.set_layout({"layout": self.layout, "settings": {
                "hidden-pools": ['{"key":"gemini","pool":"C/C"}']}})
            self.assertEqual(app.backend.values["hidden-pools"], ['{"key":"gemini","pool":"C/C"}'])
            self.assertNotIn("hidden-pools", tomllib.loads(path.read_text()).get("gnome", {}))
            with self.assertRaises(ValueError):
                app.set_layout({"layout": self.layout, "settings": {"hidden-pools": ["a", 1]}})
            self.assertEqual(app.backend.values["hidden-pools"], ['{"key":"gemini","pool":"C/C"}'])

    def test_rejected_key_leaves_nothing_applied(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = self.app(Path(temporary) / "config.toml")
            app.backend.ranges["layout-gap"] = (0, 5)  # schema narrower than the API check
            with self.assertRaises(ValueError):
                app.set_layout({"layout": self.layout, "settings": {"layout-gap": 20}})
            self.assertEqual(app.backend.writes, [])
            self.assertEqual(app.backend.values["popup-layout"], "")

    def test_write_failure_rolls_back_earlier_keys(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            app.backend.fail_on = "layout-gap"
            with self.assertRaises(ValueError):
                app.set_layout({"layout": self.layout, "settings": {"layout-gap": 8}})
            self.assertEqual(app.backend.values["popup-layout"], "")
            self.assertEqual(app.backend.values["layout-gap"], 12)
            self.assertNotIn("gnome", tomllib.loads(path.read_text()))

    def test_success_persists_after_write(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            app.set_layout({"layout": self.layout, "settings": {"layout-gap": 8}})
            self.assertEqual(app.backend.values["layout-gap"], 8)
            self.assertEqual(tomllib.loads(path.read_text())["gnome"]["layout-gap"], 8)

    def test_gemini_workspace_hidden_accounts_and_pools(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = self.app(Path(temporary) / "config.toml")
            app.provider_ids = {"gemini"}
            workspace = "gemini:1234567890abcdef"
            settings = {
                "hidden-accounts": [workspace],
                "hidden-pools": [json.dumps({"key": workspace, "pool": "C/C"})],
            }
            app.set_layout({"layout": {"columns": 1, "providers": [
                {"id": workspace, "gaugeColumns": 1, "order": []},
            ]}, "settings": settings})
            for key, value in settings.items():
                self.assertEqual(app.backend.values[key], value)

    def test_account_title_migration_write_is_accepted(self) -> None:
        # The payload the settings-page migration sends: renamed fingerprint
        # ids plus hidden-accounts, exactly as POST /api/layout accepts.
        work = go_accounts.key_fingerprint("k1")
        home = go_accounts.key_fingerprint("k2")
        layout = {
            "version": 1,
            "columns": 3,
            "providers": [
                {"id": f"go:{work}", "gaugeColumns": 2, "order": ["5h", "7d"], "col": 1, "row": 2},
                {"id": f"go:{home}", "gaugeColumns": 1, "order": ["30d"], "col": 0, "row": 0},
                {"id": "claude", "gaugeColumns": 1, "order": []},
            ],
        }
        with tempfile.TemporaryDirectory() as temporary:
            app = self.app(Path(temporary) / "config.toml")
            app.provider_ids = {"claude", "go"}
            app.set_layout({
                "layout": layout,
                "settings": {"hidden-accounts": [f"go:{home}"]},
            })
            stored = json.loads(app.backend.values["popup-layout"])
            self.assertEqual(stored["version"], 1)
            self.assertEqual(stored["columns"], 3)
            self.assertEqual(
                [entry["id"] for entry in stored["providers"]],
                [f"go:{work}", f"go:{home}", "claude"],
            )
            self.assertEqual(stored["providers"][0]["gaugeColumns"], 2)
            self.assertEqual(stored["providers"][0]["order"], ["5h", "7d"])
            self.assertEqual(stored["providers"][0]["col"], 1)
            self.assertEqual(stored["providers"][0]["row"], 2)
            self.assertEqual(app.backend.values["hidden-accounts"], [f"go:{home}"])

    def test_hidden_metrics_and_workspaces_are_one_batch_and_one_file_write(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            with mock.patch.object(server, "atomic_write_text", wraps=server.atomic_write_text) as write:
                app.set_layout({"layout": self.layout, "settings": {
                    "layout-gap": 8,
                    "hidden-metrics": ["claude:7d"],
                    "codex-workspaces": ["ws-1", "ws-2"],
                }})
            self.assertEqual(write.call_count, 1)
            self.assertEqual((app.backend.applies, app.backend.reverts), (1, 0))
            self.assertEqual(app.backend.values["hidden-metrics"], ["claude:7d"])
            self.assertEqual(app.backend.values["codex-workspaces"], ["ws-1", "ws-2"])
            self.assertEqual(app.backend.values["layout-gap"], 8)
            gnome = tomllib.loads(path.read_text())["gnome"]
            self.assertEqual(gnome["hidden-metrics"], ["claude:7d"])  # user-facing: mirrored
            self.assertEqual(gnome["layout-gap"], 8)
            self.assertNotIn("codex-workspaces", gnome)  # extension-owned: dconf only
            self.assertNotIn("ws-1", path.read_text())

    def test_empty_hidden_metrics_and_workspaces_are_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = self.app(Path(temporary) / "config.toml")
            app.backend.values["codex-workspaces"] = ["ws-1"]
            app.set_layout({"layout": self.layout, "settings": {"hidden-metrics": [], "codex-workspaces": []}})
            self.assertEqual(app.backend.values["hidden-metrics"], [])
            self.assertEqual(app.backend.values["codex-workspaces"], [])

    def test_invalid_hidden_metrics_or_workspaces_write_nothing(self) -> None:
        too_many = [f"claude:{index}" for index in range(server.MAX_HIDDEN_METRICS + 1)]
        too_long = ["x" * (server.MAX_HIDDEN_METRIC_LENGTH + 1)]
        cases = [
            {"hidden-metrics": "claude:5h"},
            {"hidden-metrics": ["claude:5h", 3]},
            {"hidden-metrics": [""]},
            {"hidden-metrics": too_many},
            {"hidden-metrics": too_long},
            {"codex-workspaces": "ws-1"},
            {"codex-workspaces": ["ws-1", None]},
            # One bad value must sink the good ones next to it.
            {"layout-gap": 8, "hidden-metrics": ["claude:7d"], "codex-workspaces": [1]},
        ]
        for settings in cases:
            with self.subTest(settings=str(settings)[:60]), tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary) / "config.toml"
                path.write_text('enabled = ["claude"]\n')
                app = self.app(path)
                with self.assertRaises(ValueError):
                    app.set_layout({"layout": self.layout, "settings": settings})
                self.assertEqual(app.backend.writes, [])
                self.assertEqual((app.backend.applies, app.backend.reverts), (0, 0))
                self.assertEqual(app.backend.values["popup-layout"], "")
                self.assertEqual(app.backend.values["hidden-metrics"], ["claude:5h"])
                self.assertEqual(app.backend.values["codex-workspaces"], [])
                self.assertNotIn("gnome", tomllib.loads(path.read_text()))

    def test_write_failure_reverts_hidden_metrics_and_workspaces(self) -> None:
        for failing in ("hidden-metrics", "codex-workspaces"):
            with self.subTest(failing=failing), tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary) / "config.toml"
                path.write_text('enabled = ["claude"]\n')
                app = self.app(path)
                app.backend.fail_on = failing
                with self.assertRaises(ValueError):
                    app.set_layout({"layout": self.layout, "settings": {
                        "layout-gap": 8, "hidden-metrics": ["claude:7d"], "codex-workspaces": ["ws-1"]}})
                self.assertEqual(app.backend.reverts, 1)
                self.assertEqual(app.backend.values["hidden-metrics"], ["claude:5h"])
                self.assertEqual(app.backend.values["codex-workspaces"], [])
                self.assertEqual(app.backend.values["layout-gap"], 12)
                self.assertEqual(app.backend.values["popup-layout"], "")
                self.assertNotIn("gnome", tomllib.loads(path.read_text()))

    def test_set_layout_persists_a_custom_card_title(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = self.app(Path(temporary) / "config.toml")
            layout = {"columns": 3, "providers": [
                {"id": "claude", "gaugeColumns": 1, "order": [], "title": " Work "}]}
            app.set_layout({"layout": layout})
            saved = json.loads(app.backend.values["popup-layout"])
            self.assertEqual(saved["providers"][0]["title"], "Work")

    def test_unknown_layout_setting_is_still_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = self.app(Path(temporary) / "config.toml")
            with self.assertRaises(ValueError):
                app.set_layout({"layout": self.layout, "settings": {"meter-style": "bar"}})

    def test_set_layout_rejects_unknown_provider_ids_and_writes_nothing(self) -> None:
        for key in ("providers", "provider-order"):
            with self.subTest(key=key), tempfile.TemporaryDirectory() as temporary:
                app = self.app(Path(temporary) / "config.toml")
                with self.assertRaisesRegex(ValueError, "unknown provider"):
                    app.set_layout({"layout": self.layout, "settings": {"layout-gap": 8, key: ["bogus", "../x"]}})
                self.assertEqual(app.backend.writes, [])
                self.assertEqual(app.backend.values["popup-layout"], "")

    def test_provider_settings_are_applied_atomically_with_one_persist(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            app.provider_ids = {"claude", "codex"}
            with mock.patch.object(app, "_persist_cli_config", wraps=app._persist_cli_config) as persist:
                app.set_layout({"layout": self.layout, "settings": {
                    "layout-gap": 8,
                    "provider-order": ["codex", "claude"],
                    "providers": ["codex"],
                    "override-providers": True,
                }})
            self.assertEqual(persist.call_count, 1)
            values = app.backend.values
            self.assertEqual(values["provider-order"], ["codex", "claude"])
            self.assertEqual(values["providers"], ["codex"])
            self.assertIs(values["override-providers"], True)
            self.assertEqual(values["layout-gap"], 8)
            self.assertNotEqual(values["popup-layout"], "")
            gnome = tomllib.loads(path.read_text())["gnome"]
            self.assertEqual(gnome["providers"], ["codex"])
            self.assertEqual(gnome["provider-order"], ["codex", "claude"])

    def test_one_bad_provider_setting_rejects_everything(self) -> None:
        bad_settings = [
            {"provider-order": ["nope"]},
            {"providers": ["claude", "nope"]},
            {"providers": "claude"},
            {"provider-order": [1]},
            {"override-providers": "yes"},
            {"layout-gap": 99},
            {"not-a-key": 1},
        ]
        for bad in bad_settings:
            with self.subTest(bad=bad), tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary) / "config.toml"
                path.write_text('enabled = ["claude"]\n')
                app = self.app(path)
                good = {"layout-gap": 8, "provider-order": ["claude"], "override-providers": True}
                with self.assertRaises(ValueError):
                    app.set_layout({"layout": self.layout, "settings": {**good, **bad}})
                self.assertEqual(app.backend.writes, [])
                self.assertEqual(app.backend.values["popup-layout"], "")
                self.assertEqual(app.backend.values["layout-gap"], 12)
                self.assertNotIn("gnome", tomllib.loads(path.read_text()))

    def test_provider_setting_write_failure_rolls_back(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            app.backend.fail_on = "providers"
            with self.assertRaises(ValueError):
                app.set_layout({"layout": self.layout, "settings": {
                    "layout-gap": 8, "provider-order": ["claude"], "providers": ["claude"]}})
            self.assertEqual(app.backend.values["popup-layout"], "")
            self.assertEqual(app.backend.values["layout-gap"], 12)
            self.assertEqual(app.backend.values["provider-order"], [])
            self.assertNotIn("gnome", tomllib.loads(path.read_text()))

    def test_layout_save_is_one_batch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            observed: list[bool] = []
            real_set = app.backend.set

            def watching_set(key: str, value: object) -> object:
                observed.append(app.backend.in_batch)
                return real_set(key, value)

            app.backend.set = watching_set
            app.set_layout({"layout": self.layout, "settings": {
                "layout-gap": 8, "layout-columns": 2, "provider-order": ["claude"],
                "providers": ["claude"], "override-providers": True}})
            self.assertEqual(len(observed), 6)
            self.assertTrue(all(observed))
            self.assertEqual((app.backend.applies, app.backend.reverts), (1, 0))

    def test_failed_layout_save_reverts_the_batch_and_skips_persist(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            app.backend.fail_on = "providers"
            with mock.patch.object(app, "_persist_cli_config") as persist, self.assertRaises(ValueError):
                app.set_layout({"layout": self.layout, "settings": {
                    "layout-gap": 8, "providers": ["claude"]}})
            self.assertEqual((app.backend.applies, app.backend.reverts), (0, 1))
            self.assertEqual(app.backend.values["layout-gap"], 12)
            persist.assert_not_called()

    def test_set_setting_failure_does_not_persist(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            with self.assertRaises(ValueError):
                app.set_setting("popup-width", 5000)
            self.assertNotIn("gnome", tomllib.loads(path.read_text()))


class SettingsBatchTests(unittest.TestCase):
    """POST /api/settings/batch: several user-facing keys, one atomic write."""

    def app(self, path: Path) -> "server.App":
        app = object.__new__(server.App)
        app.backend = FakeBackend()
        app.cli_config_path = path
        app.provider_ids = {"claude", "codex"}
        return app

    def test_two_keys_are_one_backend_batch_and_one_file_write(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            observed: list[bool] = []
            real_set = app.backend.set

            def watching_set(key: str, value: object) -> object:
                observed.append(app.backend.in_batch)
                return real_set(key, value)

            app.backend.set = watching_set
            with mock.patch.object(server, "write_gnome_section", wraps=server.write_gnome_section) as write:
                result = app.set_settings_batch(
                    {"settings": {"override-providers": True, "providers": ["claude", "codex"]}})
            self.assertEqual(result, {"override-providers": True, "providers": ["claude", "codex"]})
            self.assertEqual(observed, [True, True])
            self.assertEqual((app.backend.applies, app.backend.reverts), (1, 0))
            self.assertEqual(write.call_count, 1)
            gnome = tomllib.loads(path.read_text())["gnome"]
            self.assertIs(gnome["override-providers"], True)
            self.assertEqual(gnome["providers"], ["claude", "codex"])

    def test_one_invalid_value_writes_nothing(self) -> None:
        cases = [
            {"override-providers": True, "providers": ["nope"]},      # unknown provider id
            {"override-providers": True, "provider-order": "claude"},  # wrong type
            {"layout-gap": 8, "layout-columns": 99},                  # schema range
            {"layout-gap": 8, "hidden-metrics": [""]},                # hidden-metrics bound
            {"layout-gap": 8, "popup-layout": "{}"},                  # extension-owned
            {"layout-gap": 8, "metric-options": []},                  # extension-owned
            {"layout-gap": 8, "no-such-key": 1},                      # unknown key
        ]
        for settings in cases:
            with self.subTest(settings=settings), tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary) / "config.toml"
                path.write_text('enabled = ["claude"]\n')
                app = self.app(path)
                before = dict(app.backend.values)
                with mock.patch.object(server, "write_gnome_section") as write, \
                        self.assertRaises(ValueError):
                    app.set_settings_batch({"settings": settings})
                self.assertEqual(app.backend.writes, [])
                self.assertEqual(app.backend.values, before)
                write.assert_not_called()
                self.assertEqual(path.read_text(), 'enabled = ["claude"]\n')

    def test_codex_workspaces_is_allowed_like_the_single_key_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = self.app(Path(temporary) / "config.toml")
            app.set_settings_batch({"settings": {"codex-workspaces": ["w1"], "layout-gap": 4}})
            self.assertEqual(app.backend.values["codex-workspaces"], ["w1"])

    def test_payload_shape_is_validated(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = self.app(Path(temporary) / "config.toml")
            for payload in ({}, {"settings": []}, {"settings": {}}, {"settings": "x"}):
                with self.subTest(payload=payload), self.assertRaises(ValueError):
                    app.set_settings_batch(payload)
            self.assertEqual(app.backend.writes, [])

    def test_backend_failure_reverts_and_skips_the_file_write(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            app.backend.fail_on = "providers"
            with mock.patch.object(server, "write_gnome_section") as write, self.assertRaises(ValueError):
                app.set_settings_batch({"settings": {"override-providers": True, "providers": ["claude"]}})
            self.assertEqual((app.backend.applies, app.backend.reverts), (0, 1))
            self.assertIs(app.backend.values["override-providers"], False)
            write.assert_not_called()

    def test_file_write_failure_raises_settings_error_after_applying(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            with mock.patch.object(server, "write_gnome_section", side_effect=OSError("disk full")), \
                    contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(server.SettingsError):
                app.set_settings_batch({"settings": {"override-providers": True, "providers": ["claude"]}})
            self.assertEqual(app.backend.applies, 1)


class SettingsBatchHttpTests(unittest.TestCase):
    def serve(self, app: object) -> tuple[int, object]:
        import http.client
        app.token = "good-token"
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        httpd.daemon_threads = True
        httpd.app = app
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return httpd.server_address[1], http.client

    def post(self, app: object, route: str, body: dict, token: str | None = "good-token") -> tuple[int, dict]:
        port, client = self.serve(app)
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers[server.TOKEN_HEADER] = token
        connection = client.HTTPConnection("127.0.0.1", port, timeout=5)
        connection.request("POST", route, body=json.dumps(body), headers=headers)
        response = connection.getresponse()
        payload = json.loads(response.read())
        connection.close()
        return response.status, payload

    def test_success_returns_the_stored_values(self) -> None:
        app = mock.Mock()
        app.set_settings_batch.return_value = {"providers": ["claude"], "override-providers": True}
        body = {"settings": {"providers": ["claude"], "override-providers": True}}
        status, payload = self.post(app, "/api/settings/batch", body)
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"settings": {"providers": ["claude"], "override-providers": True}})
        app.set_settings_batch.assert_called_once_with(body)

    def test_token_is_required(self) -> None:
        app = mock.Mock()
        for token in (None, "wrong"):
            with self.subTest(token=token):
                status, _ = self.post(app, "/api/settings/batch", {"settings": {"layout-gap": 8}}, token=token)
                self.assertEqual(status, 403)
        app.set_settings_batch.assert_not_called()

    def test_oversized_body_is_rejected(self) -> None:
        import http.client
        app = mock.Mock()
        port, _ = self.serve(app)
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        connection.putrequest("POST", "/api/settings/batch")
        connection.putheader(server.TOKEN_HEADER, "good-token")
        connection.putheader("Content-Length", str(server.MAX_BODY_BYTES + 1))
        connection.endheaders()
        self.assertEqual(connection.getresponse().status, 413)
        connection.close()
        app.set_settings_batch.assert_not_called()

    def test_settings_error_is_a_500_with_the_persisted_marker(self) -> None:
        app = mock.Mock()
        app.set_settings_batch.side_effect = server.SettingsError("saved in dconf, but nope")
        app.config_error = "nope"
        status, payload = self.post(app, "/api/settings/batch", {"settings": {"layout-gap": 8}})
        self.assertEqual(status, 500)
        self.assertEqual(payload, {
            "error": "saved in dconf, but nope",
            "code": "config_not_persisted",
            "persisted": False,
            "configError": "nope",
        })

    def test_value_error_is_a_400(self) -> None:
        app = mock.Mock()
        app.set_settings_batch.side_effect = ValueError("providers has an unknown provider id")
        status, payload = self.post(app, "/api/settings/batch", {"settings": {"providers": ["x"]}})
        self.assertEqual(status, 400)
        self.assertEqual(payload, {"error": "providers has an unknown provider id"})

    def test_existing_endpoints_are_unchanged(self) -> None:
        app = mock.Mock()
        app.set_setting.return_value = 8
        status, payload = self.post(app, "/api/settings", {"key": "layout-gap", "value": 8})
        self.assertEqual((status, payload), (200, {"key": "layout-gap", "value": 8}))
        app.set_settings_batch.assert_not_called()
        status, payload = self.post(app, "/api/layout", {"layout": {}})
        self.assertEqual((status, payload), (200, {"ok": True}))
        app.set_layout.assert_called_once_with({"layout": {}})
        status, _ = self.post(app, "/api/settings/other", {})
        self.assertEqual(status, 404)


class MainArgvTests(unittest.TestCase):
    def test_explicit_empty_argv_is_not_replaced_by_sys_argv(self) -> None:
        sentinel = RuntimeError("stop before starting a server")
        with mock.patch.object(server, "GIO_IMPORT_ERROR", None), \
                mock.patch.object(sys, "argv", ["settings_server.py", "--port", "1"]), \
                mock.patch.object(server, "parse_args", side_effect=sentinel) as parse, \
                self.assertRaises(RuntimeError):
            server.main([])
        parse.assert_called_once_with([])

    def test_empty_argv_is_parsed_not_sys_argv(self) -> None:
        # Required options are missing from [], so argparse exits; had sys.argv
        # been used instead, App would have been built and a server started.
        argv = [
            "settings_server.py", "--schema-dir", "/x", "--web-dir", "/x",
            "--icons-dir", "/x", "--cache-dir", "/x",
        ]
        with mock.patch.object(server, "GIO_IMPORT_ERROR", None), \
                mock.patch.object(sys, "argv", argv), \
                mock.patch.object(server, "App") as app, \
                contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit):
            server.main([])
        app.assert_not_called()

    def test_none_falls_back_to_sys_argv(self) -> None:
        with mock.patch.object(server, "GIO_IMPORT_ERROR", None), \
                mock.patch.object(sys, "argv", ["settings_server.py", "--port", "7"]), \
                mock.patch.object(server, "parse_args", side_effect=RuntimeError) as parse, \
                self.assertRaises(RuntimeError):
            server.main(None)
        parse.assert_called_once_with(["--port", "7"])


class PersistOwnedKeysTests(unittest.TestCase):
    def app(self, path: Path) -> "server.App":
        app = object.__new__(server.App)
        app.backend = FakeBackend()
        app.cli_config_path = path
        app.provider_ids = {"claude"}
        app.backend.values["codex-workspace-options"] = ["Pro \u00b7 someone@example.com|ws-1"]
        return app

    def test_owned_keys_are_never_written_to_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            app.set_setting("meter-style", "bar")
            text = path.read_text()
            gnome = tomllib.loads(text)["gnome"]
            self.assertEqual(gnome["meter-style"], "bar")
            for key in server.EXTENSION_OWNED_KEYS:
                self.assertNotIn(key, gnome)
            self.assertNotIn("someone@example.com", text)

    def test_set_layout_does_not_mirror_popup_layout(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            app.set_layout({"layout": SetLayoutTests.layout, "settings": {"layout-gap": 8}})
            self.assertNotEqual(app.backend.values["popup-layout"], "")
            gnome = tomllib.loads(path.read_text())["gnome"]
            self.assertEqual(gnome["layout-gap"], 8)
            self.assertNotIn("popup-layout", gnome)

    def test_next_save_removes_leaked_copies_and_keeps_the_rest(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text(
                'enabled = ["claude"]\n\n[gnome]\n# mine\n'
                'codex-workspace-options = [\n  "Pro \u00b7 someone@example.com|ws-1",\n]\n'
                "warning-threshold = 25\n",
                encoding="utf-8",
            )
            self.app(path).set_setting("meter-style", "bar")
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("someone@example.com", text)
            self.assertIn("# mine", text)
            gnome = tomllib.loads(text)["gnome"]
            # warning-threshold retired from the schema: the stale [gnome]
            # copy is dropped together with the leaked owned keys.
            self.assertNotIn("warning-threshold", gnome)
            self.assertNotIn("codex-workspace-options", gnome)

    def test_persist_without_changes_does_not_rewrite_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            app.set_setting("meter-style", "bar")
            with mock.patch.object(server, "atomic_write_text") as write:
                app.set_setting("meter-style", "bar")
            write.assert_not_called()


class FakeVariant:
    def __init__(self, type_string: str, value: object) -> None:
        if type_string == "i" and not -(2**31) <= value < 2**31:
            raise OverflowError("int32")
        self.type_string, self.value = type_string, value

    def unpack(self) -> object:
        return self.value


class FakeSchemaKey:
    def __init__(self, type_string: str, rng: tuple | None, choices: list[str] | None) -> None:
        self.type_string, self.rng, self.choices = type_string, rng, choices

    def get_value_type(self) -> "FakeSchemaKey":
        return self

    def dup_string(self) -> str:
        return self.type_string

    def range_check(self, variant: FakeVariant) -> bool:
        if self.rng is not None:
            return self.rng[0] <= variant.value <= self.rng[1]
        if self.choices is not None:
            return variant.value in self.choices
        return True

    def get_range(self) -> FakeVariant:
        if self.rng is not None:
            return FakeVariant("(sv)", ("range", self.rng))
        return FakeVariant("(sv)", ("enum", self.choices))


class FakeGSettings:
    """Fake Gio.Settings: delay mode keeps writes pending until apply()."""

    def __init__(self, accept: bool = True, stored: dict | None = None) -> None:
        self.stored = stored if stored is not None else {"circle-radius": 16, "gauge-percent": "percent"}
        self.accept = accept
        self.delayed = False
        self.pending: dict[str, object] = {}
        self.applies = 0
        self.reverts = 0

    def delay(self) -> None:
        self.delayed = True

    def apply(self) -> None:
        self.applies += 1
        self.stored.update(self.pending)
        self.pending = {}

    def revert(self) -> None:
        self.reverts += 1
        self.pending = {}

    def set_value(self, key: str, variant: FakeVariant) -> bool:
        if not self.accept:
            return False
        if self.delayed:
            self.pending[key] = variant.value
        else:
            self.stored[key] = variant.value
        return True

    def get_value(self, key: str) -> FakeVariant:
        # Like Gio.Settings in delay mode, a read sees the pending value.
        return FakeVariant("x", self.pending.get(key, self.stored[key]))


class FakeGio:
    """Hands out delayed settings objects sharing the backend's store."""

    created: list[FakeGSettings] = []
    store: dict = {}
    accept = True

    syncs = 0
    sync_raises = False

    class Settings:
        @staticmethod
        def new_full(schema: object, backend: object, path: object) -> FakeGSettings:
            settings = FakeGSettings(FakeGio.accept, FakeGio.store)
            FakeGio.created.append(settings)
            return settings

        @staticmethod
        def sync() -> None:
            FakeGio.syncs += 1
            if FakeGio.sync_raises:
                raise RuntimeError("dconf unavailable")


class FakeGLib:
    Variant = FakeVariant


class CardTitleSettingsTests(unittest.TestCase):
    key = "show-card-title"

    def setUp(self) -> None:
        extension = SERVER_PATH.parent
        schema_dir = extension / "schemas"
        schema_file = schema_dir / f"{server.SCHEMA_ID}.gschema.xml"
        xml = ElementTree.parse(schema_file)
        defaults = {}
        schema_keys = {}
        for key in (self.key, "show-org-name", "show-user-info"):
            element = xml.find(f"schema/key[@name='{key}']")
            self.assertIsNotNone(element)
            defaults[key] = json.loads(element.findtext("default"))
            schema_keys[key] = FakeSchemaKey(element.attrib["type"], None, None)
        self.assertIs(defaults[self.key], True)
        self.assertEqual(schema_keys[self.key].type_string, "b")
        self.defaults = defaults

        self.gio = mock.Mock()
        schema = self.gio.SettingsSchemaSource.new_from_directory.return_value.lookup.return_value
        schema.list_keys.return_value = list(schema_keys)
        schema.get_key.side_effect = schema_keys.__getitem__
        self.enterContext(mock.patch.multiple(server, Gio=self.gio, GLib=FakeGLib))
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = directory / "config.toml"
        self.args = server.parse_args([
            "--schema-dir", str(schema_dir), "--web-dir", str(extension / "web-settings"),
            "--icons-dir", str(extension / "icons"), "--cache-dir", str(directory),
            "--config-dir", str(directory),
        ])

    def start_app(self) -> "server.App":
        stored = self.defaults.copy()
        self.gio.Settings.new_full.side_effect = lambda *_: FakeGSettings(stored=stored)
        return server.App(self.args)

    def test_default_is_mirrored_and_saved_choice_is_restored_at_startup(self) -> None:
        self.config.write_text('enabled = ["claude"]\n')
        app = self.start_app()
        self.assertEqual(app.state()["keys"][self.key], "b")
        self.assertIs(app.state()["settings"][self.key], True)
        self.assertIs(server.read_gnome_section(self.config)[self.key], True)
        self.assertIs(app.set_setting(self.key, False), False)
        self.assertIs(server.read_gnome_section(self.config)[self.key], False)
        restarted = self.start_app()
        self.assertIs(restarted.state()["settings"][self.key], False)
        self.assertIs(restarted.set_setting(self.key, True), True)
        self.assertIs(server.read_gnome_section(self.config)[self.key], True)

    def test_batch_updates_title_and_organization_without_touching_user_info(self) -> None:
        self.config.write_text('[gnome]\nshow-user-info = false\n')
        app = self.start_app()
        changes = {self.key: False, "show-org-name": False}
        self.assertEqual(app.set_settings_batch({"settings": changes}), changes)
        expected = {**changes, "show-user-info": False}
        self.assertEqual(server.read_gnome_section(self.config), expected)
        # state() merges the shared [display] thresholds into settings.
        self.assertEqual(
            self.start_app().state()["settings"],
            {**expected, "warning-threshold": 30, "critical-threshold": 10},
        )

    def test_non_booleans_do_not_change_state_or_config(self) -> None:
        self.config.write_text(f"[gnome]\n{self.key} = false\n")
        app = self.start_app()
        before = self.config.read_bytes()
        for value in (0, "true", None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "expects a boolean"):
                app.set_setting(self.key, value)
        self.assertIs(app.state()["settings"][self.key], False)
        self.assertEqual(self.config.read_bytes(), before)


class SettingsBackendSetTests(unittest.TestCase):
    def backend(self, accept: bool = True) -> "server.SettingsBackend":
        backend = object.__new__(server.SettingsBackend)
        keys = {
            "circle-radius": FakeSchemaKey("i", (10, 32), None),
            "gauge-percent": FakeSchemaKey("s", None, ["percent", "number", "hidden"]),
        }
        backend.schema = type("Schema", (), {"get_key": staticmethod(lambda key: keys[key])})()
        backend.settings = FakeGSettings(accept)
        backend.keys = set(keys)
        return backend

    def setUp(self) -> None:
        self.original = server.GLib
        server.GLib = FakeGLib

    def tearDown(self) -> None:
        server.GLib = self.original

    def test_valid_value_is_written(self) -> None:
        backend = self.backend()
        self.assertEqual(backend.set("circle-radius", 20), 20)
        self.assertEqual(backend.set("gauge-percent", "number"), "number")

    def test_out_of_range_raises_with_bounds(self) -> None:
        backend = self.backend()
        with self.assertRaisesRegex(ValueError, "between 10 and 32"):
            backend.set("circle-radius", 500)
        self.assertEqual(backend.settings.stored["circle-radius"], 16)

    def test_bad_choice_raises_with_choices(self) -> None:
        backend = self.backend()
        with self.assertRaisesRegex(ValueError, "percent, number, hidden"):
            backend.set("gauge-percent", "bogus")
        self.assertEqual(backend.settings.stored["gauge-percent"], "percent")

    def test_int32_overflow_raises(self) -> None:
        with self.assertRaises(ValueError):
            self.backend().set("circle-radius", 2**40)

    def test_set_value_false_raises(self) -> None:
        with self.assertRaisesRegex(ValueError, "rejected"):
            self.backend(accept=False).set("circle-radius", 20)

    def batched(self, accept: bool = True) -> "server.SettingsBackend":
        backend = self.backend(accept)
        FakeGio.created = []
        FakeGio.store = backend.settings.stored
        FakeGio.accept = accept
        FakeGio.syncs = 0
        FakeGio.sync_raises = False
        original = server.Gio
        server.Gio = FakeGio
        self.addCleanup(setattr, server, "Gio", original)
        return backend

    def test_batch_applies_once_and_hides_writes_until_then(self) -> None:
        backend = self.batched()
        with backend.batch():
            self.assertEqual(backend.set("circle-radius", 20), 20)
            backend.set("gauge-percent", "number")
            # A second reader still sees the committed state.
            self.assertEqual(backend.get("circle-radius"), 16)
            self.assertEqual(backend.get("gauge-percent"), "percent")
        self.assertEqual(len(FakeGio.created), 1)
        delayed = FakeGio.created[0]
        self.assertEqual((delayed.applies, delayed.reverts), (1, 0))
        self.assertEqual(backend.get("circle-radius"), 20)
        self.assertEqual(backend.get("gauge-percent"), "number")

    def test_batch_failure_reverts_and_applies_nothing(self) -> None:
        backend = self.batched()
        with self.assertRaisesRegex(ValueError, "between 10 and 32"):
            with backend.batch():
                backend.set("gauge-percent", "number")
                backend.set("circle-radius", 500)
        delayed = FakeGio.created[0]
        self.assertEqual((delayed.applies, delayed.reverts), (0, 1))
        self.assertEqual(backend.settings.stored, {"circle-radius": 16, "gauge-percent": "percent"})

    def test_batch_set_value_false_reverts(self) -> None:
        backend = self.batched(accept=False)
        with self.assertRaisesRegex(ValueError, "rejected"):
            with backend.batch():
                backend.set("circle-radius", 20)
        self.assertEqual((FakeGio.created[0].applies, FakeGio.created[0].reverts), (0, 1))

    def test_single_key_set_after_a_batch_is_written_straight_through(self) -> None:
        backend = self.batched()
        with backend.batch():
            backend.set("circle-radius", 20)
        backend.set("circle-radius", 24)
        self.assertEqual(backend.settings.stored["circle-radius"], 24)
        self.assertFalse(backend.settings.delayed)
        self.assertEqual(len(FakeGio.created), 1)

    def test_failed_batch_does_not_leave_later_writes_pending(self) -> None:
        backend = self.batched()
        with self.assertRaises(ValueError):
            with backend.batch():
                backend.set("circle-radius", 500)
        backend.set("circle-radius", 24)
        self.assertEqual(backend.settings.stored["circle-radius"], 24)

    def test_batches_do_not_nest(self) -> None:
        backend = self.batched()
        with backend.batch():
            with self.assertRaises(RuntimeError):
                with backend.batch():
                    pass
        self.assertEqual((FakeGio.created[0].applies, FakeGio.created[0].reverts), (1, 0))


class DconfSyncTests(unittest.TestCase):
    def test_backend_set_and_batch_flush_dconf(self) -> None:
        helper = SettingsBackendSetTests()
        backend = helper.batched()
        helper.setUp()
        self.addCleanup(helper.tearDown)
        backend.set("circle-radius", 20)
        self.assertEqual(FakeGio.syncs, 1)
        with backend.batch():
            backend.set("circle-radius", 22)
            backend.set("gauge-percent", "number")
            self.assertEqual(FakeGio.syncs, 1)  # nothing is committed inside the block
        self.assertEqual(FakeGio.syncs, 2)
        self.assertEqual((FakeGio.created[0].applies, FakeGio.created[0].reverts), (1, 0))

    def test_reverted_batch_does_not_sync(self) -> None:
        helper = SettingsBackendSetTests()
        backend = helper.batched()
        helper.setUp()
        self.addCleanup(helper.tearDown)
        with self.assertRaises(ValueError):
            with backend.batch():
                backend.set("circle-radius", 500)
        self.assertEqual(FakeGio.syncs, 0)

    def test_failing_sync_is_harmless(self) -> None:
        helper = SettingsBackendSetTests()
        backend = helper.batched()
        helper.setUp()
        self.addCleanup(helper.tearDown)
        FakeGio.sync_raises = True
        with contextlib.redirect_stderr(io.StringIO()) as captured:
            self.assertEqual(backend.set("circle-radius", 20), 20)
            with backend.batch():
                backend.set("circle-radius", 22)
        self.assertEqual(backend.get("circle-radius"), 22)
        self.assertIn("dconf sync failed", captured.getvalue())

    def test_sync_without_gio_does_not_raise(self) -> None:
        backend = object.__new__(server.SettingsBackend)
        with mock.patch.object(server, "Gio", None), contextlib.redirect_stderr(io.StringIO()):
            backend.sync()

    def make_app(self) -> "server.App":
        app = object.__new__(server.App)
        app.backend = FakeBackend()
        app.stop_event = threading.Event()
        app.httpd = None
        return app

    def test_stop_without_server_flushes(self) -> None:
        app = self.make_app()
        app.stop()
        self.assertTrue(app.stop_event.is_set())
        self.assertEqual(app.backend.syncs, 1)

    def test_stop_flushes_before_the_server_is_shut_down(self) -> None:
        app = self.make_app()
        order: list[str] = []
        app.backend.sync = lambda: order.append("sync")  # type: ignore[method-assign]
        done = threading.Event()

        class Httpd:
            def shutdown(self) -> None:
                order.append("shutdown")
                done.set()

        app.httpd = Httpd()  # type: ignore[assignment]
        app.stop()
        self.assertTrue(done.wait(5))
        self.assertEqual(order, ["sync", "shutdown"])

    def test_flush_survives_a_failing_backend(self) -> None:
        app = self.make_app()
        app.backend.sync_raises = True
        with contextlib.redirect_stderr(io.StringIO()):
            app.flush()
        self.assertEqual(app.backend.syncs, 1)


class SecretStoreTests(unittest.TestCase):
    def test_secret_is_written_private_and_never_read_back(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "config"
            store = server.SecretStore(PROVIDERS, directory)
            self.assertFalse(store.configured("copilot"))
            self.assertTrue(store.set("copilot", "GITHUB_TOKEN", "dummy"))
            self.assertTrue(store.configured("copilot"))
            path = directory / "copilot.conf"
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(path.read_text().strip().splitlines()[-1], "GITHUB_TOKEN=dummy")
            self.assertFalse(store.set("copilot", "GITHUB_TOKEN", ""))
            self.assertFalse(store.configured("copilot"))

    def test_secret_rejects_multiline_values(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = server.SecretStore(PROVIDERS, Path(temporary))
            with self.assertRaises(ValueError):
                store.set("copilot", "GITHUB_TOKEN", "good\nINJECTED=yes")

    def test_secret_rejects_fields_not_belonging_to_provider(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = server.SecretStore(PROVIDERS, Path(temporary))
            with self.assertRaises(ValueError):
                store.set("copilot", "ZAI_TOKEN", "nope")
            with self.assertRaises(ValueError):
                store.set("unknown", "GITHUB_TOKEN", "nope")


class SecretLineBoundaryTests(unittest.TestCase):
    BOUNDARIES = ["\u2028", "\u2029", "\x85", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e"]

    def test_set_rejects_every_str_splitlines_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = server.SecretStore(PROVIDERS, Path(temporary))
            for boundary in self.BOUNDARIES:
                for value in (f"abc{boundary}def", f"abc{boundary}"):
                    with self.subTest(value=repr(value)):
                        with self.assertRaisesRegex(ValueError, "line-break"):
                            store.set("zai", "ZAI_TOKEN", value)
            self.assertFalse((Path(temporary) / "zai.conf").exists())

    def test_save_secret_value_rejects_them_too(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "zai.conf"
            for boundary in self.BOUNDARIES:
                with self.subTest(boundary=repr(boundary)):
                    with self.assertRaises(ValueError):
                        toml_edit.save_secret_value(path, "ZAI_TOKEN", f"abc{boundary}def")
            self.assertFalse(path.exists())

    def test_plain_unicode_values_are_still_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = server.SecretStore(PROVIDERS, Path(temporary))
            self.assertTrue(store.set("zai", "ZAI_TOKEN", "tök\u00e9n-\u4e2d"))
            self.assertEqual(toml_edit.load_secret_value(Path(temporary) / "zai.conf", "ZAI_TOKEN"), "tök\u00e9n-\u4e2d")

    def test_loaders_and_server_read_a_value_with_a_boundary_the_same_way(self) -> None:
        # A hand-edited file can still hold one; every reader must then agree.
        from providers import copilot, zai

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "zai.conf"
            path.write_bytes("# note\r\nZAI_TOKEN=abc\u2028def\r\nOTHER=1\r\n".encode())
            self.assertEqual(toml_edit.load_secret_value(path, "ZAI_TOKEN"), "abc\u2028def")
            self.assertEqual(zai.load_zai_config(path)["ZAI_TOKEN"], "abc\u2028def")
            store = server.SecretStore(PROVIDERS, Path(temporary))
            self.assertTrue(store.configured("zai"))

            other = Path(temporary) / "copilot.conf"
            other.write_text("GITHUB_TOKEN=x\x0cy\nCOPILOT_QUOTA=5\n")
            config = copilot.load_copilot_config(other)
            self.assertEqual(config["GITHUB_TOKEN"], "x\x0cy")
            self.assertEqual(config["COPILOT_QUOTA"], 5)

    def test_every_loader_keeps_crlf_files_working(self) -> None:
        from providers import deepseek, moonshot, openrouter, zen

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "d.conf").write_bytes(b"DEEPSEEK_API_KEY=k1\r\n")
            (directory / "o.conf").write_bytes(b"OPENROUTER_API_KEY=k2\r\n")
            (directory / "m.conf").write_bytes(b"MOONSHOT_API_KEY=k3\r\n")
            (directory / "z.conf").write_bytes(b"WORKSPACE_ID=wrk_1\r\n")
            self.assertEqual(deepseek.load_deepseek_config(directory / "d.conf")["DEEPSEEK_API_KEY"], "k1")
            self.assertEqual(openrouter.load_openrouter_config(directory / "o.conf")["OPENROUTER_API_KEY"], "k2")
            self.assertEqual(moonshot.load_moonshot_config(directory / "m.conf")["MOONSHOT_API_KEY"], "k3")
            self.assertEqual(zen.load_zen_config(directory / "z.conf")["WORKSPACE_ID"], "wrk_1")


class SecretStoreUnreadableFileTests(unittest.TestCase):
    ORIGINAL = "# my notes\nOTHER=keep\nZAI_TOKEN=old\n"

    def store(self, temporary: str) -> tuple["server.SecretStore", Path]:
        directory = Path(temporary)
        path = directory / "zai.conf"
        path.write_text(self.ORIGINAL)
        return server.SecretStore(PROVIDERS, directory), path

    def test_permission_error_leaves_the_file_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store, path = self.store(temporary)
            real = open

            def deny(file: object, *args: object, **kwargs: object) -> object:
                if file == path:
                    raise PermissionError(13, "Permission denied", str(path))
                return real(file, *args, **kwargs)

            with mock.patch.object(toml_edit, "open", deny, create=True):
                with self.assertRaises(server.SettingsError) as raised:
                    store.set("zai", "ZAI_TOKEN", "new")
            self.assertIsInstance(raised.exception, server.CredentialFileError)
            self.assertEqual(raised.exception.code, "credential_unreadable")
            self.assertIn(str(path), str(raised.exception))
            self.assertIn("Permission denied", str(raised.exception))
            self.assertEqual(path.read_text(), self.ORIGINAL)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores file modes")
    def test_chmod_000_leaves_the_file_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store, path = self.store(temporary)
            path.chmod(0)
            try:
                with self.assertRaises(server.CredentialFileError):
                    store.set("zai", "ZAI_TOKEN", "new")
            finally:
                path.chmod(0o600)
            self.assertEqual(path.read_text(), self.ORIGINAL)

    def test_undecodable_file_raises_settings_error_not_value_error(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store, path = self.store(temporary)
            path.write_bytes(b"ZAI_TOKEN=\xff\xfe\n")
            with self.assertRaises(server.CredentialFileError) as raised:
                store.set("zai", "ZAI_TOKEN", "new")
            self.assertNotIsInstance(raised.exception, ValueError)
            self.assertIn(str(path), str(raised.exception))
            self.assertEqual(path.read_bytes(), b"ZAI_TOKEN=\xff\xfe\n")
            self.assertFalse(store.configured("zai"))  # state() must not crash on it

    def test_set_waits_for_the_cross_process_file_lock(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store, path = self.store(temporary)
            done = threading.Event()

            def work() -> None:
                store.set("zai", "ZAI_TOKEN", "new")
                done.set()

            with toml_edit.file_lock(path):
                thread = threading.Thread(target=work)
                thread.start()
                self.assertFalse(done.wait(0.3))
                self.assertEqual(path.read_text(), self.ORIGINAL)
            thread.join(5)
            self.assertTrue(done.is_set())
            self.assertEqual(path.read_text(), "# my notes\nOTHER=keep\nZAI_TOKEN=new\n")

    def test_crlf_endings_and_mode_survive(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store, path = self.store(temporary)
            path.write_bytes(b"# notes\r\nOTHER=keep\r\nZAI_TOKEN=old\r\n")
            path.chmod(0o644)
            self.assertTrue(store.set("zai", "ZAI_TOKEN", "new"))
            self.assertEqual(path.read_bytes(), b"# notes\r\nOTHER=keep\r\nZAI_TOKEN=new\r\n")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertTrue(store.configured("zai"))

    def test_server_and_cli_write_identical_bytes_on_mixed_endings(self) -> None:
        import agent_quota
        original = b"# a\r\nOTHER=1\nZAI_TOKEN=old\r\n\nLAST=2\n"
        with tempfile.TemporaryDirectory() as temporary:
            store, path = self.store(temporary)
            path.write_bytes(original)
            store.set("zai", "ZAI_TOKEN", "new")
            by_server = path.read_bytes()
            path.write_bytes(original)
            agent_quota._save_secret_value(path, "ZAI_TOKEN", "new")
            self.assertEqual(path.read_bytes(), by_server)

    def test_missing_file_is_still_created(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "config"
            store = server.SecretStore(PROVIDERS, directory)
            self.assertTrue(store.set("zai", "ZAI_TOKEN", "new"))
            self.assertEqual(
                (directory / "zai.conf").read_text(),
                "# Managed by Agent Quota GNOME extension\nZAI_TOKEN=new\n",
            )

    def test_existing_file_is_updated_preserving_other_lines(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store, path = self.store(temporary)
            store.set("zai", "ZAI_TOKEN", "new")
            self.assertEqual(path.read_text(), "# my notes\nOTHER=keep\nZAI_TOKEN=new\n")


class PrivateFileTests(unittest.TestCase):
    def test_info_file_is_private(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "settings-server.json"
            server.write_private_json(path, {"token": "x"})
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(json.loads(path.read_text()), {"token": "x"})

    def test_symlinked_config_is_written_through(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            real = Path(temporary) / "dotfiles" / "config.toml"
            real.parent.mkdir()
            real.write_text('enabled = ["claude"]\n')
            real.chmod(0o600)
            link = Path(temporary) / "config.toml"
            link.symlink_to(real)
            server.write_gnome_section(link, {"meter-style": "bar"})
            self.assertTrue(link.is_symlink())
            self.assertEqual(tomllib.loads(real.read_text())["gnome"], {"meter-style": "bar"})
            self.assertEqual(stat.S_IMODE(real.stat().st_mode), 0o600)
            # Only the real file: no sidecar lock, no stray temp files.
            self.assertEqual(sorted(item.name for item in real.parent.iterdir()), ["config.toml"])

    def test_config_mode_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            path.chmod(0o644)
            server.write_gnome_section(path, {"a": 1})
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
            path.chmod(0o600)
            server.write_gnome_section(path, {"a": 2})
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_existing_directory_mode_is_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "cfg"
            directory.mkdir()
            directory.chmod(0o755)
            path = directory / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            server.write_gnome_section(path, {"a": 1})
            server.write_private_json(directory / "info.json", {"a": 1})
            server.SecretStore(PROVIDERS, directory).set("zai", "ZAI_TOKEN", "t")
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE((directory / "info.json").stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(server.SecretStore(PROVIDERS, directory)._file("zai").stat().st_mode), 0o600)

    def test_symlinked_directory_is_not_chmodded(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            real = Path(temporary) / "dotfiles"
            real.mkdir()
            real.chmod(0o755)
            link = Path(temporary) / "cfg"
            link.symlink_to(real)
            path = link / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            with mock.patch.object(server.os, "chmod", side_effect=PermissionError) as chmod:
                server.write_gnome_section(path, {"a": 1})
                server.write_private_json(link / "info.json", {"a": 1})
                server.SecretStore(PROVIDERS, link).set("zai", "ZAI_TOKEN", "t")
            chmod.assert_not_called()
            self.assertEqual(stat.S_IMODE(real.stat().st_mode), 0o755)
            self.assertEqual(tomllib.loads(path.read_text())["gnome"], {"a": 1})

    def test_new_directory_is_private_and_chmod_failure_is_harmless(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            created = Path(temporary) / "a" / "cfg"
            old = os.umask(0)
            try:
                self.assertTrue(server.ensure_private_dir(created))
                self.assertFalse(server.ensure_private_dir(created))
            finally:
                os.umask(old)
            self.assertEqual(stat.S_IMODE(created.stat().st_mode), 0o700)
            (created / "config.toml").write_text('enabled = ["claude"]\n')
            server.write_gnome_section(created / "config.toml", {"a": 1})
            self.assertEqual(stat.S_IMODE(created.stat().st_mode), 0o700)
            other = Path(temporary) / "b"
            with mock.patch.object(server.os, "chmod", side_effect=PermissionError):
                server.write_private_json(other / "info.json", {"a": 1})
            self.assertEqual(json.loads((other / "info.json").read_text()), {"a": 1})

    def test_write_gnome_section_waits_for_the_cross_process_lock(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            done = threading.Event()

            def work() -> None:
                server.write_gnome_section(path, {"meter-style": "bar"})
                done.set()

            with toml_edit.file_lock(path):
                thread = threading.Thread(target=work)
                thread.start()
                self.assertFalse(done.wait(0.3))
                self.assertNotIn("gnome", tomllib.loads(path.read_text()))
            thread.join(5)
            self.assertTrue(done.is_set())
            self.assertEqual(tomllib.loads(path.read_text())["gnome"], {"meter-style": "bar"})

    def test_missing_config_does_not_create_directory_or_lock(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "absent" / "config.toml"
            self.assertFalse(server.write_gnome_section(path, {"a": 1}))
            self.assertFalse(path.parent.exists())

    def test_secret_file_is_narrowed_to_private(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "x.conf"
            path.write_text("A=1\n")
            path.chmod(0o644)
            server.atomic_write_text(path, "A=2\n", 0o600)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_info_file_removed_only_by_its_owner(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "settings-server.json"
            server.write_private_json(path, {"pid": 100, "token": "new"})
            server.remove_info_file(path, 99, "old")
            self.assertTrue(path.exists())
            server.remove_info_file(path, 100, "old")
            self.assertTrue(path.exists())
            server.remove_info_file(path, 100, "new")
            self.assertFalse(path.exists())
            server.remove_info_file(path, 100, "new")  # already gone

    def test_concurrent_secret_writes_stay_private(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = server.SecretStore(PROVIDERS, Path(temporary))
            errors: list[BaseException] = []

            def work(index: int) -> None:
                try:
                    for step in range(20):
                        store.set("zai", "ZAI_TOKEN", f"t{index}-{step}")
                except BaseException as error:  # pragma: no cover
                    errors.append(error)

            threads = [threading.Thread(target=work, args=(index,)) for index in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(errors, [])
            path = Path(temporary) / "zai.conf"
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(path.read_text().count("ZAI_TOKEN="), 1)
            self.assertEqual(
                sorted(item.name for item in Path(temporary).iterdir()), ["zai.conf"])


if __name__ == "__main__":
    unittest.main()


class ConfigErrorReportingTests(unittest.TestCase):
    """Failures mirroring to config.toml are reported, a missing file is not."""

    def app(self, path: Path) -> "server.App":
        app = object.__new__(server.App)
        app.backend = FakeBackend()
        app.cli_config_path = path
        app.provider_ids = {"claude"}
        app.providers = []
        app.browsers = [""]
        app.secrets = mock.Mock(configured=lambda _id: False)
        return app

    def test_missing_config_is_silent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            app = self.app(path)
            app._apply_cli_config()
            self.assertEqual(app.set_setting("layout-gap", 8), 8)
            self.assertIsNone(app.config_error)
            self.assertIsNone(app.state()["configError"])
            self.assertFalse(path.exists())

    def test_state_ignores_removed_providers_in_saved_lists(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["removed-provider", "claude"]\n')
            app = self.app(path)
            app.backend.values.update({
                "providers": ["removed-provider", "claude"],
                "provider-order": ["removed-provider"],
                "hidden-metrics": ["removed-provider:Balance", "claude:7d"],
                "metric-options": ["removed-provider:Balance", "claude:7d"],
            })
            state = app.state()
            self.assertEqual(state["cliEnabled"], ["claude"])
            self.assertEqual(state["settings"]["providers"], ["claude"])
            self.assertEqual(state["settings"]["provider-order"], [])
            self.assertEqual(state["settings"]["hidden-metrics"], ["claude:7d"])
            self.assertEqual(state["metricOptions"], {"claude": ["7d"]})

    def test_gemini_accounts_state_and_label_edits_keep_secrets_private(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            app = self.app(directory / "config.toml")
            store = app.secrets = server.SecretStore([{"id": "gemini"}], directory)
            labels = {"plan": "Pro", "user": "me@example.com"}
            store.set_gemini_labels(labels)
            saved = store.set_gemini_accounts([{"key": "private-token", "title": "Work"}], [])
            state = app.state()
            self.assertEqual(state["geminiLabels"], labels)
            self.assertEqual(state["geminiAccounts"], saved)
            self.assertIsNone(state["geminiAccountsError"])
            self.assertNotIn("private-token", json.dumps(state))
            store.set_gemini_labels({"plan": "Ultra", "user": ""})
            self.assertEqual(store.gemini_accounts(), saved)
            self.assertEqual(store.set_gemini_accounts([], saved), [])
            self.assertEqual(store.gemini_labels()["plan"], "Ultra")

    def test_gemini_save_is_not_stalled_by_an_active_token_exchange(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            app = self.app(directory / "config.toml")
            store = app.secrets = server.SecretStore([{"id": "gemini"}], directory)
            saved = store.set_gemini_accounts(
                [{"key": "refresh-token", "title": "Work"}], []
            )
            path = directory / "gemini.conf"
            account = gemini_accounts.load_saved_accounts(path)[0]
            in_exchange = threading.Event()
            release = threading.Event()

            def exchange(token: str) -> tuple[str, str]:
                in_exchange.set()
                release.wait(5)
                return "access-token", "rotated-token"

            refresh = threading.Thread(target=gemini_accounts.refresh_saved_account, args=(
                account, exchange, path), kwargs={"deadline": time.monotonic() + 20})
            refresh.start()
            self.assertTrue(in_exchange.wait(2))
            timer = threading.Timer(0.6, release.set)
            timer.start()
            started = time.monotonic()
            try:
                updated = store.set_gemini_accounts(
                    [{"index": 1, "title": "Renamed"}], saved
                )
                elapsed = time.monotonic() - started
                read_started = time.monotonic()
                state = app.state()
                read_elapsed = time.monotonic() - read_started
            finally:
                timer.cancel()
                release.set()
                refresh.join(5)
            self.assertFalse(refresh.is_alive())
            self.assertLess(elapsed, 0.3)
            self.assertLess(read_elapsed, 0.3)
            self.assertEqual(updated[0]["title"], "Renamed")
            self.assertEqual(state["geminiAccounts"], updated)
            final = gemini_accounts.load_saved_accounts(path)[0]
            self.assertEqual((final["key"], final["title"]), ("rotated-token", "Renamed"))

    def test_gemini_accounts_unreadable_file_and_missing_provider(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            app = self.app(directory / "config.toml")
            app.secrets = server.SecretStore([{"id": "gemini"}], directory)
            path = directory / "gemini.conf"
            path.write_bytes(b"private-token\xff")
            state = app.state()
            self.assertEqual(state["geminiAccounts"], [])
            self.assertIn("gemini.conf", state["geminiAccountsError"])
            self.assertNotIn("private-token", state["geminiAccountsError"])
            with self.assertRaises(server.CredentialFileError):
                app.secrets.set_gemini_accounts([], [])
            self.assertEqual(path.read_bytes(), b"private-token\xff")
            store = server.SecretStore([], directory)
            self.assertEqual(store.gemini_accounts(), [])
            with self.assertRaises(ValueError):
                store.set_gemini_accounts([], [])
    def test_zen_state_excludes_legacy_and_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            toml_edit, "lock_dir", return_value=Path(tmp) / "locks"
        ):
            app = self.app(Path(tmp) / "config.toml")
            app.secrets = server.SecretStore([{"id": "zen"}], Path(tmp))
            path = Path(tmp) / "zen.conf"
            path.write_text("WORKSPACE_ID=wrk_legacy\nAPI_KEY=private-value\n")
            self.assertEqual(app.state()["zenWorkspaces"], [])
            saved = app.secrets.set_zen_workspaces([{"workspaceId": "wrk_123"}], [])
            state = app.state()
            self.assertEqual(saved, [{"index": 1, "workspaceId": "wrk_123", "title": ""}])
            self.assertEqual(state["zenWorkspaces"], saved)
            self.assertIsNone(state["zenWorkspacesError"])
            self.assertNotIn("private-value", json.dumps(state))
            self.assertNotIn("wrk_legacy", json.dumps(state))
            with mock.patch.object(server, "load_saved_workspaces", side_effect=OSError("private-value")):
                state = app.state()
            self.assertEqual(state["zenWorkspaces"], [])
            self.assertTrue(state["zenWorkspacesError"])
            self.assertNotIn("private-value", json.dumps(state))

    def test_state_includes_the_gemini_labels(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = self.app(Path(temporary) / "config.toml")
            app.secrets = server.SecretStore(
                [{"id": "gemini", "title": "Gemini"}], Path(temporary))
            (Path(temporary) / "gemini.conf").write_text("GEMINI_PLAN=Pro\n")
            self.assertEqual(app.state()["geminiLabels"], {"plan": "Pro", "user": ""})

    def test_state_includes_enabled_providers_without_remembered_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["copilot", "codex", "claude"]\n')
            app = self.app(path)
            app.providers = [{"id": provider} for provider in ("copilot", "codex", "claude")]
            app.provider_ids = {"copilot", "codex", "claude"}
            app.backend.values["codex-workspace-options"] = ['{"id": "team", "label": "Codex Team"}']

            state = app.state()

        self.assertEqual(state["cliEnabled"], ["copilot", "codex", "claude"])
        self.assertEqual(state["providers"], app.providers)
        self.assertEqual(state["metricOptions"], {"claude": ["5h"]})
        self.assertEqual(state["settings"]["metric-options"], ["claude:5h"])
        self.assertEqual(state["workspaces"], [{"id": "team", "label": "Codex Team"}])

    def test_state_reads_the_file_once_per_table(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude", 3]\n')
            app = self.app(path)
            with mock.patch.object(server.tomllib, "load", wraps=server.tomllib.load) as load:
                state = app.state()
            # Two parses: one feeds cliEnabled and configError, one reads the
            # shared [display] thresholds. No third read for either field.
            self.assertEqual(load.call_count, 2)
            self.assertEqual(state["cliEnabled"], ["claude"])
            self.assertIsNone(state["configError"])
            path.write_text("[gnome\n")
            with mock.patch.object(server.tomllib, "load", wraps=server.tomllib.load) as load:
                state = app.state()
            self.assertEqual(load.call_count, 2)
            self.assertIsNone(state["cliEnabled"])
            self.assertIn("could not be parsed", state["configError"])

    def test_unparseable_file_at_startup_sets_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"\n')
            app = self.app(path)
            app._apply_cli_config()
            self.assertIn(str(path), app.config_error)
            self.assertIn("could not be parsed", app.state()["configError"])
            self.assertEqual(path.read_text(), 'enabled = ["claude"\n')

    def test_set_setting_on_unparseable_file_raises_but_keeps_dconf(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text("[gnome\n")
            app = self.app(path)
            with self.assertRaises(server.SettingsError) as raised:
                app.set_setting("layout-gap", 8)
            message = str(raised.exception)
            self.assertTrue(message.startswith("saved in dconf, but "), message)
            self.assertIn(str(path), message)
            self.assertEqual(app.backend.values["layout-gap"], 8)  # no rollback
            self.assertEqual(path.read_text(), "[gnome\n")
            self.assertEqual(app.state()["configError"], app.config_error)
            self.assertIn("could not be parsed", app.config_error)
            self.assertIn("could not be updated", app.last_write_error)

    def test_set_layout_write_failure_raises_after_applying(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            layout = {"columns": 3, "providers": [{"id": "claude", "gaugeColumns": 1, "order": []}]}
            with mock.patch.object(server, "atomic_write_text", side_effect=PermissionError("read-only")):
                with self.assertRaises(server.SettingsError) as raised:
                    app.set_layout({"layout": layout, "settings": {"layout-gap": 8}})
            self.assertIn("read-only", str(raised.exception))
            self.assertEqual(app.backend.values["layout-gap"], 8)
            self.assertIn("read-only", app.config_error)
            self.assertIn("read-only", app.state()["configError"])

    def test_unsupported_gnome_form_reports_a_clear_config_error(self) -> None:
        cases = {
            'enabled = ["claude"]\ngnome = {layout-gap = 3}\n': "as an inline table",
            'enabled = ["claude"]\ngnome.layout-gap = 3\n': "as dotted keys",
        }
        for contents, form in cases.items():
            with self.subTest(form=form), tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary) / "config.toml"
                path.write_text(contents)
                app = self.app(path)
                with mock.patch.object(server.sys, "stderr", io.StringIO()):
                    app._apply_cli_config()
                self.assertIn(form, app.config_error)
                self.assertIn("convert it to a [gnome] table", app.state()["configError"])
                with mock.patch.object(server.sys, "stderr", io.StringIO()):
                    with self.assertRaises(server.SettingsError) as raised:
                        app.set_setting("layout-gap", 8)
                self.assertIn(form, str(raised.exception))
                self.assertNotIn("refusing to write invalid TOML", str(raised.exception))
                self.assertEqual(path.read_text(), contents)
                # The file is valid TOML, so the error stays until it is fixed.
                self.assertIn(form, app.config_error)

    def test_config_error_clears_after_a_successful_write(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text("[gnome\n")
            app = self.app(path)
            with self.assertRaises(server.SettingsError):
                app.set_setting("layout-gap", 8)
            self.assertIsNotNone(app.config_error)
            path.write_text('enabled = ["claude"]\n')  # the user fixed it
            app.set_setting("layout-gap", 9)
            self.assertIsNone(app.config_error)
            self.assertIsNone(app.state()["configError"])
            self.assertEqual(tomllib.loads(path.read_text())["gnome"]["layout-gap"], 9)

    def test_config_error_clears_when_startup_read_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n[gnome]\n')
            app = self.app(path)
            app.last_write_error = "stale"
            app._apply_cli_config()
            self.assertIsNone(app.config_error)
            self.assertIsNone(app.last_write_error)

    def test_fixing_the_file_after_startup_clears_the_banner(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"\n')
            app = self.app(path)
            app._apply_cli_config()
            self.assertIn("could not be parsed", app.state()["configError"])
            path.write_text('enabled = ["claude"]\n')  # fixed, no write happened
            self.assertIsNone(app.state()["configError"])

    def test_corrupting_the_file_after_startup_raises_the_banner(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            app._apply_cli_config()
            self.assertIsNone(app.state()["configError"])
            path.write_text("[gnome\n")
            self.assertIn(str(path), app.state()["configError"])
            path.write_bytes(b"enabled = \xff\n")
            self.assertIn("could not be", app.state()["configError"])

    def test_parse_write_failure_clears_once_the_file_parses(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text("[gnome\n")
            app = self.app(path)
            with self.assertRaises(server.SettingsError):
                app.set_setting("layout-gap", 8)
            path.write_text('enabled = ["claude"]\n')
            self.assertIsNone(app.state()["configError"])
            self.assertIsNone(app.last_write_error)

    def test_os_write_failure_persists_until_a_write_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            with mock.patch.object(server, "atomic_write_text", side_effect=PermissionError("read-only")):
                with self.assertRaises(server.SettingsError):
                    app.set_setting("layout-gap", 8)
            for _ in range(2):  # the file parses, yet the failure stays
                self.assertIn("read-only", app.state()["configError"])
            app.set_setting("layout-gap", 9)
            self.assertIsNone(app.state()["configError"])

    def test_file_removed_after_startup_is_silent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text("[gnome\n")
            app = self.app(path)
            app._apply_cli_config()
            self.assertIsNotNone(app.state()["configError"])
            path.unlink()
            self.assertIsNone(app.state()["configError"])

    def test_startup_topup_write_failure_sets_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            with mock.patch.object(server, "atomic_write_text", side_effect=OSError("disk full")):
                app._apply_cli_config()
            self.assertIn("disk full", app.config_error)


class WriteFailureAtomicityTests(unittest.TestCase):
    def app(self, path: Path) -> "server.App":
        app = object.__new__(server.App)
        app.backend = FakeBackend()
        app.cli_config_path = path
        return app

    def test_pair_is_one_value_replaced_together(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text("[gnome\n")
            app = self.app(path)
            app._record_write_failure("boom")
            self.assertEqual(app._write_failure, ("boom", True))
            self.assertEqual((app.last_write_error, app.last_write_error_was_parse), ("boom", True))
            path.write_text('enabled = []\n')
            app._record_write_failure("later")
            self.assertEqual(app._write_failure, ("later", False))
            app.last_write_error = None
            self.assertIsNone(app._write_failure)
            self.assertFalse(app.last_write_error_was_parse)

    def test_get_cannot_clear_a_failure_recorded_while_it_runs(self) -> None:
        # Deterministic interleaving: a POST records a parse failure while a GET
        # is inside config_error, after the GET read the (parsing) file.  The
        # error lock makes the POST wait, so its fresh failure is not cleared.
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text("enabled = []\n")
            app = self.app(path)
            app._write_failure = ("old parse failure", True)
            in_read = threading.Event()
            release = threading.Event()
            real = app._read_problem
            calls = []

            def slow_read() -> str | None:
                result = real()
                if threading.current_thread().name == "getter" and not calls:
                    calls.append(1)
                    in_read.set()
                    release.wait(5)
                return result

            app._read_problem = slow_read
            seen: list[object] = []
            getter = threading.Thread(target=lambda: seen.append(app.config_error), name="getter")
            getter.start()
            self.assertTrue(in_read.wait(5))
            path.write_text("[gnome\n")  # the file breaks, then the POST records it
            poster = threading.Thread(target=app._record_write_failure, args=("new failure",), name="poster")
            poster.start()
            poster.join(0.2)
            self.assertTrue(poster.is_alive())  # blocked on the error lock
            release.set()
            getter.join(5)
            poster.join(5)
            self.assertEqual(seen, [None])
            self.assertEqual(app._write_failure, ("new failure", True))

    def test_hammering_never_yields_a_mismatched_pair(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = []\n')
            app = self.app(path)
            stop = threading.Event()
            problems: list[object] = []

            def reader() -> None:
                while not stop.is_set():
                    failure = app._write_failure
                    if failure is not None and failure[0] not in ("a", "b"):
                        problems.append(failure)
                    app.config_error

            def writer(message: str) -> None:
                for _ in range(300):
                    app._record_write_failure(message)
                    app.last_write_error = None

            threads = [threading.Thread(target=reader) for _ in range(3)]
            writers = [threading.Thread(target=writer, args=(m,)) for m in "ab"]
            for thread in threads + writers:
                thread.start()
            for thread in writers:
                thread.join(30)
            stop.set()
            for thread in threads:
                thread.join(30)
            self.assertEqual(problems, [])
            self.assertFalse(any(t.is_alive() for t in threads + writers))


class SettingsErrorHttpTests(unittest.TestCase):
    def post(self, app: object, route: str, body: dict) -> tuple[int, dict]:
        return self.request(app, route, "POST", body)

    def request(self, app, route, method, body=None, token="good-token") -> tuple[int, dict]:
        import http.client
        app.token = "good-token"
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        httpd.daemon_threads = True
        httpd.app = app
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        connection = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
        connection.request(
            method, route, body=json.dumps(body) if body is not None else None,
            headers={server.TOKEN_HEADER: token, "Content-Type": "application/json"})
        response = connection.getresponse()
        payload = json.loads(response.read())
        connection.close()
        return response.status, payload

    def test_settings_error_is_a_500_with_a_persisted_marker(self) -> None:
        app = mock.Mock()
        app.set_setting.side_effect = server.SettingsError("saved in dconf, but /x/config.toml could not be updated: nope")
        app.config_error = "/x/config.toml could not be updated: nope"
        status, payload = self.post(app, "/api/settings", {"key": "layout-gap", "value": 8})
        self.assertEqual(status, 500)
        self.assertEqual(payload, {
            "error": "saved in dconf, but /x/config.toml could not be updated: nope",
            "code": "config_not_persisted",
            "persisted": False,
            "configError": "/x/config.toml could not be updated: nope",
        })

    def test_layout_settings_error_is_also_a_500(self) -> None:
        app = mock.Mock()
        app.set_layout.side_effect = server.SettingsError("saved in dconf, but nope")
        app.config_error = "nope"
        status, payload = self.post(app, "/api/layout", {})
        self.assertEqual(status, 500)
        self.assertIs(payload["persisted"], False)

    def test_account_removal_wait_failure_is_returned_to_the_page(self) -> None:
        app = mock.Mock()
        app.secrets.set_claude_accounts.side_effect = (
            lambda entries, expected, before_remove: before_remove({"id": "remove-me"})
        )
        app.signins.cancel_account_and_wait.side_effect = ValueError(
            "the CLI sign-in process did not stop; account removal was cancelled"
        )
        status, payload = self.post(
            app,
            "/api/claude-accounts",
            {"accounts": [], "expected": [{"index": 1, "title": "Work"}]},
        )
        self.assertEqual(status, 400)
        self.assertIn("account removal was cancelled", payload["error"])

    def test_credential_error_is_a_500_that_does_not_claim_dconf(self) -> None:
        app = mock.Mock()
        app.secrets.set.side_effect = server.CredentialFileError("/x/zai.conf could not be read: nope")
        app.config_error = "should not be reported"
        status, payload = self.post(
            app, "/api/secret", {"provider": "zai", "key": "ZAI_TOKEN", "value": "v"})
        self.assertEqual(status, 500)
        self.assertEqual(payload, {
            "error": "/x/zai.conf could not be read: nope",
            "code": "credential_unreadable",
        })

    def test_gemini_accounts_routes_guard_keys_and_stale_edits(self) -> None:
        route = "/api/gemini-accounts"
        with tempfile.TemporaryDirectory() as temporary:
            app = mock.Mock(web_dir=Path(temporary))
            app.secrets = server.SecretStore([{"id": "gemini"}], Path(temporary))
            status, payload = self.post(app, route, {
                "accounts": [{"key": "private-token", "title": "Work"}], "expected": [],
            })
            self.assertEqual(status, 200)
            saved, = payload["accounts"]
            self.assertEqual(set(saved), {"index", "title", "workspaceId"})
            self.assertEqual((saved["index"], saved["title"]), (1, "Work"))
            self.assertNotIn("private-token", json.dumps(payload))
            self.assertEqual(self.request(app, route, "GET", token="bad")[0], 403)
            self.assertEqual(self.request(app, route, "GET"), (200, payload))
            for expected in (None, [], [dict(saved, workspaceId="old")]):
                status, error = self.post(app, route, {"accounts": [], "expected": expected})
                self.assertEqual(status, 400)
                self.assertNotIn("private-token", json.dumps(error))
            self.assertEqual(app.secrets.gemini_accounts(), payload["accounts"])

    def test_gemini_accounts_routes_report_credential_errors(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            app = mock.Mock(web_dir=Path(temporary))
            app.secrets = server.SecretStore([{"id": "gemini"}], Path(temporary))
            (Path(temporary) / "gemini.conf").write_bytes(b"private-token\xff")
            for method in ("GET", "POST"):
                status, payload = self.request(app, "/api/gemini-accounts", method,
                    {"accounts": [], "expected": []} if method == "POST" else None)
                self.assertEqual(status, 500)
                self.assertEqual(payload["code"], "credential_unreadable")
                self.assertNotIn("private-token", json.dumps(payload))
    def test_zen_workspaces_route_saves_and_rejects_stale_edits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            toml_edit, "lock_dir", return_value=Path(tmp) / "locks"
        ):
            app = mock.Mock(secrets=server.SecretStore([{"id": "zen"}], Path(tmp)))
            entry = {"workspaceId": "wrk_123", "title": "Work"}
            route = "/api/zen-workspaces"
            status, payload = self.post(app, route, {"workspaces": [entry], "expected": []})
            self.assertEqual(status, 200)
            self.assertEqual(payload, {"ok": True, "workspaces": [{"index": 1, **entry}]})
            status, _ = self.post(app, route, {"workspaces": [], "expected": []})
            self.assertEqual(status, 400)
            self.assertEqual(app.secrets.zen_workspaces(), payload["workspaces"])

    def test_zen_workspace_bad_title_does_not_block_other_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            toml_edit, "lock_dir", return_value=Path(tmp) / "locks"
        ):
            store = server.SecretStore([{"id": "zen"}], Path(tmp))
            invalid_title = "x" * 41
            (Path(tmp) / "zen.conf").write_text(
                "WORKSPACE_ID_1=wrk_A\n"
                f"WORKSPACE_TITLE_1={invalid_title}\n"
                "WORKSPACE_ID_2=wrk_B\n"
            )
            current = store.zen_workspaces()
            status, payload = self.post(
                mock.Mock(secrets=store),
                "/api/zen-workspaces",
                {
                    "workspaces": [
                        current[0],
                        {**current[1], "title": "Renamed"},
                    ],
                    "expected": current,
                },
            )
            self.assertEqual(status, 200)
            self.assertEqual(payload["workspaces"][0]["title"], invalid_title)
            self.assertEqual(payload["workspaces"][1]["title"], "Renamed")
            self.assertIn("workspace 1", payload["errors"][0])
            self.assertIn("workspace title is longer", payload["errors"][0])
            self.assertEqual(store.zen_workspaces(), payload["workspaces"])

    def test_zen_workspace_errors_do_not_echo_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            toml_edit, "lock_dir", return_value=Path(tmp) / "locks"
        ):
            app = mock.Mock(secrets=server.SecretStore([{"id": "zen"}], Path(tmp)))
            with mock.patch.object(
                server,
                "update_zen_workspaces_report",
                side_effect=server.SecretFileUnreadable("private-value"),
            ):
                status, payload = self.post(
                    app, "/api/zen-workspaces", {"workspaces": [], "expected": []}
                )
            self.assertEqual(status, 500)
            self.assertNotIn("private-value", json.dumps(payload))
            self.assertEqual(payload["code"], "credential_unreadable")

    def test_gemini_labels_route_saves_and_returns_the_labels(self) -> None:
        app = mock.Mock()
        app.secrets.set_gemini_labels.return_value = {"plan": "Pro", "user": ""}
        status, payload = self.post(
            app, "/api/gemini-labels", {"labels": {"plan": "Pro", "user": ""}})
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"labels": {"plan": "Pro", "user": ""}})
        app.secrets.set_gemini_labels.assert_called_once_with({"plan": "Pro", "user": ""})

    def test_gemini_labels_credential_error_is_a_500(self) -> None:
        app = mock.Mock()
        app.secrets.set_gemini_labels.side_effect = server.CredentialFileError(
            "/x/gemini.conf could not be read: nope")
        status, payload = self.post(app, "/api/gemini-labels", {"labels": {}})
        self.assertEqual(status, 500)
        self.assertEqual(payload["code"], "credential_unreadable")

    def test_value_error_stays_a_400_without_the_marker(self) -> None:
        app = mock.Mock()
        app.set_setting.side_effect = ValueError("layout-gap is out of range")
        status, payload = self.post(app, "/api/settings", {"key": "layout-gap", "value": 99})
        self.assertEqual(status, 400)
        self.assertEqual(payload, {"error": "layout-gap is out of range"})


class NonUtf8ConfigTests(unittest.TestCase):
    """A config.toml that is not UTF-8 is unreadable, not a startup crash."""

    CONTENTS = b"# caf\xe9\n"

    def make_app(self, directory: Path) -> "server.App":
        web = directory / "web"
        web.mkdir()
        (web / "providers.json").write_text(json.dumps({"providers": PROVIDERS}))
        config = directory / "config"
        config.mkdir()
        (config / "config.toml").write_bytes(self.CONTENTS)
        args = server.parse_args([
            "--schema-dir", str(directory), "--web-dir", str(web), "--icons-dir", str(directory),
            "--cache-dir", str(directory / "cache"), "--config-dir", str(config), "--token", "t",
        ])
        with mock.patch.object(server, "SettingsBackend", lambda _dir: FakeBackend()):
            return server.App(args)

    def test_server_starts_reports_the_error_and_leaves_the_file_alone(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            stderr = io.StringIO()
            with mock.patch.object(server.sys, "stderr", stderr):
                app = self.make_app(directory)
                state = app.state()
            path = directory / "config" / "config.toml"
            self.assertEqual(path.read_bytes(), self.CONTENTS)
            self.assertIn(str(path), state["configError"])
            self.assertIn("could not be read", state["configError"])
            self.assertIsNone(state["cliEnabled"])
            self.assertEqual(app.backend.writes, [])  # nothing was pushed
            self.assertIn("leaving", stderr.getvalue())

    def test_saving_a_setting_reports_the_error_and_does_not_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            with mock.patch.object(server.sys, "stderr", io.StringIO()):
                app = self.make_app(directory)
                with self.assertRaises(server.SettingsError):
                    app.set_setting("layout-gap", 8)
            self.assertEqual((directory / "config" / "config.toml").read_bytes(), self.CONTENTS)
            self.assertIsNotNone(app.config_error)

    def test_write_gnome_section_refuses_without_touching_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_bytes(self.CONTENTS)
            with self.assertRaises(ValueError) as raised:
                server.write_gnome_section(path, {"meter-style": "bar"})
            self.assertIn("UTF-8", str(raised.exception))
            self.assertEqual(path.read_bytes(), self.CONTENTS)

    def test_readers_treat_it_as_unreadable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_bytes(self.CONTENTS)
            with self.assertRaises(ValueError):
                server.read_gnome_section(path)


class MalformedRequestTargetTests(unittest.TestCase):
    def exchange(self, request: bytes) -> tuple[bytes, str]:
        import socket
        app = mock.Mock()
        app.token = "good-token"
        app.state.return_value = {"ok": True}
        self.app = app
        app.web_dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(app.web_dir, ignore_errors=True))
        app.icons_dir = app.web_dir
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        httpd.daemon_threads = True
        httpd.app = app
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        stderr = io.StringIO()
        reply = b""
        with mock.patch.object(server.sys, "stderr", stderr):
            with socket.create_connection(httpd.server_address, timeout=5) as connection:
                connection.sendall(request)
                while chunk := connection.recv(4096):
                    reply += chunk
        return reply, stderr.getvalue()

    def test_invalid_ipv6_target_is_a_400_not_a_dropped_connection(self) -> None:
        for method, target in (("GET", "http://["), ("GET", "http://a]"), ("HEAD", "http://["), ("POST", "http://[")):
            with self.subTest(method=method, target=target):
                request = f"{method} {target} HTTP/1.1\r\nX-Agent-Quota-Token: good-token\r\nContent-Length: 0\r\n\r\n"
                reply, log = self.exchange(request.encode())
                self.assertTrue(reply.startswith(b"HTTP/1.0 400 "), reply[:40])
                self.assertNotIn("Traceback", log)
                self.assertNotIn("good-token", log)

    def test_only_authenticated_requests_reset_the_idle_timer(self) -> None:
        self.exchange(b"GET /nonexistent HTTP/1.1\r\n\r\n")
        self.app.touch.assert_not_called()
        self.exchange(b"POST /api/stop HTTP/1.1\r\nX-Agent-Quota-Token: wrong\r\nContent-Length: 0\r\n\r\n")
        self.app.touch.assert_not_called()
        self.exchange(b"GET /api/health HTTP/1.1\r\nX-Agent-Quota-Token: good-token\r\n\r\n")
        self.app.touch.assert_called_once()

    def test_malformed_target_without_a_token_is_still_not_served(self) -> None:
        reply, log = self.exchange(b"GET http://[ HTTP/1.1\r\n\r\n")
        self.assertTrue(reply.startswith(b"HTTP/1.0 400 "))
        self.assertEqual(json.loads(reply.split(b"\r\n\r\n", 1)[1]), {"error": "malformed request target"})
        self.assertNotIn("Traceback", log)

    def test_targets_that_are_not_paths_are_a_404(self) -> None:
        for target in ("foo", "*"):
            with self.subTest(target=target):
                reply, log = self.exchange(f"GET {target} HTTP/1.1\r\n\r\n".encode())
                self.assertTrue(reply.startswith(b"HTTP/1.0 404 "), reply[:40])
                self.assertNotIn("Traceback", log)


class SharedModuleRouteTests(unittest.TestCase):
    ROUTES = ("/layout-model.js", "/meter-layout.js", "/provider-header.js", "/reset-display.js", "/workspace-selection.js")

    def serve(self, extension_dir: Path):
        import http.client
        app = mock.Mock()
        app.web_dir = extension_dir / "web-settings"
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        httpd.daemon_threads = True
        httpd.app = app
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)

    def test_extension_modules_are_served_as_javascript_with_security_headers(self) -> None:
        for route in self.ROUTES:
            with self.subTest(route=route), tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary)
                (directory / "web-settings").mkdir()
                (directory / route.removeprefix("/")).write_text("export const x = 1;\n")
                connection = self.serve(directory)
                connection.request("GET", route)
                response = connection.getresponse()
                body = response.read()
                connection.close()
                self.assertEqual(response.status, 200)
                self.assertEqual(body, b"export const x = 1;\n")
                self.assertEqual(response.getheader("Content-Type"), "text/javascript; charset=utf-8")
                for name, value in server.SECURITY_HEADERS.items():
                    self.assertEqual(response.getheader(name), value)

    def test_unknown_or_missing_module_is_404(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / "web-settings").mkdir()
            (directory / "secret.js").write_text("nope")
            connection = self.serve(directory)
            for route in ("/workspace-selection.js", "/../secret.js"):
                connection.request("GET", route)
                response = connection.getresponse()
                response.read()
                self.assertEqual(response.status, 404)

    def test_real_extension_ships_workspace_selection(self) -> None:
        source = (REPO / "gnome-shell-extension" / "workspace-selection.js").read_text()
        self.assertIn("export function selectionAfterWorkspaceToggle", source)


class AuthorizationTests(unittest.TestCase):
    def serve(self):
        import http.client
        app = mock.Mock()
        app.token = "good-token"
        app.state.return_value = {"ok": True}
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        httpd.daemon_threads = True
        httpd.app = app
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return httpd.server_address[1], http.client

    def test_non_ascii_token_is_forbidden_not_a_dead_connection(self) -> None:
        port, client = self.serve()
        for path, headers in [
            ("/api/state?token=%C3%A9", {}),
            ("/api/state?token=%FF%FE", {}),
            ("/api/state", {server.TOKEN_HEADER: "\u00e9".encode("latin-1")}),
            ("/api/state", {server.TOKEN_HEADER: b"\xff\xfe"}),
        ]:
            with self.subTest(path=path, headers=headers):
                connection = client.HTTPConnection("127.0.0.1", port, timeout=5)
                connection.request("GET", path, headers=headers)
                response = connection.getresponse()
                self.assertEqual(response.status, 403)
                response.read()
                connection.close()

    def test_good_token_is_accepted(self) -> None:
        port, client = self.serve()
        connection = client.HTTPConnection("127.0.0.1", port, timeout=5)
        connection.request("GET", "/api/state?token=good-token")
        self.assertEqual(connection.getresponse().status, 200)
        connection.close()


class RequestTimeoutTests(unittest.TestCase):
    def serve(self, timeout: float):
        app = mock.Mock()
        app.token = "good-token"
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        httpd.daemon_threads = True
        httpd.app = app
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        patcher = mock.patch.object(server.Handler, "timeout", timeout)
        patcher.start()
        self.addCleanup(patcher.stop)
        return httpd

    def closes_within(self, httpd, payload: bytes, limit: float = 5) -> tuple[bytes, str]:
        import socket
        import time
        stderr = io.StringIO()
        with mock.patch.object(server.sys, "stderr", stderr):
            with socket.create_connection(httpd.server_address, timeout=limit) as connection:
                if payload:
                    connection.sendall(payload)
                started = time.monotonic()
                received = b""
                while True:
                    chunk = connection.recv(4096)  # b"" once the server closes
                    if not chunk:
                        break
                    received += chunk
                self.assertLess(time.monotonic() - started, limit)
        return received, stderr.getvalue()

    def test_default_timeout_is_set(self) -> None:
        self.assertEqual(server.Handler.timeout, server.REQUEST_TIMEOUT_SECONDS)
        self.assertGreater(server.REQUEST_TIMEOUT_SECONDS, 0)

    def test_connection_that_sends_nothing_is_closed(self) -> None:
        reply, log = self.closes_within(self.serve(0.3), b"")
        self.assertEqual(reply, b"")
        self.assertNotIn("Traceback", log)

    def test_partial_request_line_is_closed(self) -> None:
        reply, log = self.closes_within(self.serve(0.3), b"GET /api/sta")
        self.assertEqual(reply, b"")
        self.assertNotIn("Traceback", log)

    def test_post_that_stalls_inside_its_body_is_closed_quietly(self) -> None:
        request = (
            b"POST /api/settings HTTP/1.1\r\nX-Agent-Quota-Token: good-token\r\n"
            b"Content-Length: 1000\r\n\r\n{\"key\":"
        )
        reply, log = self.closes_within(self.serve(0.3), request)
        self.assertEqual(reply, b"")
        self.assertNotIn("Traceback", log)

    def test_a_prompt_request_is_still_served(self) -> None:
        reply, _ = self.closes_within(self.serve(5), b"GET /api/state?token=x HTTP/1.0\r\n\r\n")
        self.assertTrue(reply.startswith(b"HTTP/1.0 403 "), reply[:40])


class LogRedactionTests(unittest.TestCase):
    def log_for(self, request: bytes) -> str:
        import socket
        app = mock.Mock()
        app.token = "good-token"
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        httpd.daemon_threads = True
        httpd.app = app
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        stderr = io.StringIO()
        with mock.patch.object(server.sys, "stderr", stderr):
            with socket.create_connection(httpd.server_address, timeout=5) as connection:
                connection.sendall(request)
                while connection.recv(4096):
                    pass
        return stderr.getvalue()

    def test_bad_request_line_never_logs_the_token(self) -> None:
        for request in (
            # Four words: send_error logs "Bad request syntax (<raw request line>)".
            b"GET /api/state?x=1&token=SECRET-VALUE extra HTTP/1.1\r\n\r\n",
            b"GET /api/state?token=SECRET-VALUE extra HTTP/1.1\r\n\r\n",
            b"GET /api/state?token=SECRET-VALUE HTTP/9.9\r\n\r\n",  # unsupported version
            b"BREW /api/state?token=SECRET-VALUE HTTP/1.1\r\n\r\n",  # unsupported method
        ):
            with self.subTest(request=request):
                log = self.log_for(request)
                self.assertIn("127.0.0.1", log, "the failed request should still be logged")
                self.assertNotIn("SECRET-VALUE", log)
                self.assertNotIn("Traceback", log)

    def test_log_message_redacts_every_token_in_the_formatted_text(self) -> None:
        handler = object.__new__(server.Handler)
        handler.client_address = ("127.0.0.1", 1)
        stderr = io.StringIO()
        with mock.patch.object(server.sys, "stderr", stderr):
            handler.log_message('code %d, message %s', 400, "Bad request syntax ('GET /?token=ONE&a=1 HTTP/1.1')")
            handler.log_message("%s", "token=TWO")
        self.assertNotIn("ONE", stderr.getvalue())
        self.assertNotIn("TWO", stderr.getvalue())
        self.assertIn("a=1", stderr.getvalue())


class ServerVersionTests(unittest.TestCase):
    def test_version_matches_what_prefs_js_parses(self) -> None:
        self.assertEqual(server.SERVER_VERSION, 18)
        # prefs.js reads the number with this exact pattern from the source.
        match = re.search(r"^SERVER_VERSION\s*=\s*(\d+)", SERVER_PATH.read_text(), re.MULTILINE)
        self.assertIsNotNone(match)
        self.assertEqual(int(match.group(1)), server.SERVER_VERSION)


class HostHeaderTests(unittest.TestCase):
    def serve(self):
        app = mock.Mock()
        app.token = "good-token"
        app.state.return_value = {"ok": True}
        app.web_dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(app.web_dir, ignore_errors=True))
        (app.web_dir / "app.js").write_text("secret-asset")
        app.icons_dir = app.web_dir
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        httpd.daemon_threads = True
        httpd.app = app
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return httpd.server_address[1]

    def exchange(self, port: int, request: str) -> bytes:
        import socket
        reply = b""
        with mock.patch.object(server.sys, "stderr", io.StringIO()):
            with socket.create_connection(("127.0.0.1", port), timeout=5) as connection:
                connection.sendall(request.encode())
                while chunk := connection.recv(4096):
                    reply += chunk
        return reply

    def get(self, port: int, path: str, host: str | None, method: str = "GET") -> bytes:
        lines = [f"{method} {path} HTTP/1.1"]
        if host is not None:
            lines.append(f"Host: {host}")
        lines += ["X-Agent-Quota-Token: good-token", "Content-Length: 0", "Connection: close", "", ""]
        return self.exchange(port, "\r\n".join(lines))

    def test_loopback_hosts_with_the_bound_port_are_served(self) -> None:
        port = self.serve()
        for host in (f"127.0.0.1:{port}", f"localhost:{port}", f"LocalHost:{port}"):
            for path in ("/app.js", "/api/state"):
                with self.subTest(host=host, path=path):
                    self.assertTrue(self.get(port, path, host).startswith(b"HTTP/1.0 200 "))

    def test_foreign_host_is_rejected_for_static_and_api_without_leaking(self) -> None:
        port = self.serve()
        for host in ("evil.example", f"evil.example:{port}", "127.0.0.1", "localhost",
                     f"127.0.0.1:{port + 1}", f"[::1]:{port}", f"127.0.0.1.evil.example:{port}", ""):
            for method, path in (("GET", "/app.js"), ("GET", "/api/state"), ("HEAD", "/app.js"), ("POST", "/api/settings")):
                with self.subTest(host=host, method=method, path=path):
                    reply = self.get(port, path, host, method)
                    self.assertTrue(reply.startswith(b"HTTP/1.0 403 "), reply[:40])
                    self.assertNotIn(b"secret-asset", reply)
                    self.assertNotIn(b"ok", reply.split(b"\r\n\r\n", 1)[1])

    def test_missing_host_header_is_allowed(self) -> None:
        port = self.serve()
        reply = self.exchange(port, "GET /app.js HTTP/1.0\r\n\r\n")
        self.assertTrue(reply.startswith(b"HTTP/1.0 200 "), reply[:40])
        self.assertTrue(reply.endswith(b"secret-asset"))

    def test_repeated_host_headers_are_rejected(self) -> None:
        port = self.serve()
        reply = self.exchange(
            port,
            f"GET /app.js HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nHost: evil.example\r\nConnection: close\r\n\r\n",
        )
        self.assertTrue(reply.startswith(b"HTTP/1.0 403 "), reply[:40])

    def test_foreign_host_is_rejected_before_the_target_is_parsed(self) -> None:
        port = self.serve()
        reply = self.get(port, "http://[", "evil.example")
        self.assertTrue(reply.startswith(b"HTTP/1.0 403 "), reply[:40])


class RetiredKeysTests(unittest.TestCase):
    """Keys the schema dropped: removed from [gnome] quietly, unknown ones still warn."""

    class Backend(FakeBackend):
        # The live schema: none of the retired names.
        keys = {
            "popup-layout", "hidden-metrics", "metric-options", "codex-workspace-options",
            "codex-workspaces", "layout-gap", "layout-columns", "provider-order", "providers",
            "override-providers",
        }

    def app(self, path: Path) -> "server.App":
        app = object.__new__(server.App)
        app.backend = self.Backend()
        app.cli_config_path = path
        app.provider_ids = {"claude", "codex"}
        return app

    def test_retired_set_names_the_keys_removed_in_this_pr(self) -> None:
        self.assertTrue({"provider-padding", "metric-spacing", "popup-width", "meter-style"} <= server.RETIRED_KEYS)
        schema = (REPO / "gnome-shell-extension" / "schemas" / "org.gnome.shell.extensions.agent-quota.gschema.xml").read_text()
        for key in server.RETIRED_KEYS:
            self.assertNotIn(f'<key name="{key}"', schema)

    def test_startup_drops_retired_keys_without_the_unknown_warning(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text(
                'enabled = ["claude"]\n\n[gnome]\n# keep me\n'
                "provider-padding = 8\npopup-width = 500\nlayout-gap = 6\n"
                "mystery = 1\n"
            )
            app = self.app(path)
            with mock.patch.object(server.sys, "stderr", io.StringIO()) as stderr:
                app._apply_cli_config()
            log = stderr.getvalue()
            gnome = tomllib.loads(path.read_text())["gnome"]
            for key in ("provider-padding", "popup-width"):
                self.assertNotIn(key, gnome)
                self.assertNotIn(f"unknown setting '{key}'", log)
            self.assertIn("dropping retired settings", log)
            self.assertEqual(gnome["mystery"], 1)
            self.assertIn("unknown setting 'mystery'", log)
            self.assertEqual(gnome["layout-gap"], 6)
            self.assertIn("# keep me", path.read_text())

    def test_retired_keys_alone_still_trigger_the_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            app = self.app(path)
            full = {key: app.backend.values[key] for key in app.backend.keys - server.EXTENSION_OWNED_KEYS}
            path.write_text(
                'enabled = ["claude"]\n\n[gnome]\nmetric-spacing = 4\n'
                + "".join(f"{key} = {server.toml_value(value)}\n" for key, value in full.items())
            )
            with mock.patch.object(server.sys, "stderr", io.StringIO()):
                app._apply_cli_config()
            self.assertNotIn("metric-spacing", tomllib.loads(path.read_text())["gnome"])

    def test_clean_file_logs_nothing_about_retired_keys(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n\n[gnome]\nlayout-gap = 6\n')
            with mock.patch.object(server.sys, "stderr", io.StringIO()) as stderr:
                self.app(path)._apply_cli_config()
            self.assertNotIn("retired", stderr.getvalue())

    def test_a_save_removes_retired_keys_and_keeps_unknown_ones(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n\n[gnome]\nprovider-columns = 2\nmystery = 1\n')
            self.app(path)._persist_cli_config()
            gnome = tomllib.loads(path.read_text())["gnome"]
            self.assertNotIn("provider-columns", gnome)
            self.assertEqual(gnome["mystery"], 1)
            self.assertIn("layout-gap", gnome)

    def test_a_key_the_schema_still_has_is_never_treated_as_retired(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n\n[gnome]\npopup-width = 500\n')
            app = object.__new__(server.App)
            app.backend = FakeBackend()  # still lists popup-width
            app.cli_config_path = path
            app.provider_ids = {"claude"}
            with mock.patch.object(server.sys, "stderr", io.StringIO()) as stderr:
                app._apply_cli_config()
            self.assertEqual(tomllib.loads(path.read_text())["gnome"]["popup-width"], 500)
            self.assertNotIn("retired", stderr.getvalue())


class TopbarMetricOptionsTests(unittest.TestCase):
    """The popup publishes friendly labels; the server only parses and dedupes."""

    def test_labels_are_parsed_and_deduped(self) -> None:
        options = server.topbar_metric_options([
            json.dumps({"key": "claude:Team:5h", "label": "Team · you@example.com · 5h"}),
            json.dumps({"key": "claude:Team:5h", "label": "duplicate"}),
            json.dumps({"key": "claude:Team:7d", "label": 42}),
            json.dumps({"label": "no key"}),
            "not-json",
        ])
        self.assertEqual(options, [
            {"key": "claude:Team:5h", "label": "Team · you@example.com · 5h"},
            {"key": "claude:Team:7d", "label": "claude:Team:7d"},
        ])

    def test_empty_list(self) -> None:
        self.assertEqual(server.topbar_metric_options([]), [])


class DisplayThresholdTests(unittest.TestCase):
    """The shared thresholds live in [display]; dconf has no copy of them."""

    def read(self, text: str) -> dict[str, int]:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text(text)
            return server.display_thresholds(path)

    def test_defaults_when_the_table_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            missing = Path(temporary) / "config.toml"
            self.assertEqual(server.display_thresholds(missing), server.DISPLAY_DEFAULTS)

    def test_defaults_when_the_table_is_absent(self) -> None:
        self.assertEqual(self.read('enabled = ["claude"]\n'), server.DISPLAY_DEFAULTS)

    def test_reads_dashed_and_underscore_spellings(self) -> None:
        self.assertEqual(
            self.read('[display]\nwarning-threshold = 45\ncritical-threshold = 20\n'),
            {"warning-threshold": 45, "critical-threshold": 20},
        )
        self.assertEqual(
            self.read('[display]\nwarning_threshold = 45\n'),
            {"warning-threshold": 45, "critical-threshold": 10},
        )

    def test_non_integers_fall_back_to_defaults(self) -> None:
        for raw in ('"25"', "25.9", "inf", "nan", "true", "[25]"):
            with self.subTest(raw=raw):
                self.assertEqual(
                    self.read(f"[display]\nwarning-threshold = {raw}\n"),
                    server.DISPLAY_DEFAULTS,
                )

    def test_values_are_clamped(self) -> None:
        self.assertEqual(
            self.read('[display]\nwarning-threshold = 500\ncritical-threshold = -4\n'),
            {"warning-threshold": 99, "critical-threshold": 0},
        )

    def test_an_inverted_pair_is_normalized(self) -> None:
        # The CLI normalizes what it reads; the server must not report a pair
        # that differs from what the CLI will actually use.
        self.assertEqual(
            self.read('[display]\nwarning-threshold = 5\ncritical-threshold = 20\n'),
            {"warning-threshold": 20, "critical-threshold": 5},
        )

    def test_an_equal_pair_is_normalized(self) -> None:
        self.assertEqual(
            self.read('[display]\nwarning-threshold = 10\ncritical-threshold = 10\n'),
            {"warning-threshold": 10, "critical-threshold": 9},
        )

    def test_an_unreadable_file_falls_back_to_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_bytes(b"\xff\xfe not utf-8")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(server.display_thresholds(path), server.DISPLAY_DEFAULTS)

    def test_check_rejects_floats_bools_and_unknown_keys(self) -> None:
        for key, value in (
            ("warning-threshold", 25.9),
            ("warning-threshold", True),
            ("warning-threshold", "25"),
            ("critical-threshold", None),
            ("no-such-key", 25),
        ):
            with self.subTest(key=key, value=value):
                with self.assertRaises(ValueError):
                    server.check_display_threshold(key, value)

    def test_write_creates_a_missing_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            self.assertEqual(server.write_display_threshold(path, "warning-threshold", 45), 45)
            parsed = tomllib.loads(path.read_text())
            self.assertEqual(parsed["display"], {"warning-threshold": 45, "critical-threshold": 10})

    def test_write_creates_a_missing_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "nested" / "config.toml"
            self.assertEqual(server.write_display_threshold(path, "warning-threshold", 45), 45)
            self.assertEqual(
                tomllib.loads(path.read_text())["display"]["warning-threshold"], 45
            )

    def test_write_updates_one_key_and_keeps_the_other(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n\n[display]\nwarning-threshold = 30\ncritical-threshold = 10\n')
            server.write_display_threshold(path, "critical-threshold", 4)
            parsed = tomllib.loads(path.read_text())
            self.assertEqual(parsed["display"], {"warning-threshold": 30, "critical-threshold": 4})
            self.assertEqual(parsed["enabled"], ["claude"])

    def test_write_preserves_other_tables_and_comments(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text(
                "# top\n"
                'enabled = ["claude"]\n'
                "\n[gnome]\n"
                "layout-gap = 6 # keep\n"
                "\n[display]\n"
                "warning-threshold = 30\n"
                "# trailing\n"
            )
            server.write_display_threshold(path, "warning-threshold", 20)
            text = path.read_text()
            parsed = tomllib.loads(text)
            self.assertEqual(parsed["gnome"], {"layout-gap": 6})
            self.assertEqual(parsed["display"], {"warning-threshold": 20, "critical-threshold": 10})
            self.assertIn("# top\n", text)
            self.assertIn("layout-gap = 6 # keep\n", text)
            # A comment inside the owned [display] table is replaced with it.
            self.assertNotIn("# trailing\n", text)

    def test_write_clamps(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            # The saved pair starts at 30/10; clamping critical to 98 pushes
            # warning just above it, like the page's sliders do.
            self.assertEqual(server.write_display_threshold(path, "critical-threshold", 999), 98)
            self.assertEqual(
                tomllib.loads(path.read_text())["display"],
                {"warning-threshold": 99, "critical-threshold": 98},
            )

    def test_write_pushes_the_sibling_to_keep_red_below_amber(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text("[display]\nwarning-threshold = 30\ncritical-threshold = 10\n")
            self.assertEqual(server.write_display_threshold(path, "critical-threshold", 35), 35)
            self.assertEqual(
                tomllib.loads(path.read_text())["display"],
                {"warning-threshold": 36, "critical-threshold": 35},
            )
            # Dragging back restores, because the push always starts from the
            # file's current pair.
            server.write_display_threshold(path, "critical-threshold", 10)
            self.assertEqual(
                tomllib.loads(path.read_text())["display"],
                {"warning-threshold": 36, "critical-threshold": 10},
            )

    def test_write_pushes_critical_when_warning_drops_below_it(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text("[display]\nwarning-threshold = 30\ncritical-threshold = 10\n")
            server.write_display_threshold(path, "warning-threshold", 5)
            self.assertEqual(
                tomllib.loads(path.read_text())["display"],
                {"warning-threshold": 5, "critical-threshold": 4},
            )

    def test_write_refuses_an_ambiguous_file(self) -> None:
        for text in ('display = {a = 1}\n', "[[display]]\na = 1\n", "[display]\na = 1\n[display]\nb = 2\n"):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary) / "config.toml"
                path.write_text(text)
                with self.assertRaises(server.DisplayConfigError) as caught:
                    server.write_display_threshold(path, "warning-threshold", 20)
                self.assertFalse(caught.exception.mirror_failed)
                # Nothing was written: the file is exactly as it was.
                self.assertEqual(path.read_text(), text)

    def test_write_reports_an_unparseable_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text("enabled = [\n")
            with self.assertRaises(server.DisplayConfigError):
                server.write_display_threshold(path, "warning-threshold", 20)
            self.assertEqual(path.read_text(), "enabled = [\n")


class DisplayRoutingTests(unittest.TestCase):
    """set_setting and the batch endpoint route the thresholds to [display]."""

    def app(self, path: Path) -> "server.App":
        app = object.__new__(server.App)
        app.backend = FakeBackend()
        app.cli_config_path = path
        app.provider_ids = {"claude", "codex"}
        app.providers = []
        app.browsers = [""]
        app.secrets = mock.Mock()
        app.secrets.configured.return_value = False
        return app

    def test_single_key_write_bypasses_dconf(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            with mock.patch.object(server, "write_gnome_section") as mirror:
                result = app.set_setting("warning-threshold", 45)
            self.assertEqual(result, 45)
            self.assertEqual(app.backend.writes, [])
            mirror.assert_not_called()
            parsed = tomllib.loads(path.read_text())
            self.assertEqual(parsed["display"]["warning-threshold"], 45)
            self.assertNotIn("gnome", parsed)

    def test_batch_mixes_dconf_keys_and_display_keys(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            result = app.set_settings_batch({"settings": {
                "layout-gap": 8,
                "warning-threshold": 40,
                "critical-threshold": 8,
            }})
            self.assertEqual(result, {
                "layout-gap": 8,
                "warning-threshold": 40,
                "critical-threshold": 8,
            })
            self.assertEqual(app.backend.applies, 1)
            self.assertEqual(app.backend.writes, ["layout-gap"])
            parsed = tomllib.loads(path.read_text())
            self.assertEqual(parsed["display"], {"warning-threshold": 40, "critical-threshold": 8})

    def test_batch_rejects_an_invalid_display_value_before_anything_is_written(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            before = dict(app.backend.values)
            with mock.patch.object(server, "write_gnome_section") as mirror:
                with self.assertRaises(ValueError):
                    app.set_settings_batch({"settings": {"layout-gap": 8, "warning-threshold": 2.5}})
            self.assertEqual(app.backend.writes, [])
            self.assertEqual(app.backend.values, before)
            mirror.assert_not_called()
            self.assertEqual(path.read_text(), 'enabled = ["claude"]\n')

    def test_state_reports_the_thresholds_and_topbar_options(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('[display]\nwarning-threshold = 55\n')
            app = self.app(path)
            app.backend.values["topbar-metric-options"] = [
                json.dumps({"key": "claude:Team:5h", "label": "Team · 5h"})
            ]
            state = app.state()
            self.assertEqual(state["settings"]["warning-threshold"], 55)
            self.assertEqual(state["settings"]["critical-threshold"], 10)
            # Thresholds are not schema keys: they must not look like dconf keys.
            self.assertNotIn("warning-threshold", state["keys"])
            self.assertEqual(
                state["topbarMetricOptions"],
                [{"key": "claude:Team:5h", "label": "Team · 5h"}],
            )

    def test_stale_gnome_threshold_copies_are_retired(self) -> None:
        # The schema no longer defines the threshold keys, so a [gnome] copy is
        # dropped on the next write (with no unknown-key warning) and never
        # pushed into dconf.
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text(
                'enabled = ["claude"]\n\n[gnome]\n'
                "layout-gap = 6\n"
                "warning-threshold = 25\n"
                "critical-threshold = 5\n"
            )
            app = self.app(path)
            with mock.patch.object(server.sys, "stderr", io.StringIO()) as stderr:
                app._apply_cli_config()
            gnome = tomllib.loads(path.read_text())["gnome"]
            self.assertNotIn("warning-threshold", gnome)
            self.assertNotIn("critical-threshold", gnome)
            self.assertEqual(gnome["layout-gap"], 6)
            self.assertNotIn("unknown setting", stderr.getvalue())
            self.assertIn("retired", stderr.getvalue())

    def test_retired_keys_list_covers_the_thresholds(self) -> None:
        self.assertIn("warning-threshold", server.RETIRED_KEYS)
        self.assertIn("critical-threshold", server.RETIRED_KEYS)
        # And the schema really lacks them.
        schema = (REPO / "gnome-shell-extension" / "schemas"
                  / "org.gnome.shell.extensions.agent-quota.gschema.xml").read_text()
        self.assertNotIn('name="warning-threshold"', schema)
        self.assertNotIn('name="critical-threshold"', schema)
        for key in ("topbar-icon-mode", "topbar-metrics", "topbar-metric-options"):
            self.assertIn(f'name="{key}"', schema)


class TopbarMetricsFilterTests(unittest.TestCase):
    """Saved top bar pins follow the provider registry, like hidden-metrics."""

    def app(self, path: Path) -> "server.App":
        app = object.__new__(server.App)
        app.backend = FakeBackend()
        app.cli_config_path = path
        app.provider_ids = {"claude", "codex"}
        app.providers = []
        app.browsers = [""]
        app.secrets = mock.Mock()
        app.secrets.configured.return_value = False
        return app

    def test_pins_of_removed_providers_are_pruned_failing_ones_survive(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text(
                "[gnome]\n"
                "topbar-metrics = ["
                '"claude:Team:5h", "moonshot:Credits", "codex:ws_1:5h"\n]\n'
            )
            app = self.app(path)
            # The fake backend models the live schema, which now has the key.
            app.backend.keys = app.backend.keys | {"topbar-metrics"}
            app.backend.values["topbar-metrics"] = []
            with mock.patch.object(server.sys, "stderr", io.StringIO()):
                app._apply_cli_config()
            # moonshot left the registry: its pin is noise. codex is known:
            # a failing fetch keeps its pin.
            self.assertEqual(
                app.backend.values["topbar-metrics"],
                ["claude:Team:5h", "codex:ws_1:5h"],
            )


class BatchedDisplayWriteTests(unittest.TestCase):
    """A threshold batch is one atomic write with the persisted values back."""

    def app(self, path: Path) -> "server.App":
        app = object.__new__(server.App)
        app.backend = FakeBackend()
        app.cli_config_path = path
        app.provider_ids = {"claude", "codex"}
        app.providers = []
        app.browsers = [""]
        app.secrets = mock.Mock()
        app.secrets.configured.return_value = False
        return app

    def test_pure_threshold_batch_skips_dconf_and_gnome_mirror(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n\n[display]\nwarning-threshold = 30\n')
            app = self.app(path)
            with mock.patch.object(server, "write_gnome_section") as mirror:
                result = app.set_settings_batch({"settings": {"warning-threshold": 40}})
            self.assertEqual(result, {"warning-threshold": 40})
            # No dconf batch (an empty one would needlessly wake the extension)
            # and no [gnome] write (the mirror owns no threshold).
            self.assertEqual((app.backend.applies, app.backend.writes), (0, []))
            mirror.assert_not_called()
            parsed = tomllib.loads(path.read_text())
            self.assertEqual(parsed["display"], {"warning-threshold": 40, "critical-threshold": 10})
            self.assertNotIn("gnome", parsed)

    def test_both_keys_are_one_atomic_table_write(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text('enabled = ["claude"]\n')
            app = self.app(path)
            with mock.patch.object(
                server, "replace_tables", wraps=server.replace_tables
            ) as replace:
                result = app.set_settings_batch({"settings": {
                    "warning-threshold": 20, "critical-threshold": 5,
                }})
            # One [display] write for the whole batch: one lock, one rename.
            self.assertEqual(replace.call_count, 1)
            self.assertEqual(result, {"warning-threshold": 20, "critical-threshold": 5})
            self.assertEqual(
                tomllib.loads(path.read_text())["display"],
                {"warning-threshold": 20, "critical-threshold": 5},
            )

    def test_returned_values_are_the_persisted_ones(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            path.write_text("[display]\nwarning-threshold = 30\ncritical-threshold = 10\n")
            app = self.app(path)
            # Clamped: 999 persists as 99; the sibling (10) is already below,
            # so it stays.
            result = app.set_settings_batch({"settings": {"warning-threshold": 999}})
            self.assertEqual(result, {"warning-threshold": 99})
            self.assertEqual(
                tomllib.loads(path.read_text())["display"],
                {"warning-threshold": 99, "critical-threshold": 10},
            )

    def test_an_inverted_pair_written_as_one_batch_is_swapped_not_changed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.toml"
            app = self.app(path)
            result = app.set_settings_batch({"settings": {
                "warning-threshold": 5, "critical-threshold": 20,
            }})
            self.assertEqual(result, {"warning-threshold": 20, "critical-threshold": 5})
            self.assertEqual(
                tomllib.loads(path.read_text())["display"],
                {"warning-threshold": 20, "critical-threshold": 5},
            )


class CliSignInRound3Tests(unittest.TestCase):
    def _store(self, directory: Path) -> "server.SecretStore":
        return server.SecretStore(
            [{"id": "claude", "title": "Claude"}, {"id": "codex", "title": "Codex"}],
            directory,
        )

    def test_real_authorize_urls_are_accepted_and_unknown_or_credential_values_rejected(self) -> None:
        claude_url = (
            "https://claude.ai/oauth/authorize?code=true"
            "&client_id=9d1c250a-e61b-44d9-88ed-5944d1962f5e"
            "&response_type=code"
            "&redirect_uri=https%3A%2F%2Fconsole.anthropic.com%2Foauth%2Fcode%2Fcallback"
            "&scope=org%3Acreate_api_key+user%3Aprofile+user%3Ainference"
            "&code_challenge=abc_def-123&code_challenge_method=S256&state=xyz123"
        )
        codex_url = (
            "https://auth.openai.com/oauth/authorize?response_type=code"
            "&client_id=app_EMoamEEZ73f0CkXaXp7hrann"
            "&redirect_uri=https%3A%2F%2Fauth.openai.com%2Foauth%2Fcallback"
            "&scope=openid+profile+email+offline_access&state=abc"
            "&code_challenge=xyz&code_challenge_method=S256"
            "&id_token_add_organizations=true&codex_cli_simplified_flow=true"
            "&originator=codex_cli_rs"
        )
        self.assertEqual(server._clean_signin_url("claude", claude_url), claude_url)
        self.assertEqual(server._clean_signin_url("codex", codex_url), codex_url)
        for bad in (
            "https://claude.ai/oauth/authorize?state=access_token%3DSECRET",
            "https://claude.ai/oauth/authorize?code=SECRET",
            "https://claude.ai/oauth/authorize?foo=bar",
            "https://claude.ai/oauth/authorize#access_token=SECRET",
            "https://claude.ai/oauth/authorize#authorization-code=SECRET",
            "https://claude.ai/oauth/authorize?state=abc&code=SECRET",
            "https://claude.ai/oauth/authorize?redirect_uri=https%3A%2F%2Fx%2F%3Faccess_token%3DSECRET",
        ):
            self.assertEqual(server._clean_signin_url("claude", bad), "", bad)

    def test_device_code_regex_ignores_words_and_accepts_later_bare_code(self) -> None:
        manager = server.CliSignInManager(self._store(Path(tempfile.mkdtemp())))
        session = {"url": "", "code": "", "state": "running"}
        manager._parse_line("codex", session, "Code: AUTHORIZE")
        self.assertEqual(session["code"], "")
        manager._parse_line("codex", session, "Code: HERE")
        self.assertEqual(session["code"], "")
        manager._parse_line("codex", session, "code: word")
        self.assertEqual(session["code"], "")
        manager._parse_line("codex", session, "Paste code here if prompted >")
        self.assertEqual(session["code"], "")
        manager._parse_line("codex", session, "code: abcd-1234")
        self.assertEqual(session["code"], "")
        manager._parse_line("codex", session, "ABCD-12345")
        self.assertEqual(session["code"], "ABCD-12345")
        manager._parse_line("codex", session, "EFGH-9876")
        self.assertEqual(session["code"], "EFGH-9876")
        manager._parse_line("codex", session, "Device code: ZXCV-9876")
        self.assertEqual(session["code"], "ZXCV-9876")

    def test_cli_resolution_falls_back_to_local_bin_under_limited_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            local_bin = home / ".local" / "bin"
            local_bin.mkdir(parents=True)
            empty_path = root / "empty-path"
            empty_path.mkdir()
            script = local_bin / "claude"
            script.write_text(
                "#!/bin/sh\n"
                "echo 'Open https://claude.ai/oauth/authorize?state=fallback'\n"
                "/bin/sleep 3\n",
                encoding="utf-8",
            )
            script.chmod(0o755)
            manager = server.CliSignInManager(self._store(root / "config"))
            with mock.patch.dict(os.environ, {"HOME": str(home), "PATH": "/usr/bin:/bin"}):
                resolved = server._resolve_signin_cli("claude", manager.env_for("claude", str(root)))
                self.assertEqual(resolved, str(script))
                manager.secrets.set_claude_accounts([{"id": "acct-fallback"}], [])
                state = manager.start("claude", account_id="acct-fallback")
                self.assertEqual(state["state"], "waiting")
                self.assertIn(str(script), state["command"])
                self.assertEqual(state["url"], "https://claude.ai/oauth/authorize?state=fallback")
                manager.cancel("claude")

    def test_signin_times_out_and_terminates_the_cli_with_countdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            script = bin_dir / "claude"
            script.write_text("#!/bin/sh\n/bin/sleep 5\n", encoding="utf-8")
            script.chmod(0o755)
            manager = server.CliSignInManager(self._store(root / "config"))
            with mock.patch.dict(os.environ, {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            }), mock.patch.object(server, "SIGNIN_TIMEOUT_SECONDS", 0.3):
                manager.secrets.set_claude_accounts([{"id": "acct-timeout"}], [])
                state = manager.start("claude", account_id="acct-timeout")
                self.assertEqual(state["state"], "running")
                self.assertGreater(state["expiresIn"], 0)
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    state = manager.state("claude")
                    if state["state"] in {"failed", "cancelled"}:
                        break
                    time.sleep(0.03)
                self.assertEqual(state["state"], "failed")
                self.assertIn("timed out", state["error"])
                self.assertEqual(state["expiresIn"], 0)


class CliSignInRound5Tests(unittest.TestCase):
    class FakeProcess:
        def __init__(self) -> None:
            self.returncode = None
            self.terminated = False
            self.done = threading.Event()
            self.stdin = io.StringIO()
            self.stdout = None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.terminated = True
            if self.returncode is None:
                self.returncode = -15
            self.done.set()

        def wait(self, timeout=None):
            self.done.wait(timeout if timeout is not None else 0.2)
            return self.returncode

    def _store(self, directory: Path) -> "server.SecretStore":
        return server.SecretStore(
            [{"id": "claude", "title": "Claude"}, {"id": "codex", "title": "Codex"}],
            directory,
        )

    def _add_claude_account(self, manager, account_id):
        manager.secrets.set_claude_accounts([{"id": account_id}], [])

    def test_cancel_during_start_terminates_the_spawned_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = server.CliSignInManager(self._store(root / "config"))
            process = self.FakeProcess()
            entered = threading.Event()
            release = threading.Event()
            result = {}
            self._add_claude_account(manager, "acct-race")

            def fake_popen(*args, **kwargs):
                entered.set()
                release.wait(5)
                return process

            def run():
                result["state"] = manager.start("claude", account_id="acct-race")

            with mock.patch.object(server, "_resolve_signin_cli", return_value="/fake/claude"), \
                    mock.patch.object(server.subprocess, "Popen", side_effect=fake_popen):
                thread = threading.Thread(target=run)
                thread.start()
                self.assertTrue(entered.wait(5))
                cancelled = threading.Event()
                cancel_thread = threading.Thread(
                    target=lambda: (manager.cancel("claude"), cancelled.set())
                )
                cancel_thread.start()
                time.sleep(0.05)
                release.set()
                thread.join(5)
                cancel_thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertFalse(cancel_thread.is_alive())
            self.assertTrue(cancelled.is_set())
            self.assertTrue(process.terminated)
            self.assertIn(result["state"]["state"], {"cancelled", "failed"})

    def test_two_concurrent_starts_leave_one_live_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = server.CliSignInManager(self._store(root / "config"))
            processes = []
            resolver_entered = threading.Event()
            release_resolver = threading.Event()
            real_popen = server.subprocess.Popen
            self._add_claude_account(manager, "acct-double")
            count = 0
            count_lock = threading.Lock()
            script = root / "claude"
            script.write_text("#!/bin/sh\nexec /bin/sleep 60\n", encoding="utf-8")
            script.chmod(0o755)

            def resolve(_cli, _env):
                nonlocal count
                with count_lock:
                    count += 1
                    current = count
                if current == 1:
                    resolver_entered.set()
                    release_resolver.wait(5)
                return str(script)

            def tracked_popen(*args, **kwargs):
                process = real_popen(*args, **kwargs)
                processes.append(process)
                return process

            def run():
                manager.start("claude", account_id="acct-double")

            with mock.patch.object(server, "_resolve_signin_cli", side_effect=resolve), \
                    mock.patch.object(server.subprocess, "Popen", side_effect=tracked_popen):
                first = threading.Thread(target=run)
                first.start()
                self.assertTrue(resolver_entered.wait(5))
                state = manager.start("claude", account_id="acct-double")
                self.assertIn(state["state"], {"running", "waiting"})
                release_resolver.set()
                first.join(5)
                self.assertFalse(first.is_alive())
                self.assertEqual(len(processes), 1)
                self.assertIsNone(processes[0].poll())
                manager.cancel_all()
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and processes[0].poll() is None:
                    time.sleep(0.02)
                self.assertIsNotNone(processes[0].poll())

    def test_manual_claude_login_url_receives_code_through_stdin_pipe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            opaque = "z-" + "A" * 43
            expected_url = f"https://claude.ai/oauth/authorize?{opaque}"
            script = bin_dir / "claude"
            script.write_text(
                "#!/bin/sh\n"
                "echo 'Opening browser to sign in...'\n"
                "echo \"If the browser didn't open, visit:\"\n"
                f"echo '{expected_url}'\n"
                "printf 'Paste code here if prompted > '\n"
                "IFS= read -r code\n"
                "printf '%s' \"$code\" > \"$CLAUDE_CONFIG_DIR/code.txt\"\n"
                "echo done\n",
                encoding="utf-8",
            )
            script.chmod(0o755)
            manager = server.CliSignInManager(self._store(root / "config"))
            self._add_claude_account(manager, "acct-manual")
            with mock.patch.dict(os.environ, {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            }):
                started = manager.start("claude", account_id="acct-manual")
                self.assertEqual(started["state"], "waiting")
                self.assertEqual(started["url"], expected_url)
                self.assertTrue(started["needsCode"])
                submitted = manager.submit_code("claude", "ABCD-1234-CODE")
                self.assertTrue(submitted["codeSubmitted"])
                self.assertFalse(submitted["needsCode"])
                deadline = time.monotonic() + 3
                state = submitted
                while time.monotonic() < deadline:
                    state = manager.state("claude")
                    if state["state"] in {"done", "failed"}:
                        break
                    time.sleep(0.03)
                self.assertEqual(state["state"], "done", state)
                home = Path(state["home"])
                self.assertEqual((home / "code.txt").read_text(encoding="utf-8"), "ABCD-1234-CODE")
                self.assertNotIn("ABCD-1234-CODE", json.dumps(state))
                self.assertNotIn("ABCD-1234-CODE", json.dumps(manager.snapshot()))


class CliSignInRound6Tests(unittest.TestCase):
    def _store(self, directory: Path) -> "server.SecretStore":
        return server.SecretStore(
            [{"id": "claude", "title": "Claude"}, {"id": "codex", "title": "Codex"}],
            directory,
        )

    def _add_claude_accounts(self, manager, *account_ids):
        manager.secrets.set_claude_accounts(
            [{"id": account_id} for account_id in account_ids], []
        )

    def test_delayed_resolver_cannot_replace_newer_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = server.CliSignInManager(self._store(root / "config"))
            self._add_claude_accounts(manager, "acct-race")
            script = root / "claude"
            script.write_text("#!/bin/sh\nexec /bin/sleep 60\n", encoding="utf-8")
            script.chmod(0o755)
            resolver_entered = threading.Event()
            release_resolver = threading.Event()
            processes = []
            real_popen = server.subprocess.Popen
            calls = 0
            calls_lock = threading.Lock()

            def resolve(_cli, _env):
                nonlocal calls
                with calls_lock:
                    calls += 1
                    call_number = calls
                if call_number == 1:
                    resolver_entered.set()
                    release_resolver.wait(5)
                return str(script)

            def tracking_popen(*args, **kwargs):
                process = real_popen(*args, **kwargs)
                processes.append(process)
                return process

            result_a = {}
            with mock.patch.object(server, "_resolve_signin_cli", side_effect=resolve), \
                    mock.patch.object(server.subprocess, "Popen", side_effect=tracking_popen):
                first = threading.Thread(
                    target=lambda: result_a.setdefault(
                        "state", manager.start("claude", account_id="acct-race")
                    )
                )
                first.start()
                self.assertTrue(resolver_entered.wait(5))
                second = manager.start("claude", account_id="acct-race")
                self.assertIn(second["state"], {"running", "waiting"})
                release_resolver.set()
                first.join(5)
                self.assertFalse(first.is_alive())
                self.assertEqual(len(processes), 1)
                self.assertIn(result_a["state"]["state"], {"cancelled", "running", "waiting"})
                self.assertIsNone(processes[0].poll())
                manager.cancel_all()
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and processes[0].poll() is None:
                    time.sleep(0.02)
                self.assertIsNotNone(processes[0].poll())

    def test_cancel_during_account_preparation_prevents_process_creation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = server.CliSignInManager(self._store(root / "config"))
            entered = threading.Event()
            release = threading.Event()
            original = manager.secrets.prepare_account
            launches = []

            def prepare(*args, **kwargs):
                entered.set()
                release.wait(5)
                return original(*args, **kwargs)

            def run():
                manager.start("claude", account_id="acct-prepare")

            with mock.patch.object(manager.secrets, "prepare_account", side_effect=prepare), \
                    mock.patch.object(server, "_resolve_signin_cli", return_value="/fake/claude"), \
                    mock.patch.object(server.subprocess, "Popen", side_effect=lambda *a, **kw: launches.append(1)):
                thread = threading.Thread(target=run)
                thread.start()
                self.assertTrue(entered.wait(5))
                cancelled = manager.cancel("claude")
                self.assertEqual(cancelled["state"], "cancelled")
                release.set()
                thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(launches, [])
            self.assertEqual(manager.state("claude")["state"], "cancelled")

    def test_echoed_manual_code_never_appears_in_active_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            script = bin_dir / "claude"
            script.write_text(
                "#!/bin/sh\n"
                "echo 'Open https://claude.ai/oauth/authorize?z-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA'\n"
                "IFS= read -r code\n"
                "echo \"received code: $code\"\n"
                "exec /bin/sleep 20\n",
                encoding="utf-8",
            )
            script.chmod(0o755)
            manager = server.CliSignInManager(self._store(root / "config"))
            self._add_claude_accounts(manager, "acct-echo")
            code = "ABCD-1234-ECHO"
            with mock.patch.dict(os.environ, {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            }):
                started = manager.start("claude", account_id="acct-echo")
                self.assertTrue(started["needsCode"])
                manager.submit_code("claude", code)
                deadline = time.monotonic() + 3
                snapshot = manager.snapshot()
                while time.monotonic() < deadline:
                    snapshot = manager.snapshot()
                    if "received code" in snapshot["claude"]["message"].lower():
                        break
                    time.sleep(0.02)
                encoded = json.dumps(snapshot)
                self.assertNotIn(code, encoded)
                self.assertNotIn(code, json.dumps(manager.state("claude")))
                self.assertEqual(snapshot["claude"]["code"], "")
                manager.cancel("claude")

    def test_final_authorize_url_is_removed_from_exit_cancel_and_timeout_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            url = "https://claude.ai/oauth/authorize?unknown_secret=PRIVATE-URL-981"
            script = bin_dir / "claude"
            manager = server.CliSignInManager(self._store(root / "config"))
            self._add_claude_accounts(
                manager, "acct-exit-url", "acct-cancel-url", "acct-timeout-url"
            )

            def make_script(lines: str):
                script.write_text("#!/bin/sh\n" + lines, encoding="utf-8")
                script.chmod(0o755)

            with mock.patch.dict(os.environ, {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            }):
                make_script(f"echo '{url}'\nexit 3\n")
                exit_state = manager.start("claude", account_id="acct-exit-url")
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    exit_state = manager.state("claude")
                    if exit_state["state"] == "failed":
                        break
                    time.sleep(0.02)
                self.assertNotIn(url, json.dumps(exit_state))
                self.assertNotIn("PRIVATE-URL-981", json.dumps(exit_state))

                make_script(f"echo '{url}'\nexec /bin/sleep 20\n")
                manager.start("claude", account_id="acct-cancel-url")
                cancelled = manager.cancel("claude")
                self.assertNotIn(url, json.dumps(cancelled))
                self.assertNotIn("PRIVATE-URL-981", json.dumps(cancelled))

                make_script(f"echo '{url}'\nexec /bin/sleep 20\n")
                with mock.patch.object(server, "SIGNIN_TIMEOUT_SECONDS", 0.3):
                    manager.start("claude", account_id="acct-timeout-url")
                    deadline = time.monotonic() + 3
                    timed_out = manager.state("claude")
                    while time.monotonic() < deadline:
                        timed_out = manager.state("claude")
                        if timed_out["state"] == "failed":
                            break
                        time.sleep(0.02)
                self.assertEqual(timed_out["state"], "failed")
                self.assertNotIn(url, json.dumps(timed_out))
                self.assertNotIn("PRIVATE-URL-981", json.dumps(timed_out))


class CliSignInRound7Tests(unittest.TestCase):
    def _store(self, directory: Path) -> "server.SecretStore":
        return server.SecretStore(
            [{"id": "claude", "title": "Claude"}, {"id": "codex", "title": "Codex"}],
            directory,
        )

    def _add_claude_account(self, manager, account_id):
        manager.secrets.set_claude_accounts([{"id": account_id}], [])

    def test_submitted_code_is_removed_before_diagnostic_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            code = "ABCD-1234-ECHO"
            script = bin_dir / "claude"
            script.write_text(
                "#!/bin/sh\n"
                "echo 'Open https://claude.ai/oauth/authorize?z-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA'\n"
                "IFS= read -r code\n"
                "printf '%0190d%s\n' 0 \"$code\"\n"
                "exit 3\n",
                encoding="utf-8",
            )
            script.chmod(0o755)
            manager = server.CliSignInManager(self._store(root / "config"))
            self._add_claude_account(manager, "acct-prefix")
            with mock.patch.dict(os.environ, {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            }):
                started = manager.start("claude", account_id="acct-prefix")
                self.assertTrue(started["needsCode"])
                manager.submit_code("claude", code)
                deadline = time.monotonic() + 3
                state = manager.state("claude")
                while time.monotonic() < deadline:
                    state = manager.state("claude")
                    if state["state"] == "failed":
                        break
                    time.sleep(0.02)
            self.assertEqual(state["state"], "failed")
            encoded = json.dumps(state)
            self.assertNotIn(code, encoded)
            self.assertNotIn(code[:9], encoded)

    def test_uppercase_https_url_is_parsed_and_removed_from_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            url = "HTTPS://claude.ai/oauth/authorize?state=UPPER-CASE-STATE"
            script = bin_dir / "claude"
            script.write_text(
                "#!/bin/sh\n"
                f"echo '{url}'\n"
                "echo 'ftp://user:password@example.com/credential-path'\n"
                "exec /bin/sleep 20\n",
                encoding="utf-8",
            )
            script.chmod(0o755)
            manager = server.CliSignInManager(self._store(root / "config"))
            self._add_claude_account(manager, "acct-uppercase")
            with mock.patch.dict(os.environ, {
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            }):
                state = manager.start("claude", account_id="acct-uppercase")
                self.assertEqual(state["url"], url)
                self.assertNotIn(url, state["message"])
                self.assertNotIn("ftp://", state["message"])
                self.assertNotIn("password@example.com", state["message"])
                cancelled = manager.cancel("claude")
            self.assertNotIn(url, json.dumps(cancelled))
            self.assertNotIn("UPPER-CASE-STATE", json.dumps(cancelled))


class CliSignInRound9Tests(unittest.TestCase):
    def _store(self, directory: Path) -> "server.SecretStore":
        return server.SecretStore(
            [{"id": "claude", "title": "Claude"}, {"id": "codex", "title": "Codex"}],
            directory,
        )

    def test_start_for_removed_account_does_not_recreate_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = self._store(root / "config")
            manager = server.CliSignInManager(store)
            for provider in ("claude", "codex"):
                homes = store._claude_homes_dir() if provider == "claude" else store._codex_homes_dir()
                missing = "removed-account"
                with mock.patch.object(server, "_resolve_signin_cli", return_value=None):
                    state = manager.start(provider, account_id=missing)
                self.assertEqual(state["state"], "failed")
                self.assertIn("account not found", state["error"])
                self.assertFalse((homes / missing).exists())

    def test_removing_account_waits_for_cli_exit_before_deleting_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            store = self._store(root / "config")
            manager = server.CliSignInManager(store)

            for provider in ("claude", "codex"):
                saved = (
                    store.set_claude_accounts([{"title": "Remove me"}], [])
                    if provider == "claude"
                    else store.set_codex_accounts([{"title": "Remove me"}], [])
                )
                account_id = saved[0]["workspaceId"]
                homes = store._claude_homes_dir() if provider == "claude" else store._codex_homes_dir()
                home = homes / account_id
                cli = "claude" if provider == "claude" else "codex"
                env_var = "CLAUDE_CONFIG_DIR" if provider == "claude" else "CODEX_HOME"
                script = bin_dir / cli
                credential = ".credentials.json" if provider == "claude" else "auth.json"
                script.write_text(
                    "#!/bin/sh\n"
                    f"trap 'mkdir -p \"${env_var}\"; printf live > \"${env_var}/{credential}\"; exit 0' TERM\n"
                    "echo ready\n"
                    "while :; do /bin/sleep 0.05; done\n",
                    encoding="utf-8",
                )
                script.chmod(0o755)
                with mock.patch.dict(os.environ, {
                    "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                }):
                    state = manager.start(provider, account_id=account_id)
                    self.assertIn(state["state"], {"running", "waiting"})
                    self.assertTrue(home.is_dir())
                    before_remove = lambda account, provider_id=provider: manager.cancel_account_and_wait(
                        provider_id, str(account.get("id") or "")
                    )
                    expected = saved
                    updated = (
                        store.set_claude_accounts([], expected, before_remove=before_remove)
                        if provider == "claude"
                        else store.set_codex_accounts([], expected, before_remove=before_remove)
                    )
                    self.assertEqual(updated, [])
                    self.assertFalse(home.exists())
                    self.assertEqual(manager.state(provider)["state"], "cancelled")

    def test_removing_replaced_signin_waits_for_the_old_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            store = self._store(root / "config")
            manager = server.CliSignInManager(store)
            app = mock.Mock()
            app.secrets = store
            app.signins = manager

            for provider in ("claude", "codex"):
                saved = (
                    store.set_claude_accounts([{"title": "Old"}, {"title": "Current"}], [])
                    if provider == "claude"
                    else store.set_codex_accounts([{"title": "Old"}, {"title": "Current"}], [])
                )
                old_id = saved[0]["workspaceId"]
                current_id = saved[1]["workspaceId"]
                homes = store._claude_homes_dir() if provider == "claude" else store._codex_homes_dir()
                old_home = homes / old_id
                cli = "claude" if provider == "claude" else "codex"
                env_var = "CLAUDE_CONFIG_DIR" if provider == "claude" else "CODEX_HOME"
                credential = ".credentials.json" if provider == "claude" else "auth.json"
                script = bin_dir / cli
                script.write_text(
                    "#!/bin/sh\n"
                    f"trap '/bin/sleep 1; mkdir -p \"${env_var}\"; printf late > \"${env_var}/{credential}\"; exit 0' TERM\n"
                    "echo ready\n"
                    "while :; do /bin/sleep 0.05; done\n",
                    encoding="utf-8",
                )
                script.chmod(0o755)
                try:
                    with mock.patch.dict(os.environ, {
                        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                    }):
                        old_state = manager.start(provider, account_id=old_id)
                        self.assertIn(old_state["state"], {"running", "waiting"})
                        current_state = manager.start(provider, account_id=current_id)
                        self.assertIn(current_state["state"], {"running", "waiting"})
                        self.assertTrue(old_home.exists())
                        keep = [{
                            "index": 2,
                            "title": "Current",
                            "workspaceId": current_id,
                        }]
                        started_at = time.monotonic()
                        status, payload = SettingsBatchHttpTests().post(
                            app,
                            f"/api/{provider}-accounts",
                            {"accounts": keep, "expected": saved},
                        )
                        elapsed = time.monotonic() - started_at
                        self.assertEqual(status, 200, payload)
                        self.assertGreaterEqual(elapsed, 0.3)
                        self.assertEqual(payload["accounts"][0]["workspaceId"], current_id)
                        deadline = time.monotonic() + 1.3
                        while time.monotonic() < deadline and old_home.exists():
                            time.sleep(0.02)
                        self.assertFalse(old_home.exists())
                finally:
                    manager.cancel_all()


class CliSignInRound10Tests(unittest.TestCase):
    def _store(self, directory: Path) -> "server.SecretStore":
        return server.SecretStore(
            [{"id": "claude", "title": "Claude"}, {"id": "codex", "title": "Codex"}],
            directory,
        )

    class StuckProcess:
        def __init__(self):
            self.stdin = io.StringIO()
            self.terminated = False
            self.killed = False

        def poll(self):
            return None

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.killed = True

        def wait(self, timeout=None):
            raise server.subprocess.TimeoutExpired("cli", timeout)

    def test_cancel_account_wait_raises_value_error_if_child_does_not_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manager = server.CliSignInManager(self._store(Path(tmp) / "config"))
            process = self.StuckProcess()
            manager._sessions["claude"] = {
                "accountId": "stuck-account",
                "state": "running",
                "message": "",
                "url": "",
                "code": "",
                "_process": process,
            }
            with self.assertRaisesRegex(ValueError, "account removal was cancelled"):
                manager.cancel_account_and_wait("claude", "stuck-account")
            self.assertTrue(process.terminated)
            self.assertTrue(process.killed)

    def test_cancel_all_continues_after_one_cli_fails_to_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manager = server.CliSignInManager(self._store(Path(tmp) / "config"))
            manager._sessions = {
                "claude": {"accountId": "claude-stuck"},
                "codex": {"accountId": "codex-stop"},
            }
            calls = []

            def stop(provider, account_id):
                calls.append((provider, account_id))
                if provider == "claude":
                    raise ValueError("the CLI sign-in process did not stop")

            with mock.patch.object(manager, "cancel_account_and_wait", side_effect=stop):
                manager.cancel_all()
            self.assertEqual(set(calls), {("claude", "claude-stuck"), ("codex", "codex-stop")})
            self.assertEqual(manager._shutdown_errors, ["the CLI sign-in process did not stop"])
