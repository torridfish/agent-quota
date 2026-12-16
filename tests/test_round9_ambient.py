"""Round 9 regressions for ambient CLI credential isolation."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import claude_accounts
import codex_accounts
from tests.isolated_home import IsolatedHome
from tests.round9_helpers import remove_tree_or_link, write_claude, write_codex

_HOME = IsolatedHome()
setUpModule = _HOME.start
tearDownModule = _HOME.stop


class Round9AmbientTests(unittest.TestCase):
    def setUp(self) -> None:
        for target in (
            claude_accounts.CLAUDE_HOMES_DIR,
            claude_accounts.AMBIENT_CLAUDE_DIR,
            codex_accounts.CODEX_HOMES_DIR,
            codex_accounts.AMBIENT_CODEX_DIR,
        ):
            remove_tree_or_link(target)

    def test_environment_override_inside_owned_homes_is_not_ambient(self) -> None:
        claude_account = claude_accounts.create_claude_account("Claude")
        claude_home = Path(claude_account["home"])
        outside_claude = Path(tempfile.mkdtemp()) / "linked-claude"
        outside_claude.mkdir()
        write_claude(outside_claude)
        (claude_home / ".credentials.json").symlink_to(outside_claude / ".credentials.json")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}):
            self.assertNotEqual(claude_accounts.ambient_dir_default(), claude_home)
            self.assertFalse(claude_accounts.is_ambient_home(claude_home))
            with self.assertRaisesRegex(ValueError, "symbolic link"):
                claude_accounts.read_credentials(claude_home)

        codex_account = codex_accounts.create_codex_account("Codex")
        codex_home = Path(codex_account["home"])
        outside_codex = Path(tempfile.mkdtemp()) / "linked-codex"
        outside_codex.mkdir()
        write_codex(outside_codex)
        (codex_home / "auth.json").symlink_to(outside_codex / "auth.json")
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}):
            self.assertNotEqual(codex_accounts.ambient_dir_default(), codex_home)
            self.assertFalse(codex_accounts.is_ambient_home(codex_home))
            with self.assertRaisesRegex(ValueError, "symbolic link"):
                codex_accounts.read_auth_json(codex_home)
    def test_owned_home_environment_overrides_do_not_skip_refresh_or_symlink_checks(self) -> None:
        claude_account = claude_accounts.create_claude_account("Claude")
        claude_home = Path(claude_account["home"])
        outside_claude = Path(tempfile.mkdtemp()) / "outside-claude"
        outside_claude.mkdir()
        write_claude(outside_claude)
        (claude_home / ".credentials.json").symlink_to(outside_claude / ".credentials.json")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude_home)}):
            self.assertNotEqual(claude_accounts.ambient_dir_default(), claude_home)
            self.assertFalse(claude_accounts.is_ambient_home(claude_home))
            with self.assertRaisesRegex(ValueError, "symbolic link"):
                claude_accounts.read_credentials(claude_home)

        codex_account = codex_accounts.create_codex_account("Codex")
        codex_home = Path(codex_account["home"])
        outside_codex = Path(tempfile.mkdtemp()) / "outside-codex"
        outside_codex.mkdir()
        write_codex(outside_codex)
        (codex_home / "auth.json").symlink_to(outside_codex / "auth.json")
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}):
            self.assertNotEqual(codex_accounts.ambient_dir_default(), codex_home)
            self.assertFalse(codex_accounts.is_ambient_home(codex_home))
            with self.assertRaisesRegex(ValueError, "symbolic link"):
                codex_accounts.read_auth_json(codex_home)
    def test_copied_ambient_refresh_token_is_not_exchanged(self) -> None:
        ambient_claude = claude_accounts.AMBIENT_CLAUDE_DIR
        ambient_claude.mkdir(parents=True, exist_ok=True)
        write_claude(ambient_claude, access="ambient-access", refresh="shared-refresh")
        owned_claude = claude_accounts.create_claude_account("Copy")
        write_claude(Path(owned_claude["home"]), access="copied-access", refresh="shared-refresh")
        claude_snapshot = {
            **claude_accounts.load_saved_accounts(claude_accounts.CLAUDE_HOMES_DIR)[0],
            "access_token": "copied-access",
            "refresh_token": "shared-refresh",
        }
        claude_before = (Path(owned_claude["home"]) / ".credentials.json").read_bytes()
        claude_calls = []
        with self.assertRaisesRegex(claude_accounts.ClaudeAccountError, "sign in separately"):
            claude_accounts.refresh_saved_account(
                claude_snapshot,
                lambda token: claude_calls.append(token),
            )
        self.assertEqual(claude_calls, [])
        self.assertEqual((Path(owned_claude["home"]) / ".credentials.json").read_bytes(), claude_before)

        ambient_codex = codex_accounts.AMBIENT_CODEX_DIR
        ambient_codex.mkdir(parents=True, exist_ok=True)
        write_codex(ambient_codex, access="ambient-access", refresh="shared-refresh")
        owned_codex = codex_accounts.create_codex_account("Copy")
        write_codex(Path(owned_codex["home"]), access="copied-access", refresh="shared-refresh")
        codex_snapshot = {
            **codex_accounts.load_saved_accounts(codex_accounts.CODEX_HOMES_DIR)[0],
            "access_token": "copied-access",
            "refresh_token": "shared-refresh",
        }
        codex_before = (Path(owned_codex["home"]) / "auth.json").read_bytes()
        codex_calls = []
        with self.assertRaisesRegex(codex_accounts.CodexAccountError, "sign in separately"):
            codex_accounts.refresh_saved_account(
                codex_snapshot,
                lambda token: codex_calls.append(token),
            )
        self.assertEqual(codex_calls, [])
        self.assertEqual((Path(owned_codex["home"]) / "auth.json").read_bytes(), codex_before)
