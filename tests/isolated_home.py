"""Temporary home for tests that use Agent Quota's cache or credentials."""

import os
import tempfile
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from unittest import mock

import agent_quota
import claude_accounts
import codex_accounts
import common
import gemini_accounts
import go_accounts
import zen_workspaces
from providers import antigravity, copilot, deepseek, moonshot, openrouter, zai, zen


class IsolatedHome:
    """Bind start and stop to setUpModule and tearDownModule in each test module."""

    def start(self) -> None:
        with ExitStack() as stack:
            self.path = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            # File locks use HOME at runtime and must ignore XDG_CACHE_HOME.
            stack.enter_context(mock.patch.dict(os.environ, {
                "HOME": str(self.path),
                "XDG_CACHE_HOME": str(self.path / "xdg-cache-ignored"),
            }))

            # Discovery can import these modules before setUpModule runs. Redirect
            # the paths that they already resolved, including setup's secret paths.
            cache = self.path / ".cache" / "agent-quota"
            config = self.path / ".config" / "agent-quota"
            stack.enter_context(mock.patch.object(common, "CACHE_DIR", cache))
            stack.enter_context(mock.patch.object(
                antigravity, "_AGY_BIN_CANDIDATES", (self.path / ".local" / "bin" / "agy",)
            ))
            for module in (
                agent_quota, antigravity, copilot, deepseek, moonshot, openrouter, zai, zen
            ):
                path = config / module.CONFIG_PATH.name
                stack.enter_context(mock.patch.object(module, "CONFIG_PATH", path))
            for module, attr in (
                (claude_accounts, "CLAUDE_CONFIG_PATH"),
                (codex_accounts, "CODEX_CONFIG_PATH"),
                (gemini_accounts, "GEMINI_CONFIG_PATH"),
                (go_accounts, "GO_CONFIG_PATH"),
                (zen_workspaces, "ZEN_CONFIG_PATH"),
            ):
                path = config / getattr(module, attr).name
                stack.enter_context(mock.patch.object(module, attr, path))
            stack.enter_context(mock.patch.object(
                claude_accounts, "CLAUDE_HOMES_DIR", config / "claude-homes"
            ))
            stack.enter_context(mock.patch.object(
                codex_accounts, "CODEX_HOMES_DIR", config / "codex-homes"
            ))
            stack.enter_context(mock.patch.object(
                claude_accounts, "AMBIENT_CLAUDE_DIR", self.path / ".claude"
            ))
            stack.enter_context(mock.patch.object(
                codex_accounts, "AMBIENT_CODEX_DIR", self.path / ".codex"
            ))
            stack.enter_context(mock.patch.dict(agent_quota.PROVIDER_META, {
                key: replace(meta, secret_path=config / meta.secret_path.name)
                for key, meta in agent_quota.PROVIDER_META.items()
                if meta.secret_path is not None
            }))
            self._stack = stack.pop_all()

    def stop(self) -> None:
        self._stack.close()
