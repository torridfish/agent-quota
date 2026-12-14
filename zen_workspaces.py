"""Read and replace numbered workspace selectors in zen.conf."""

from __future__ import annotations

import re
from pathlib import Path

from go_accounts import check_title, parse_conf
from toml_edit import (
    edit_secret_file,
    join_lines,
    read_secret_lines,
    secret_assignment_key,
    split_lines,
)

ZEN_CONFIG_PATH = Path("~/.config/agent-quota/zen.conf").expanduser()
MAX_WORKSPACES = 10
_WORKSPACE_ID = re.compile(r"wrk_[a-zA-Z0-9_-]+")
_ID_KEY = re.compile(r"WORKSPACE_ID_([1-9][0-9]*)")
_NUMBERED_KEY = re.compile(r"WORKSPACE_(?:ID|TITLE)_\d+")


def _workspaces(text: str) -> list[dict]:
    values = parse_conf(text)
    selectors = {}
    for key, value in values.items():
        match = _ID_KEY.fullmatch(key)
        if match and _WORKSPACE_ID.fullmatch(value):
            try:
                index = int(match[1])
            except ValueError:  # Too many digits for Python to convert.
                continue
            selectors[index] = value

    saved = []
    seen = set()
    for index, workspace_id in sorted(selectors.items()):
        if workspace_id in seen:
            continue
        seen.add(workspace_id)
        title = values.get(f"WORKSPACE_TITLE_{index}", "")
        saved.append({"index": index, "title": title, "workspaceId": workspace_id})
    return saved


def load_zen_config(config_path: Path | None = None) -> dict:
    """Read the legacy fallback and public workspace list from one snapshot.

    Reads do not take the writer lock. A single open reads the complete file,
    and atomic writes replace the inode, so reads do not need writable home
    directories or lock setup.
    """
    path = config_path or ZEN_CONFIG_PATH
    try:
        lines = read_secret_lines(path)
    except FileNotFoundError:
        lines = []
    legacy = None
    for line in lines:
        if secret_assignment_key(line) == "WORKSPACE_ID":
            legacy = line.partition("=")[2].strip() or legacy
    return {"WORKSPACE_ID": legacy, "workspaces": _workspaces("\n".join(lines))}


def load_saved_workspaces(config_path: Path | None = None) -> list[dict]:
    return load_zen_config(config_path)["workspaces"]


def workspace_titles(workspaces: list[dict]) -> list[str]:
    return [item["title"] or item["workspaceId"] for item in workspaces]


def _checked_workspaces(entries: list, limit: int) -> list[dict]:
    if len(entries) > limit:
        raise ValueError(f"at most {limit} workspaces")
    checked = []
    seen = set()
    for index, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            raise ValueError("each workspace must be an object")
        workspace_id = entry.get("workspaceId")
        if not isinstance(workspace_id, str) or not _WORKSPACE_ID.fullmatch(workspace_id):
            raise ValueError("invalid Zen workspace ID")
        if workspace_id in seen:
            raise ValueError("duplicate Zen workspace ID")
        seen.add(workspace_id)
        title = check_title(entry.get("title", ""))
        checked.append({"index": index, "title": title, "workspaceId": workspace_id})
    return checked


def update_zen_workspaces(
    entries: object, expected: object, config_path: Path | None = None
) -> list[dict]:
    """Replace all numbered selectors if the public list still matches the page."""
    if not isinstance(entries, list):
        raise ValueError("workspaces must be a list")
    if not isinstance(expected, list) or any(
        not isinstance(item, dict) or type(item.get("index")) is not int for item in expected
    ):
        raise ValueError("expected must be the workspace list the page rendered")

    result: list[dict] = []

    def edit(text: str) -> str:
        current = _workspaces(text)
        if current != expected:
            raise ValueError("Zen workspaces changed since the page loaded; reload and retry")
        # Allow edits to a longer hand-written list without letting it grow.
        result[:] = _checked_workspaces(entries, max(MAX_WORKSPACES, len(current)))
        lines, newline = split_lines(text)
        kept = [line for line in lines if not _NUMBERED_KEY.fullmatch(secret_assignment_key(line) or "")]
        for item in result:
            index = item["index"]
            kept.append(f"WORKSPACE_ID_{index}={item['workspaceId']}")
            if item["title"]:
                kept.append(f"WORKSPACE_TITLE_{index}={item['title']}")
        return join_lines(kept, newline)

    edit_secret_file(config_path or ZEN_CONFIG_PATH, edit)
    return result
