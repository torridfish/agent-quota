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
_NUMBERED_KEY = re.compile(r"WORKSPACE_(ID|TITLE)_(\d+)")
_INDEX = re.compile(r"[1-9][0-9]*")
_ID_ERROR = "workspace IDs must start with wrk_ and use only letters, digits, _ or -"


def _title_error(error: ValueError) -> str:
    return str(error).replace(
        "account title", "workspace title"
    ).replace("credential value", "workspace title")


def _numbered_problems(text: str) -> list[str]:
    """Selector lines that a save must not discard silently.

    Titles are not selectors: a save replaces them from the submitted rows, so
    an invalid hand-written title can be repaired or removed on the page. An
    empty numbered value carries no data and is treated as absent.
    """
    problems: list[str] = []
    ids: list[tuple[int, str, str]] = []
    titles: list[tuple[int, str, str]] = []
    valid_id_indexes: set[int] = set()
    for key, value in parse_conf(text).items():
        match = _NUMBERED_KEY.fullmatch(key)
        if match is None:
            continue
        kind, raw_index = match.groups()
        if _INDEX.fullmatch(raw_index) is None:
            if value:
                problems.append(f"{key}: use a positive index without leading zeros")
            continue
        try:
            index = int(raw_index)
        except ValueError:
            if value:
                problems.append(f"{key}: index is too large")
            continue
        if not value:
            continue
        if kind == "ID":
            if _WORKSPACE_ID.fullmatch(value) is None:
                problems.append(f"{key} (workspace {index}): {_ID_ERROR}")
            else:
                ids.append((index, key, value))
                valid_id_indexes.add(index)
        else:
            titles.append((index, key, value))

    seen: dict[str, str] = {}
    for index, key, value in sorted(ids):
        if value in seen:
            problems.append(
                f"{key} (workspace {index}): workspace ID is also used by {seen[value]}"
            )
        else:
            seen[value] = key
    for index, key, _value in sorted(titles):
        if index not in valid_id_indexes:
            problems.append(
                f"{key} (workspace {index}): title has no matching workspace ID"
            )
    return problems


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


def _plan_workspaces(
    entries: list, expected: list, limit: int
) -> tuple[list[dict], list[str]]:
    """Valid rows to save and per-row errors.

    An unchanged invalid title is preserved verbatim, so a broken hand-written
    row does not block an edit to another row. A changed invalid title keeps
    the previous raw title and reports the row error.
    """
    if len(entries) > limit:
        raise ValueError(f"at most {limit} workspaces")
    originals = {
        item["workspaceId"]: item
        for item in expected
        if isinstance(item, dict) and isinstance(item.get("workspaceId"), str)
    }
    checked: list[dict] = []
    errors: list[str] = []
    seen: set[str] = set()
    for position, entry in enumerate(entries, 1):
        label = f"workspace {position}"
        if not isinstance(entry, dict):
            errors.append(f"{label} must be an object")
            continue
        workspace_id = entry.get("workspaceId")
        if not isinstance(workspace_id, str) or not _WORKSPACE_ID.fullmatch(workspace_id):
            errors.append(f"{label}: {_ID_ERROR}")
            continue
        if workspace_id in seen:
            errors.append(f"{label}: the same workspace ID is listed twice")
            continue
        seen.add(workspace_id)
        raw_title = entry.get("title", "")
        original = originals.get(workspace_id)
        try:
            title = check_title(raw_title)
        except ValueError as error:
            errors.append(f"{label}: {_title_error(error)}")
            if original is None:
                continue
            fallback = original.get("title", "")
            title = str(fallback) if isinstance(fallback, str) else ""
        checked.append(
            {
                "index": len(checked) + 1,
                "title": title,
                "workspaceId": workspace_id,
            }
        )
    return checked, errors


def _replace_workspaces(
    entries: object,
    expected: object,
    config_path: Path | None,
    *,
    partial: bool,
) -> tuple[list[dict], list[str]]:
    if not isinstance(entries, list):
        raise ValueError("workspaces must be a list")
    if not isinstance(expected, list) or any(
        not isinstance(item, dict) or type(item.get("index")) is not int for item in expected
    ):
        raise ValueError("expected must be the workspace list the page rendered")

    saved: list[dict] = []
    row_errors: list[str] = []

    def edit(text: str) -> str:
        current = _workspaces(text)
        if current != expected:
            raise ValueError("Zen workspaces changed since the page loaded; reload and retry")
        problems = _numbered_problems(text)
        if problems:
            raise ValueError("; ".join(problems[:3]))
        # Allow edits to a longer hand-written list without letting it grow.
        checked, errors = _plan_workspaces(
            entries, expected, max(MAX_WORKSPACES, len(current))
        )
        if errors and not partial:
            raise ValueError("; ".join(errors[:3]))
        saved[:] = checked
        row_errors[:] = errors
        lines, newline = split_lines(text)
        kept = [
            line
            for line in lines
            if not _NUMBERED_KEY.fullmatch(secret_assignment_key(line) or "")
        ]
        for item in saved:
            index = item["index"]
            kept.append(f"WORKSPACE_ID_{index}={item['workspaceId']}")
            if item["title"]:
                kept.append(f"WORKSPACE_TITLE_{index}={item['title']}")
        return join_lines(kept, newline)

    edit_secret_file(config_path or ZEN_CONFIG_PATH, edit)
    return saved, row_errors


def update_zen_workspaces_report(
    entries: object, expected: object, config_path: Path | None = None
) -> tuple[list[dict], list[str]]:
    """Save valid rows and return them with per-row validation errors."""
    return _replace_workspaces(entries, expected, config_path, partial=True)


def update_zen_workspaces(
    entries: object, expected: object, config_path: Path | None = None
) -> list[dict]:
    """Replace all numbered selectors if every submitted row is valid."""
    saved, errors = _replace_workspaces(entries, expected, config_path, partial=False)
    if errors:  # Defensive: non-partial saves raise before writing.
        raise ValueError("; ".join(errors[:3]))
    return saved
