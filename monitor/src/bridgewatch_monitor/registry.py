"""Load and validate the source registry (``monitor/sources.json``).

The registry lists every upstream repository the monitor watches and which
streams (commits on a path, or releases) to watch on each. Only the monitor
reads this file; nothing outside the monitor depends on its format. Its
*values* do travel, though: ``integration``, ``source_kind``, ``repository``
and ``path`` are copied into every change event.

Validation is deliberately strict. A typo such as ``"pth"`` instead of
``"path"`` would otherwise be silently ignored and the monitor would watch the
wrong thing, so unknown keys and malformed values are rejected up front with
an error message pointing at the exact entry.
"""

import json
import re
from pathlib import Path
from typing import Any, get_args

from bridgewatch_monitor.models import (
    DocumentFormat,
    DocumentRule,
    Ecosystem,
    Package,
    Source,
    SourceKind,
    Stream,
    StreamType,
)

# monitor/sources.json, found relative to this file:
# monitor/src/bridgewatch_monitor/registry.py -> parents[2] is monitor/.
DEFAULT_SOURCES_PATH = Path(__file__).resolve().parents[2] / "sources.json"

# Allowed values, taken from the Literal types in models.py so there is a
# single place to add a new stream type or source kind.
STREAM_TYPES = set(get_args(StreamType))
SOURCE_KINDS = set(get_args(SourceKind))
DOCUMENT_FORMATS = set(get_args(DocumentFormat))
ECOSYSTEMS = set(get_args(Ecosystem))

# GitHub owner/repository names: letters, digits, '-', '_' and '.'.
REPOSITORY_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

# Source ids appear in stream keys and file names, so keep them simple:
# lowercase letters, digits and hyphens, starting with a letter or digit.
SOURCE_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*$")

SOURCE_KEYS = {"id", "integration", "source_kind", "repository", "streams", "notes", "packages", "notify"}
STREAM_KEYS = {"type", "path", "notes", "documents", "tag_prefix"}
DOCUMENT_KEYS = {"folder", "files", "format"}
PACKAGE_KEYS = {"ecosystem", "name"}


class RegistryError(ValueError):
    """Raised when ``sources.json`` is missing, malformed, or inconsistent."""


def load_sources(path: Path = DEFAULT_SOURCES_PATH) -> list[Source]:
    """Read ``sources.json`` and return the validated sources, in file order.

    Args:
        path: Location of the registry file. Defaults to ``monitor/sources.json``.

    Raises:
        RegistryError: If the file cannot be read or parsed, or any entry is
            invalid. The message names the offending entry, e.g.
            ``sources[2].streams[0]: commits streams require a 'path'``.
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise RegistryError(f"Registry file not found: {path}") from None
    except json.JSONDecodeError as error:
        raise RegistryError(f"{path} is not valid JSON: {error}") from None

    if not isinstance(data, dict) or set(data) != {"sources"}:
        raise RegistryError('The registry must be an object with exactly one key, "sources"')
    if not isinstance(data["sources"], list) or not data["sources"]:
        raise RegistryError('"sources" must be a non-empty list')

    sources = [_parse_source(entry, f"sources[{i}]") for i, entry in enumerate(data["sources"])]

    # Ids must be unique: they prefix every stream key, so a duplicate would
    # make two sources share (and overwrite) the same saved state.
    seen_ids: set[str] = set()
    for source in sources:
        if source.id in seen_ids:
            raise RegistryError(f"Duplicate source id: {source.id!r}")
        seen_ids.add(source.id)

    return sources


def _parse_source(entry: Any, where: str) -> Source:
    """Validate one source entry and convert it to a ``Source``.

    ``where`` is the entry's position (e.g. ``"sources[1]"``), used to make
    error messages point at the exact place in the file.
    """
    if not isinstance(entry, dict):
        raise RegistryError(f"{where}: each source must be an object")
    _reject_unknown_keys(entry, SOURCE_KEYS, where)

    source_id = _required_string(entry, "id", where)
    if not SOURCE_ID_PATTERN.match(source_id):
        raise RegistryError(
            f"{where}: id {source_id!r} must use lowercase letters, digits and hyphens"
        )

    repository = _required_string(entry, "repository", where)
    if not REPOSITORY_PATTERN.match(repository):
        raise RegistryError(f"{where}: repository {repository!r} must look like 'owner/name'")

    source_kind = _required_string(entry, "source_kind", where)
    if source_kind not in SOURCE_KINDS:
        raise RegistryError(
            f"{where}: source_kind {source_kind!r} must be one of {sorted(SOURCE_KINDS)}"
        )

    raw_streams = entry.get("streams")
    if not isinstance(raw_streams, list) or not raw_streams:
        raise RegistryError(f"{where}: 'streams' must be a non-empty list")
    streams = tuple(
        _parse_stream(raw, f"{where}.streams[{i}]") for i, raw in enumerate(raw_streams)
    )

    source = Source(
        id=source_id,
        integration=_required_string(entry, "integration", where),
        source_kind=source_kind,
        repository=repository,
        streams=streams,
        notes=_optional_string(entry, "notes", where),
        packages=_parse_packages(entry.get("packages"), streams, f"{where}.packages"),
        notify=_optional_bool(entry, "notify", where, default=True),
    )

    # Two identical streams on one source would share a stream key, and so
    # share saved state; that is always a copy-paste mistake.
    keys = [source.stream_key(stream) for stream in streams]
    duplicates = sorted({key for key in keys if keys.count(key) > 1})
    if duplicates:
        raise RegistryError(f"{where}: duplicate streams {duplicates}")

    return source


def _parse_stream(entry: Any, where: str) -> Stream:
    """Validate one stream entry and convert it to a ``Stream``."""
    if not isinstance(entry, dict):
        raise RegistryError(f"{where}: each stream must be an object")
    _reject_unknown_keys(entry, STREAM_KEYS, where)

    stream_type = _required_string(entry, "type", where)
    if stream_type not in STREAM_TYPES:
        raise RegistryError(f"{where}: type {stream_type!r} must be one of {sorted(STREAM_TYPES)}")

    path = _optional_string(entry, "path", where)
    if stream_type == "commits":
        # Without a path we would watch every commit in the repository,
        # including README edits and CI changes, which is never what we want.
        if path is None:
            raise RegistryError(f"{where}: commits streams require a 'path'")
        # GitHub paths are relative to the repository root, with no leading
        # or trailing slash; normalising here keeps stream keys consistent.
        if path != path.strip("/") or "//" in path:
            raise RegistryError(
                f"{where}: path {path!r} must not start or end with '/' or contain '//'"
            )
    elif path is not None:
        # Releases belong to the whole repository and cannot be filtered by path.
        raise RegistryError(f"{where}: releases streams must not have a 'path'")

    # A tag prefix filters releases by tag, so it means nothing for commits.
    tag_prefix = _optional_string(entry, "tag_prefix", where)
    if tag_prefix is not None and stream_type != "releases":
        raise RegistryError(f"{where}: 'tag_prefix' is only allowed on releases streams")

    documents = _parse_documents(entry.get("documents"), stream_type, path, f"{where}.documents")
    return Stream(
        type=stream_type,
        path=path,
        notes=_optional_string(entry, "notes", where),
        documents=documents,
        tag_prefix=tag_prefix,
    )


def _parse_documents(raw: Any, stream_type: str, path: str | None, where: str) -> tuple[DocumentRule, ...]:
    """Validate a stream's optional ``documents`` list (which files ``manifest`` collects).

    Each rule is ``{"folder": ..., "files": [...], "format": ...}``. For a
    commits stream every document must lie inside the watched ``path``:
    the stream only notices commits touching that path, so a file outside
    it could change without ``manifest`` ever looking.
    """
    if raw is None:
        return ()
    if not isinstance(raw, list) or not raw:
        raise RegistryError(f"{where}: must be a non-empty list if given")

    rules = []
    for i, entry in enumerate(raw):
        here = f"{where}[{i}]"
        if not isinstance(entry, dict):
            raise RegistryError(f"{here}: each document rule must be an object")
        _reject_unknown_keys(entry, DOCUMENT_KEYS, here)

        # "" (the repository's top folder) is allowed, so not _required_string.
        folder = entry.get("folder")
        if not isinstance(folder, str) or folder != folder.strip("/") or "//" in folder:
            raise RegistryError(f"{here}: 'folder' must be a string without leading/trailing '/' (\"\" for the top folder)")

        files = entry.get("files")
        if (
            not isinstance(files, list)
            or not files
            or not all(isinstance(name, str) and name.strip() and "/" not in name for name in files)
        ):
            raise RegistryError(f"{here}: 'files' must be a non-empty list of file names (no '/'; wildcards like *.json allowed)")

        fmt = _required_string(entry, "format", here)
        if fmt not in DOCUMENT_FORMATS:
            raise RegistryError(f"{here}: format {fmt!r} must be one of {sorted(DOCUMENT_FORMATS)}")

        if stream_type == "commits":
            assert path is not None  # checked by _parse_stream
            for name in files:
                full = f"{folder}/{name}" if folder else name
                # Exactly the watched file, or anything under the watched folder.
                # (A wildcard naming the watched file, like latest/*.json for
                # latest/openapi.spec3.json, is rejected: it would also match
                # files the stream doesn't watch.)
                if not (full == path or full.startswith(path + "/")):
                    raise RegistryError(f"{here}: {full!r} is outside the watched path {path!r}")

        rules.append(DocumentRule(folder=folder, files=tuple(files), format=fmt))
    return tuple(rules)


def _parse_packages(raw: Any, streams: tuple[Stream, ...], where: str) -> tuple[Package, ...]:
    """Validate a source's optional ``packages`` list.

    Each item is ``{"ecosystem": "pypi", "name": "openai"}``. Package versions
    come from release tags, so a source with packages needs a releases
    stream; declaring one on a commits-only source would never yield a
    version.
    """
    if raw is None:
        return ()
    if not isinstance(raw, list) or not raw:
        raise RegistryError(f"{where}: must be a non-empty list if given")
    if not any(stream.type == "releases" for stream in streams):
        raise RegistryError(f"{where}: packages need a releases stream (versions come from release tags)")

    packages = []
    for i, entry in enumerate(raw):
        here = f"{where}[{i}]"
        if not isinstance(entry, dict):
            raise RegistryError(f"{here}: each package must be an object")
        _reject_unknown_keys(entry, PACKAGE_KEYS, here)
        ecosystem = _required_string(entry, "ecosystem", here)
        if ecosystem not in ECOSYSTEMS:
            raise RegistryError(f"{here}: ecosystem {ecosystem!r} must be one of {sorted(ECOSYSTEMS)}")
        name = _required_string(entry, "name", here).strip()
        if ecosystem == "pypi":
            # PyPI treats Foo_Bar, foo.bar and foo-bar as one project.
            name = re.sub(r"[-_.]+", "-", name).lower()
        packages.append(Package(ecosystem=ecosystem, name=name))
    if len(set(packages)) != len(packages):
        raise RegistryError(f"{where}: duplicate packages")
    return tuple(packages)


def _reject_unknown_keys(entry: dict, allowed: set[str], where: str) -> None:
    """Fail on keys we don't recognise, which are almost always typos."""
    unknown = sorted(set(entry) - allowed)
    if unknown:
        raise RegistryError(f"{where}: unknown keys {unknown}; allowed keys are {sorted(allowed)}")


def _required_string(entry: dict, key: str, where: str) -> str:
    """Return ``entry[key]``, which must be a non-empty string."""
    value = entry.get(key)
    if not isinstance(value, str) or not value.strip():
        raise RegistryError(f"{where}: {key!r} is required and must be a non-empty string")
    return value


def _optional_bool(entry: dict, key: str, where: str, *, default: bool) -> bool:
    """Return ``entry[key]`` if present (must then be ``true`` or ``false``), else ``default``."""
    if key not in entry:
        return default
    value = entry[key]
    if not isinstance(value, bool):
        raise RegistryError(f"{where}: {key!r} must be true or false if given")
    return value


def _optional_string(entry: dict, key: str, where: str) -> str | None:
    """Return ``entry[key]`` if present (must then be a non-empty string), else ``None``."""
    if key not in entry:
        return None
    value = entry[key]
    if not isinstance(value, str) or not value.strip():
        raise RegistryError(f"{where}: {key!r} must be a non-empty string if given")
    return value
