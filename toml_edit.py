"""Dependency-free helpers for editing the shared agent-quota config.toml.

Both the CLI (agent_quota.py) and the GNOME settings server
(gnome-shell-extension/settings_server.py) rewrite config.toml in place.  This
module is the one copy of the pieces they share: the lexical scanner that
groups multi-line values into logical entries, an atomic file replacement, and
an advisory cross-process lock (kept under the cache directory, not beside the
file).  It imports only the standard library so the settings server can load
it without pulling in the CLI's dependencies.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX hosts have no flock
    fcntl = None  # type: ignore[assignment]

# `[table]` or `["quoted table"]`; array-of-tables entries are rejected by
# :func:`replace_tables` (a `[[table]]` next to `[table]` would define it twice).
_TABLE_HEADER = re.compile(
    r"^\s*\[(?P<array>\[)?\s*(?P<name>[^\[\]]+?)\s*\]?\]\s*(?:#.*)?$"
)


def table_header(line: str) -> tuple[str | None, bool]:
    """(table name, is array-of-tables) of a `[table]` header line, else (None, False).

    The name comes back without its surrounding quotes. Only real header lines
    match; a `[`-led line inside a multi-line value is a continuation, and the
    caller only inspects the first line of a logical entry anyway.
    """
    match = _TABLE_HEADER.match(line)
    if match is None:
        return None, False
    name = match.group("name").strip()
    if len(name) >= 2 and name[0] == name[-1] and name[0] in "\"'":
        name = name[1:-1]
    return name, match.group("array") is not None


def scan_line(line: str, ml_delim: str | None, depth: int) -> tuple[str | None, int]:
    """Advance the TOML lexical state across one line.

    Tracks multi-line strings and array bracket depth so a value spanning
    several lines is one logical entry.  Returns (open multi-line string
    delimiter, bracket depth) at the end of the line.
    """
    i, n = 0, len(line)
    while i < n:
        if ml_delim is not None:
            # Inside a multi-line string.  In a basic string (""") a backslash
            # escapes the next character, so \""" is an escaped quote plus two
            # more quotes, not a terminator; literal strings (''') have no
            # escapes.
            if ml_delim == '"""' and line[i] == "\\":
                i += 2
            elif line.startswith(ml_delim, i):
                i += 3
                # Up to two further quotes directly before the terminator are
                # string content (`""""` is one quote plus the terminator).
                extra = 0
                while extra < 2 and i < n and line[i] == ml_delim[0]:
                    i += 1
                    extra += 1
                ml_delim = None
            else:
                i += 1
            continue
        ch = line[i]
        if ch == "#":
            break
        if line.startswith('"""', i) or line.startswith("'''", i):
            ml_delim = line[i : i + 3]
            i += 3
        elif ch == '"':
            i += 1
            while i < n and line[i] != '"':
                i += 2 if line[i] == "\\" else 1
            i += 1
        elif ch == "'":
            end = line.find("'", i + 1)
            i = n if end < 0 else end + 1
        else:
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth = max(0, depth - 1)
            i += 1
    return ml_delim, depth


def line_comment(line: str) -> str | None:
    """Return the `# ...` comment that ends a single-line statement, else None.

    Quotes are tracked so a `#` inside a basic or literal string is not a
    comment.  Meant for lines of a one-line-string array or assignment; a
    multi-line string spanning lines is not tracked.
    """
    i, n = 0, len(line)
    while i < n:
        ch = line[i]
        if ch == "#":
            return line[i:].rstrip()
        if ch == '"':
            i += 1
            while i < n and line[i] != '"':
                i += 2 if line[i] == "\\" else 1
        elif ch == "'":
            end = line.find("'", i + 1)
            i = n if end < 0 else end
        i += 1
    return None


def logical_entries(lines: list[str]) -> list[tuple[int, int]]:
    """Split lines into (start, end) logical entries.

    A multi-line array or string belongs to the entry that opened it, so only
    an entry's first line can be a table header.
    """
    entries: list[tuple[int, int]] = []
    i = 0
    while i < len(lines):
        start = i
        ml_delim, depth = scan_line(lines[i], None, 0)
        i += 1
        while (ml_delim is not None or depth > 0) and i < len(lines):
            ml_delim, depth = scan_line(lines[i], ml_delim, depth)
            i += 1
        entries.append((start, i))
    return entries


def split_lines(text: str) -> tuple[list[str], str]:
    """Split config text into lines on "\\n" only; return (lines, newline style).

    ``str.splitlines`` also breaks on U+0085, U+2028, U+2029, \\v, \\f and
    friends, all of which TOML allows inside comments and strings; splitting
    there cuts a comment or string mid-line and rejoining with "\\n" turns its
    tail into a bare statement.  A trailing "\\r" is stripped from every line,
    and the style ("\\r\\n" if the first line break is CRLF, else "\\n") is
    returned so :func:`join_lines` can write the file back the way it was.
    Read the text with ``newline=""`` so the CRLFs are still there to detect.
    """
    if not text:
        return [], "\n"
    first = text.find("\n")
    newline = "\r\n" if first > 0 and text[first - 1] == "\r" else "\n"
    lines = text.split("\n")
    if lines[-1] == "":  # the text ended with a line break
        lines.pop()
    return [line[:-1] if line.endswith("\r") else line for line in lines], newline


def join_lines(lines: list[str], newline: str = "\n") -> str:
    """Inverse of :func:`split_lines`: every line, including the last, ends with `newline`."""
    return "".join(line + newline for line in lines)


def atomic_write_text(path: Path, text: str, mode: int, *, preserve_mode: bool = False) -> None:
    """Replace `path` with `text` through a uniquely named temp file.

    mkstemp gives every writer its own temp name (so concurrent writers never
    share a file) and creates it 0600; the final mode is set before the rename
    so a private file is never briefly readable.  A symlinked `path` is
    resolved first so the link survives and the real file is replaced.  With
    `preserve_mode` an existing file keeps its permissions; `mode` is then only
    used when the file is created.
    """
    path = Path(os.path.realpath(path))
    if preserve_mode:
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
        except OSError:
            pass
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
            os.fchmod(handle.fileno(), mode)
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def lock_dir() -> Path:
    """Where lock files live: ``~/.cache/agent-quota/locks``, the one place for every caller.

    ``$XDG_CACHE_HOME`` is deliberately ignored.  The lock only has to be the
    same file for every process that edits one config.toml, and those processes
    do not share an environment: the CLI runs in the user's shell, the settings
    server is spawned by GNOME Shell (prefs.js, which resolves the cache
    directory with GLib.get_user_cache_dir()) and the backend by the extension.
    If any of them saw another XDG_CACHE_HOME they would flock different files
    and exclude nothing.  The home directory is the one thing they agree on;
    it is also where providers/common.py keeps CACHE_DIR.
    """
    return Path.home() / ".cache" / "agent-quota" / "locks"


def _sidecar_lock_path(real: Path) -> Path:
    return real.with_name(f"{real.name}.lock")


def lock_path_for(path: Path) -> Path:
    """Lock file for `path`, kept out of its directory.

    The config directory is often a symlink into a dotfiles repository, where a
    stray ``<name>.lock`` would show up as untracked.  The lock therefore lives
    in the cache directory, named from a hash of the symlink-resolved path so
    every alias of one file shares one lock.  If that directory cannot be made
    private, falls back to a sidecar ``<name>.lock`` next to the real file.
    """
    real = Path(os.path.realpath(path))
    digest = hashlib.sha256(os.fsencode(real)).hexdigest()[:32]
    directory = lock_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        return _sidecar_lock_path(real)
    return directory / f"{digest}.lock"


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """Hold an exclusive advisory lock for `path`'s read-modify-write.

    The lock lives on a separate file (see :func:`lock_path_for`) rather than
    on `path` itself because atomic replacement swaps the inode a lock on
    `path` would be held on.  flock is per open file description, so this
    serialises separate processes and also separate calls in one process; do
    not nest it.  Nothing is created next to `path`, unless the cache directory
    is unusable.  Without fcntl (non-POSIX) this is a no-op.
    """
    if fcntl is None:  # pragma: no cover - non-POSIX hosts
        yield
        return
    lock_file = lock_path_for(path)
    try:
        descriptor = os.open(lock_file, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        # The cache directory exists but is not writable: use the sidecar.
        sidecar = _sidecar_lock_path(Path(os.path.realpath(path)))
        if lock_file == sidecar:
            raise
        descriptor = os.open(sidecar, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)  # closing releases the lock


class SecretFileUnreadable(OSError):
    """A credential file exists but could not be read, so it was left untouched."""


DEFAULT_SECRET_HEADER = "# agent-quota provider credentials\n"


def check_secret_value(value: str) -> None:
    """Raise ValueError unless `value` is one line in every line model.

    The credential file is parsed on "\\n" only by the server and the CLI
    (:func:`split_lines`) but the provider loaders once used ``str.splitlines``,
    which also breaks on U+0085, U+2028, U+2029, \\v, \\f and \\x1c-\\x1e.
    A value holding any of them is refused so it can never be cut in half.
    """
    if not isinstance(value, str):
        raise ValueError("credential value must be a string")
    if "\n" in value or "\r" in value:
        raise ValueError("credential value must be a single line")
    if value and value.splitlines() != [value]:
        raise ValueError("credential value must not contain line-break characters (e.g. U+2028, U+0085, form feed)")


# Longest display label (for example the Gemini plan and user) that setup and
# the settings page accept.
MAX_LABEL_LENGTH = 120


def check_label_value(value: str, max_length: int = MAX_LABEL_LENGTH) -> None:
    """Raise ValueError unless `value` is a short, printable, one-line label.

    `agent-quota setup` and the settings page use the same rules, so a label
    that one of them saved never blocks a save in the other.
    """
    check_secret_value(value)
    if len(value) > max_length:
        raise ValueError(f"longer than {max_length} characters")
    if not value.isprintable():
        raise ValueError("must be printable text")


def read_secret_lines(path: Path) -> list[str]:
    """Lines of a credential file, split on "\\n" only (CRLF tolerated).

    Raises OSError / UnicodeDecodeError like ``Path.read_text`` does.  This is
    the splitter the provider loaders share with the server and the CLI.
    """
    with open(path, encoding="utf-8", newline="") as handle:
        return split_lines(handle.read())[0]


def secret_assignment_key(line: str) -> str | None:
    """Key of a `KEY=value` credential line, None for comments, blanks and junk."""
    line = line.strip()
    if not line or line.startswith("#") or "=" not in line:
        return None
    return line.partition("=")[0].strip()


def find_secret_value(text: str, key: str) -> str | None:
    """Value of the last `key=` assignment in credential-file text (None if unset or empty).

    The last assignment wins, like the provider loaders.
    """
    lines, _ = split_lines(text)
    value: str | None = None
    for line in lines:
        if secret_assignment_key(line) == key:
            value = line.partition("=")[2].strip() or None
    return value


def load_secret_value(path: Path, key: str) -> str | None:
    """Saved value of `key` in a credential file; None when missing, unreadable or empty."""
    try:
        with open(path, encoding="utf-8", newline="") as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError):
        # Nothing usable saved.  save_secret_value is the one that refuses to
        # overwrite a file it cannot read.
        return None
    return find_secret_value(text, key)


def upsert_secret_value(text: str, key: str, value: str) -> str:
    """Return `text` with one canonical `key=value` line, keeping everything else.

    The key is replaced where its last assignment stands (duplicates are
    dropped, since the loaders let the last one win) or appended if absent.
    Other assignments, comments and the file's line endings are preserved.
    """
    lines, newline = split_lines(text)
    assignment = f"{key}={value.strip()}"
    kept: list[str] = []
    insert_at = -1
    for line in lines:
        if secret_assignment_key(line) == key:
            insert_at = len(kept)
        else:
            kept.append(line)
    if insert_at < 0:
        while kept and not kept[-1].strip():
            kept.pop()
        kept.append(assignment)
    else:
        kept.insert(insert_at, assignment)
    return join_lines(kept, newline)


def save_secret_values(path: Path, values: dict[str, str], header: str = DEFAULT_SECRET_HEADER) -> None:
    """Set several `KEY=value` lines in one locked, atomic read-modify-write.

    Same guarantees as :func:`save_secret_value`, but a file holding an account
    list is never left half updated: every value is validated first, and the
    file is replaced once with all assignments applied.
    """
    for value in values.values():
        check_secret_value(value)

    def edit(text: str) -> str:
        for key, value in values.items():
            text = upsert_secret_value(text, key, value)
        return text

    edit_secret_file(path, edit, header)


def edit_secret_file(
    path: Path, edit: Callable[[str], str], header: str = DEFAULT_SECRET_HEADER
) -> None:
    """Apply `edit` to a credential file under one lock, then replace it atomically.

    The callback receives the current text (or `header` for a missing file) and
    returns the new text, so a read-compute-write sequence cannot interleave
    with another process.  The result keeps mode 0600 and the file's CRLF
    endings.  A read failure raises :class:`SecretFileUnreadable` and leaves the
    file untouched; the callback's exception aborts before any write.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path):
        try:
            with open(path, encoding="utf-8", newline="") as handle:
                text = handle.read()
        except FileNotFoundError:
            text = header
        except (OSError, UnicodeDecodeError) as error:
            reason = getattr(error, "strerror", None) or str(error)
            raise SecretFileUnreadable(f"{path} could not be read, leaving it unchanged: {reason}") from error
        new_text = edit(text)
        if new_text == text:
            # No content change, but a hand-edited mode still gets tightened.
            try:
                if stat.S_IMODE(path.stat().st_mode) != 0o600:
                    os.chmod(path, 0o600)
            except OSError:
                # No content changed; a mode we cannot tighten is not a
                # reason to fail the save.
                pass
            return
        atomic_write_text(path, new_text, 0o600)


def save_secret_value(path: Path, key: str, value: str, header: str = DEFAULT_SECRET_HEADER) -> None:
    """Set one `KEY=value` in a provider credential file (the one writer CLI and server share).

    The read-modify-write runs under the advisory :func:`file_lock` and replaces
    the file atomically with mode 0600, resolving a symlinked path first.  The
    file is read with ``newline=""`` so CRLF endings survive.  Only a missing
    file starts from `header`; any other read failure raises
    :class:`SecretFileUnreadable` and leaves the file untouched.  A value
    spanning several lines raises ValueError.
    """
    save_secret_values(path, {key: value}, header)


# ===== owned-table writer =====


_TOML_ESCAPES = {
    '"': '\\"', "\\": "\\\\", "\b": "\\b", "\t": "\\t",
    "\n": "\\n", "\f": "\\f", "\r": "\\r",
}


def toml_string(value: str) -> str:
    """Render `value` as a TOML basic string.

    json.dumps is not usable here: it writes non-BMP characters as surrogate
    pair escapes, which TOML rejects as non-scalar values.  Non-ASCII text is
    emitted literally instead (the file is UTF-8).
    """
    out = ['"']
    for char in value:
        code = ord(char)
        if char in _TOML_ESCAPES:
            out.append(_TOML_ESCAPES[char])
        elif code < 0x20 or code == 0x7F:
            out.append(f"\\u{code:04X}")
        elif 0xD800 <= code <= 0xDFFF:
            raise ValueError("cannot represent a lone surrogate in TOML")
        else:
            out.append(char)
    out.append('"')
    return "".join(out)


def toml_value(value: object) -> str:
    """Render a scalar or a list of scalars as a TOML literal."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError(f"cannot represent {value!r} in TOML")
        return repr(value)
    if isinstance(value, str):
        return toml_string(value)
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(item) for item in value) + "]"
    raise ValueError(f"cannot represent {type(value).__name__} in TOML")


def _render_table_body(values: dict[str, object]) -> list[str]:
    return [f"{key} = {toml_value(values[key])}" for key in sorted(values)]


def _read_for_replace(path: Path) -> str:
    """Current text of `path`; invalid content is an error, never silence.

    A missing file comes back empty so a first write can create it.
    """
    try:
        with open(path, encoding="utf-8", newline="") as handle:
            return handle.read()
    except FileNotFoundError:
        return ""
    except OSError as error:
        reason = getattr(error, "strerror", None) or str(error)
        raise ValueError(f"{path} could not be read ({reason}), leaving it unchanged") from error
    except UnicodeDecodeError as error:
        raise ValueError(f"{path} is not valid UTF-8, leaving it unchanged: {error}") from error


def replace_named_tables(contents: str, tables: dict[str, dict[str, object]]) -> str:
    """Replace each named table wholesale, leaving every other byte alone.

    The writer owns whole tables only: the settings page owns `[display]`, the
    `[gnome]` mirror keeps its own key-level writer.  A named table that exists
    is rewritten with exactly the keys given (the whole table belongs to the
    caller); one that does not is appended at the end.  Comments, tables and
    root keys the caller does not name are preserved verbatim, as is the file's
    newline style.  A duplicate header of the same name and an array-of-tables
    header raise ValueError before anything is written; any other ambiguity
    (a root inline table or dotted keys of the same name, which would define
    the table twice) is caught by the re-parse in :func:`replace_tables`.
    """
    lines, newline = split_lines(contents)
    entries = logical_entries(lines)
    rendered: dict[str, list[str]] = {}
    for name, values in tables.items():
        if not name or name != name.strip() or any(ch in name for ch in "[]#.\"'"):
            raise ValueError(f"unsupported table name: {name!r}")
        rendered[name] = _render_table_body(values)

    out: list[str] = []
    seen: set[str] = set()
    skipping = False
    pending_blanks: list[list[str]] = []
    for first, last in entries:
        name, is_array = table_header(lines[first])
        if name is not None:
            # Blank lines between tables belong to no key; keep them as the
            # separator so the file stays readable after the replacement.
            out.extend(pending_blanks)
            pending_blanks = []
            skipping = False
            if name in rendered:
                if is_array:
                    raise ValueError(
                        f"config.toml defines [{name}] as an array of tables ([[{name}]]); "
                        f"convert it to a plain [{name}] table so it can be replaced"
                    )
                if name in seen:
                    raise ValueError(f"config.toml defines the table [{name}] twice")
                seen.add(name)
                # The header owns every entry until the next header: replace
                # the table body wholesale, comments and all.
                skipping = True
                out.append(lines[first])
                out.extend(rendered[name])
                continue
        elif skipping:
            if not any(line.strip() for line in lines[first:last]):
                pending_blanks.extend(lines[first:last])
            else:
                pending_blanks = []
            continue
        out.extend(lines[first:last])
    out.extend(pending_blanks)
    for name, body in rendered.items():
        if name not in seen:
            out.extend(([""] if out else []) + [f"[{name}]"] + body)
    result = join_lines(out, newline)
    if contents and not contents.endswith("\n"):
        result = result.removesuffix(newline)
    return result


def replace_tables(path: Path, tables: dict[str, dict[str, object]]) -> None:
    """Persist each named table of `path` atomically (the settings page's writer).

    The read-modify-write runs under the advisory :func:`file_lock` shared with
    the CLI and the `[gnome]` mirror, and the replacement is written only after
    the new text re-parses as valid TOML and carries exactly the requested
    values, so a reader never sees a half-written document and an ambiguous
    file (a root inline table or dotted keys of a managed name) is refused
    instead of corrupted.  The existing file is parsed before anything is
    derived from it, so a corrupt file is an error that leaves it untouched,
    never a rewrite that silently drops the tables the scanner misread.  The
    file is replaced atomically with its previous permissions; a missing file
    is created (mode 0644), because unlike the `[gnome]` mirror a `[display]`
    write must not be silently dropped when the user has not run
    `agent-quota setup` yet.
    """
    path = Path(path)
    with file_lock(path):
        contents = _read_for_replace(path)
        if contents.strip():
            try:
                tomllib.loads(contents)
            except tomllib.TOMLDecodeError as error:
                raise ValueError(
                    f"{path} is not valid TOML, leaving it unchanged: {error}"
                ) from error
        updated = replace_named_tables(contents, tables)
        try:
            parsed = tomllib.loads(updated)
        except tomllib.TOMLDecodeError as error:
            raise ValueError(f"refusing to write invalid TOML to {path}: {error}") from error
        for name, values in tables.items():
            section = parsed.get(name)
            if section != values:
                raise ValueError(
                    f"refusing to write {path}: the [{name}] table did not round-trip"
                )
        # A first write into a config directory that does not exist yet (the
        # user tuned thresholds before ever running `agent-quota setup`).
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, updated, 0o644, preserve_mode=True)
