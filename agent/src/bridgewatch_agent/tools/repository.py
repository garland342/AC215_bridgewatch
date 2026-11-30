"""Bounded, read-only tools for inspecting a designated repository."""

from __future__ import annotations

import codecs
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

IGNORED_DIRECTORIES = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "build",
        "dist",
    }
)
SENSITIVE_NAMES = frozenset(
    {
        "credentials",
        "credentials.json",
        "service-account.json",
        "id_rsa",
        "id_ed25519",
        "private.key",
    }
)
SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks")
MAX_FILES = 500
MAX_READ_BYTES = 64_000
MAX_SEARCH_MATCHES = 200
MAX_SEARCH_FILE_BYTES = 128_000
MAX_SNIPPET_CHARS = 240
BINARY_SAMPLE_BYTES = 4096


def create_repository_tools(workspace_root: Path) -> tuple[Callable[..., Any], ...]:
    """Create ADK-compatible tools bound to one repository root.

    The root is captured by the factory and is never supplied by the model.
    All model-facing paths are relative to this root.
    """

    root = _validate_root(workspace_root)

    def list_files(relative_path: str = "", max_files: int = 200) -> dict[str, Any]:
        """List non-sensitive repository files beneath a relative directory.

        Paths are relative to the configured repository. Generated directories,
        symlinks, binary-looking files, and sensitive files are excluded.
        Results are capped and include a `truncated` flag when necessary.
        """

        if max_files < 1:
            return _error("max_files must be at least 1")
        try:
            start = _resolve_path(root, relative_path, must_be_directory=True)
        except ValueError as error:
            return _error(str(error))

        limit = min(max_files, MAX_FILES)
        files: list[str] = []
        iterator = _iter_files(root, start)
        for path in iterator:
            files.append(path.relative_to(root).as_posix())
            if len(files) >= limit:
                break
        truncated = len(files) >= limit and next(iterator, None) is not None
        return {
            "files": files,
            "count": len(files),
            "truncated": truncated,
            "max_files": limit,
        }

    def read_file(path: str, max_bytes: int = 32_000) -> dict[str, Any]:
        """Read a bounded UTF-8 text file using a repository-relative path.

        Each line of `content` starts with its line number and a tab, like
        `cat -n`. Cite those numbers (path:line) rather than counting lines.
        Binary files, sensitive files, symlinks, invalid UTF-8, and paths outside
        the configured repository are rejected. The byte limit is applied without
        splitting a UTF-8 character, and `truncated` reports omitted content.
        """

        if max_bytes < 1:
            return _error("max_bytes must be at least 1")
        limit = min(max_bytes, MAX_READ_BYTES)
        try:
            file_path = _resolve_path(root, path, must_be_file=True)
        except ValueError as error:
            return _error(str(error))
        if _is_sensitive(file_path, root):
            return _error("sensitive files cannot be inspected")

        text, truncated, error = _read_utf8_prefix(file_path, limit)
        if error:
            return _error(error)
        return {
            "path": file_path.relative_to(root).as_posix(),
            # Numbered so the model cites exact lines instead of counting them,
            # which drifted by a few lines in real reports.
            "content": _number_lines(text),
            "lines": len(text.splitlines()),
            "bytes": len(text.encode("utf-8")),
            "truncated": truncated,
            "max_bytes": limit,
        }

    def search_code(
        query: str, relative_path: str = "", max_matches: int = 100
    ) -> dict[str, Any]:
        """Search UTF-8 source files for a case-insensitive literal query.

        Search is restricted to the configured repository and skips generated,
        binary, symlink, and sensitive files. Each result includes a relative
        path, line number, and bounded line snippet.
        """

        if not query.strip():
            return _error("query must not be empty")
        if max_matches < 1:
            return _error("max_matches must be at least 1")
        try:
            start = _resolve_path(root, relative_path, must_be_directory=True)
        except ValueError as error:
            return _error(str(error))

        limit = min(max_matches, MAX_SEARCH_MATCHES)
        needle = query.casefold()
        matches: list[dict[str, Any]] = []
        scanned_files = 0
        search_truncated = False
        for file_path in _iter_files(root, start):
            scanned_files += 1
            if _is_sensitive(file_path, root):
                continue
            with file_path.open("rb") as handle:
                raw = handle.read(MAX_SEARCH_FILE_BYTES + 1)
            if b"\x00" in raw[: MAX_SEARCH_FILE_BYTES + 1]:
                continue
            try:
                text = raw[: MAX_SEARCH_FILE_BYTES + 1].decode("utf-8")
            except UnicodeDecodeError:
                continue
            if len(raw) > MAX_SEARCH_FILE_BYTES:
                search_truncated = True
            for line_number, line in enumerate(text.splitlines(), start=1):
                if needle not in line.casefold():
                    continue
                matches.append(
                    {
                        "path": file_path.relative_to(root).as_posix(),
                        "line": line_number,
                        "snippet": line[:MAX_SNIPPET_CHARS],
                    }
                )
                if len(matches) >= limit:
                    return {
                        "query": query,
                        "matches": matches,
                        "count": len(matches),
                        "scanned_files": scanned_files,
                        "truncated": True,
                        "max_matches": limit,
                    }
        return {
            "query": query,
            "matches": matches,
            "count": len(matches),
            "scanned_files": scanned_files,
            "truncated": search_truncated,
            "max_matches": limit,
        }

    return list_files, read_file, search_code


def _validate_root(workspace_root: Path) -> Path:
    root = Path(workspace_root).expanduser()
    if root.is_symlink():
        raise ValueError("workspace root must not be a symlink")
    try:
        root = root.resolve(strict=True)
    except FileNotFoundError as error:
        raise ValueError("workspace root does not exist") from error
    if not root.is_dir():
        raise ValueError("workspace root must be a directory")
    return root


def _resolve_path(
    root: Path, relative_path: str, *, must_be_file: bool = False, must_be_directory: bool = False
) -> Path:
    candidate = Path(relative_path or ".")
    if candidate.is_absolute():
        raise ValueError("path must be relative to the workspace root")
    path = root / candidate
    if any(parent.is_symlink() for parent in (path, *path.parents) if parent != root):
        raise ValueError("symlinks cannot be inspected")
    resolved = path.resolve(strict=False)
    try:
        resolved.relative_to(root)
    except ValueError as error:
        raise ValueError("path escapes the workspace root") from error
    if not resolved.exists():
        raise ValueError("path does not exist")
    relative_parts = resolved.relative_to(root).parts
    if any(part in IGNORED_DIRECTORIES for part in relative_parts):
        raise ValueError("ignored directories cannot be inspected")
    if any(part in SENSITIVE_NAMES or part.lower().startswith(".env") for part in relative_parts):
        raise ValueError("sensitive files cannot be inspected")
    if must_be_file and not resolved.is_file():
        raise ValueError("path is not a file")
    if must_be_directory and not resolved.is_dir():
        raise ValueError("path is not a directory")
    return resolved


def _iter_files(root: Path, start: Path) -> Iterator[Path]:
    for current, directories, filenames in os.walk(start, topdown=True, followlinks=False):
        current_path = Path(current)
        directories[:] = sorted(
            name
            for name in directories
            if name not in IGNORED_DIRECTORIES
            and not (current_path / name).is_symlink()
            and not _is_sensitive(current_path / name, root)
        )
        for name in sorted(filenames):
            path = current_path / name
            if path.is_symlink() or not path.is_file():
                continue
            if _is_sensitive(path, root):
                continue
            if _looks_binary(path):
                continue
            yield path


def _is_sensitive(path: Path, root: Path) -> bool:
    relative_parts = path.relative_to(root).parts
    for part in relative_parts:
        lower = part.lower()
        if lower in SENSITIVE_NAMES or lower.startswith(".env"):
            return True
    lower_name = path.name.lower()
    return lower_name.endswith(SENSITIVE_SUFFIXES)


def _looks_binary(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            sample = handle.read(BINARY_SAMPLE_BYTES)
    except OSError:
        return True
    if b"\x00" in sample:
        return True
    try:
        sample.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


def _read_utf8_prefix(path: Path, limit: int) -> tuple[str, bool, str | None]:
    """Read at most ``limit + 1`` bytes without splitting a UTF-8 character."""

    try:
        with path.open("rb") as handle:
            raw = handle.read(limit + 1)
    except OSError as error:
        return "", False, f"could not read file: {error}"
    if b"\x00" in raw:
        return "", False, "binary files cannot be inspected"

    truncated = len(raw) > limit
    prefix = raw[:limit]
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    try:
        text = decoder.decode(prefix, final=not truncated)
    except UnicodeDecodeError:
        return "", truncated, "file is not valid UTF-8 text"
    return text, truncated, None


def _number_lines(text: str) -> str:
    """Prefix each line with its 1-based number and a tab, as ``cat -n`` does."""

    return "".join(f"{number:>6}\t{line}" for number, line in enumerate(text.splitlines(keepends=True), 1))


def _utf8_prefix(text: str, limit: int) -> str:
    """Return the longest character prefix whose UTF-8 encoding fits limit."""

    encoded_length = 0
    end = 0
    for index, character in enumerate(text):
        character_length = len(character.encode("utf-8"))
        if encoded_length + character_length > limit:
            break
        encoded_length += character_length
        end = index + 1
    return text[:end]


def _error(message: str) -> dict[str, Any]:
    return {"error": message}
