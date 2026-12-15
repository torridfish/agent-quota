"""Configuration tests for Zen workspace selectors."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import toml_edit
import zen_workspaces as zen
from tests.isolated_home import IsolatedHome


_HOME = IsolatedHome()
setUpModule = _HOME.start
tearDownModule = _HOME.stop


def write_conf(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


class ZenWorkspaceConfigTests(unittest.TestCase):
    def test_isolated_home_redirects_the_workspace_config(self) -> None:
        self.assertEqual(
            zen.ZEN_CONFIG_PATH,
            _HOME.path / ".config" / "agent-quota" / "zen.conf",
        )

    def test_legacy_last_nonempty_is_separate_from_saved_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "zen.conf"
            with mock.patch.object(zen, "ZEN_CONFIG_PATH", path):
                self.assertEqual(
                    zen.load_zen_config(),
                    {"WORKSPACE_ID": None, "workspaces": []},
                )
                write_conf(
                    path,
                    "WORKSPACE_ID=old\n WORKSPACE_ID = legacy=value \nWORKSPACE_ID=\n",
                )
                self.assertEqual(
                    zen.load_zen_config(),
                    {"WORKSPACE_ID": "legacy=value", "workspaces": []},
                )
                write_conf(path, "WORKSPACE_ID=legacy\nWORKSPACE_ID_1=wrk_A\n")
                self.assertEqual(
                    zen.load_zen_config(path),
                    {
                        "WORKSPACE_ID": "legacy",
                        "workspaces": [
                            {"index": 1, "workspaceId": "wrk_A", "title": ""}
                        ],
                    },
                )

    def test_reads_do_not_require_a_lock_or_writable_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "zen.conf"
            with mock.patch.object(
                toml_edit, "lock_dir", side_effect=PermissionError("read-only home")
            ):
                self.assertEqual(
                    zen.load_zen_config(path),
                    {"WORKSPACE_ID": None, "workspaces": []},
                )
                write_conf(path, "WORKSPACE_ID_1=wrk_A\n")
                self.assertEqual(
                    zen.load_saved_workspaces(path),
                    [{"index": 1, "workspaceId": "wrk_A", "title": ""}],
                )

    def test_numbered_selectors_in_numeric_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "zen.conf"
            write_conf(
                path,
                "WORKSPACE_ID_10=wrk_Ten\nWORKSPACE_ID_3=wrk_A-1_b\n"
                "WORKSPACE_ID_2=wrk_old\nWORKSPACE_ID_2=wrk_A-1_b\n"
                "WORKSPACE_TITLE_2=Team (west)\nWORKSPACE_TITLE_3=Duplicate\n"
                "WORKSPACE_ID_0=wrk_zero\nWORKSPACE_ID_01=wrk_leading\n"
                "WORKSPACE_ID_4=wrk_bad/path\nWORKSPACE_ID_5=private\nCOOKIE=secret\n",
            )
            saved = zen.load_saved_workspaces(path)
        self.assertEqual(
            saved,
            [
                {"index": 2, "workspaceId": "wrk_A-1_b", "title": "Team (west)"},
                {"index": 10, "workspaceId": "wrk_Ten", "title": ""},
            ],
        )
        self.assertEqual(zen.workspace_titles(saved), ["Team (west)", "wrk_Ten"])

    def test_replace_renumbers_and_clear_preserves_credentials_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "zen.conf"
            unrelated = b"# WORKSPACE_ID_3=comment\r\nCOOKIE=private==\r\nWORKSPACE_ID=wrk_old\r\n"
            path.write_bytes(
                unrelated
                + b"WORKSPACE_ID_7=wrk_A\r\nWORKSPACE_TITLE_7=A\r\n"
                b"WORKSPACE_ID_9=wrk_stale\r\nWORKSPACE_TITLE_9=stale\r\n"
            )
            entries = [
                {"workspaceId": "wrk_B", "title": " B (2) "},
                {"workspaceId": "wrk_A"},
            ]
            saved = zen.update_zen_workspaces(
                entries, zen.load_saved_workspaces(path), path
            )
            self.assertEqual(
                saved,
                [
                    {"index": 1, "workspaceId": "wrk_B", "title": "B (2)"},
                    {"index": 2, "workspaceId": "wrk_A", "title": ""},
                ],
            )
            self.assertEqual(zen.load_saved_workspaces(path), saved)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(zen.update_zen_workspaces([], saved, path), [])
            self.assertEqual(path.read_bytes(), unrelated)

    def test_save_rejects_malformed_numbered_lines_without_deleting_them(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "zen.conf"
            original = (
                "WORKSPACE_ID_1=wrk_A\n"
                "WORKSPACE_ID_03=wrk_C\n"
                "WORKSPACE_ID_2=org_B\n"
            )
            write_conf(path, original)
            current = zen.load_saved_workspaces(path)
            with self.assertRaises(ValueError) as error:
                zen.update_zen_workspaces(
                    [{"workspaceId": "wrk_A", "title": "Renamed"}], current, path
                )
            self.assertIn("WORKSPACE_ID_03", str(error.exception))
            self.assertIn("WORKSPACE_ID_2", str(error.exception))
            self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_invalid_replacement_leaves_file_unchanged(self) -> None:
        invalid = [
            None,
            [None],
            [{}],
            [{"workspaceId": None}],
            [{"workspaceId": "wrk_"}],
            [{"workspaceId": "wrk_é"}],
            [{"workspaceId": "wrk_x/y"}],
            [{"workspaceId": "private"}],
            [{"workspaceId": "wrk_A"}, {"workspaceId": "wrk_A"}],
            [{"workspaceId": "wrk_A", "title": "x\nCOOKIE=private"}],
            [{"workspaceId": "wrk_A", "title": "x" * 41}],
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "zen.conf"
            write_conf(path, "COOKIE=private\n")
            for entries in invalid:
                with self.subTest(entries=entries):
                    with self.assertRaises(ValueError) as error:
                        zen.update_zen_workspaces(entries, [], path)
                    self.assertNotIn("private", str(error.exception))
                    self.assertEqual(
                        path.read_text(encoding="utf-8"), "COOKIE=private\n"
                    )

    def test_save_rejects_duplicate_workspace_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "zen.conf"
            original = (
                "WORKSPACE_ID_1=wrk_A\n"
                "WORKSPACE_ID_2=wrk_A\n"
            )
            write_conf(path, original)
            current = zen.load_saved_workspaces(path)
            with self.assertRaises(ValueError) as error:
                zen.update_zen_workspaces(
                    [{"workspaceId": "wrk_A", "title": "Renamed"}],
                    current,
                    path,
                )
            self.assertIn("WORKSPACE_ID_2", str(error.exception))
            self.assertIn("workspace 2", str(error.exception))
            self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_save_rejects_a_title_without_a_matching_workspace_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "zen.conf"
            original = "WORKSPACE_ID_1=wrk_A\nWORKSPACE_TITLE_9=Orphan\n"
            write_conf(path, original)
            current = zen.load_saved_workspaces(path)
            with self.assertRaises(ValueError) as error:
                zen.update_zen_workspaces(
                    [{"workspaceId": "wrk_A", "title": "Renamed"}],
                    current,
                    path,
                )
            self.assertIn("WORKSPACE_TITLE_9", str(error.exception))
            self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_partial_save_preserves_an_unchanged_invalid_title(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "zen.conf"
            invalid_title = "x" * 41
            write_conf(
                path,
                "WORKSPACE_ID_1=wrk_A\n"
                f"WORKSPACE_TITLE_1={invalid_title}\n"
                "WORKSPACE_ID_2=wrk_B\n",
            )
            current = zen.load_saved_workspaces(path)
            saved, errors = zen.update_zen_workspaces_report(
                [
                    {"workspaceId": "wrk_A", "title": invalid_title},
                    {"workspaceId": "wrk_B", "title": "Renamed"},
                ],
                current,
                path,
            )
            self.assertEqual(
                saved,
                [
                    {"index": 1, "workspaceId": "wrk_A", "title": invalid_title},
                    {"index": 2, "workspaceId": "wrk_B", "title": "Renamed"},
                ],
            )
            self.assertEqual(len(errors), 1)
            self.assertIn("workspace 1", errors[0])
            self.assertEqual(zen.load_saved_workspaces(path), saved)

    def test_invalid_hand_written_title_can_be_cleared(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "zen.conf"
            write_conf(
                path,
                "WORKSPACE_ID_1=wrk_A\n"
                f"WORKSPACE_TITLE_1={'x' * 41}\n",
            )
            current = zen.load_saved_workspaces(path)
            saved = zen.update_zen_workspaces(
                [{"workspaceId": "wrk_A", "title": ""}], current, path
            )
            self.assertEqual(
                saved, [{"index": 1, "workspaceId": "wrk_A", "title": ""}]
            )

    def test_numbered_validation_errors_name_the_row_and_field(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "zen.conf"
            with self.assertRaises(ValueError) as error:
                zen.update_zen_workspaces([{"workspaceId": "private"}], [], path)
            self.assertIn("workspace 1", str(error.exception))
            self.assertIn("wrk_", str(error.exception))
            self.assertNotIn("private", str(error.exception))
            with self.assertRaises(ValueError) as error:
                zen.update_zen_workspaces(
                    [{"workspaceId": "wrk_A", "title": "x" * 41}], [], path
                )
            self.assertIn("workspace 1", str(error.exception))
            self.assertIn("workspace title", str(error.exception))

    def test_snapshot_required_and_checks_id_even_with_same_title(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "zen.conf"
            saved = zen.update_zen_workspaces([{"workspaceId": "wrk_A"}], [], path)
            current = zen.update_zen_workspaces(
                [{"workspaceId": "wrk_B"}], saved, path
            )
            for expected in (None, {}, [], saved):
                with self.subTest(expected=expected), self.assertRaises(ValueError):
                    zen.update_zen_workspaces([], expected, path)
            self.assertEqual(zen.load_saved_workspaces(path), current)

    def test_only_growth_past_ten_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "zen.conf"
            entries = [{"workspaceId": f"wrk_{i}"} for i in range(11)]
            with self.assertRaises(ValueError):
                zen.update_zen_workspaces(entries, [], path)
            write_conf(
                path,
                "".join(f"WORKSPACE_ID_{i}=wrk_{i}\n" for i in range(1, 13)),
            )
            self.assertEqual(
                len(
                    zen.update_zen_workspaces(
                        entries, zen.load_saved_workspaces(path), path
                    )
                ),
                11,
            )
