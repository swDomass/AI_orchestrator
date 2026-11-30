"""Translate Windows queue paths to their configured POSIX locations."""

import re
from pathlib import PureWindowsPath


def parse_path_map(raw: str | None) -> tuple[tuple[str, str], ...]:
    """Read semicolon-separated source=destination pairs in longest-first order."""
    pairs = []
    for entry in (raw or "").split(";"):
        source, separator, destination = entry.partition("=")
        source, destination = source.strip(), destination.strip()
        if separator and source and destination:
            pairs.append((source, destination))
    return tuple(sorted(pairs, key=lambda pair: len(pair[0].rstrip("\\/")), reverse=True))


def is_windows_absolute(path: str) -> bool:
    """Recognize drive and UNC paths that POSIX would treat as relative."""
    return not path.startswith("/") and PureWindowsPath(path).is_absolute()


def _normalize_posix(path: str) -> str:
    return re.sub(r"/+", "/", path.replace("\\", "/")).rstrip("/") or "/"


def _is_in_destination(path: str, destination: str) -> bool:
    root = _normalize_posix(destination)
    return path == root or path.startswith(root.rstrip("/") + "/")


def localize(path: str, mapping: tuple[tuple[str, str], ...], *, posix: bool) -> str:
    """Apply a parsed mapping, keeping paths that are already in a POSIX destination."""
    if not mapping or not posix:
        return path

    candidate = path.replace("\\", "/")
    if path.startswith("/"):
        msys_drive = re.match(r"^/([a-zA-Z])/", path)
        # /d/... can also be a configured Linux destination. Keep it idempotent.
        if not msys_drive or any(_is_in_destination(path, dest) for _, dest in mapping):
            return path
        candidate = f"{msys_drive[1]}:{candidate[2:]}"

    for source, destination in mapping:
        prefix = source.replace("\\", "/").rstrip("/")
        rest = candidate[len(prefix) :]
        if candidate[: len(prefix)].casefold() == prefix.casefold() and (
            not rest or rest.startswith("/")
        ):
            return _normalize_posix(destination + rest)
    return path
