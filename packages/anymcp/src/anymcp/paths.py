"""File access limited to the folders given when the server starts."""

from __future__ import annotations

import os
from pathlib import Path


def _resolved(path: Path) -> Path:
    return path.resolve()


class PathRefused(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class Roots:
    def __init__(self, roots: tuple[str | Path, ...], *, allow_write: bool = False) -> None:
        self.roots = tuple(Path(root).expanduser().resolve(strict=True) for root in roots)
        for root in self.roots:
            if not root.is_dir():
                raise ValueError(f"root is not a folder: {root}")
        self.allow_write = bool(allow_write)

    def _inside(self, path: object) -> Path:
        if not isinstance(path, (str, os.PathLike)) or not str(path) or "\0" in str(path):
            raise PathRefused("BAD_PATH", "the path must be a non-empty string")
        if not self.roots:
            raise PathRefused("NO_ROOT", "file access is off; start the server with --root FOLDER")
        text = os.fspath(path)
        drive, tail = os.path.splitdrive(text)
        if os.name == "nt" and bool(drive) != tail.startswith(("/", "\\")):
            raise PathRefused("BAD_PATH", "'C:name' and '\\name' depend on the current drive or folder; give a full or relative path")
        last = (tail.replace("\\", "/") if os.name == "nt" else tail).rpartition("/")[2]
        if last in ("", "."):  # normpath would drop it and leave a file's name
            raise PathRefused("BAD_PATH", "the path names a folder, not a file")
        for root in self.roots:
            # Decide on the text first.  Touching an outside path is already an
            # access; on Windows a network path would contact its server.
            joined = Path(os.path.normpath(os.path.join(root, text)))
            if not joined.is_relative_to(root):
                continue
            if ".." in Path(text).parts:
                # After a link the system and the text disagree on what ".." is.
                raise PathRefused("BAD_PATH", "give the path without '..'")
            relative = joined.relative_to(root)
            if any(":" in part for part in relative.parts):
                raise PathRefused("BAD_PATH", "the path contains ':'")
            # Device names (NUL, COM1) and names whose end Windows drops.
            if os.name == "nt" and os.path.isreserved(str(relative)):
                raise PathRefused("BAD_PATH", "the path contains a name that Windows reserves")
            resolved = _resolved(joined)
            # Exact comparison: a Windows folder can be case-sensitive, and
            # Path.is_relative_to ignores case there.
            if resolved.parts[:len(root.parts)] == root.parts:
                return resolved
        raise PathRefused("OUTSIDE_ROOT", "the path is outside the folders this server may use")

    def resolve_read(self, path: object) -> Path:
        made = self._inside(path)
        if not made.is_file():
            raise PathRefused("NOT_FOUND", f"no such file: {path}")
        return made

    def resolve_write(self, path: object, overwrite: bool = False) -> Path:
        if not self.allow_write:
            raise PathRefused("WRITE_DISABLED", "writing files is off; start the server with --allow-write")
        made = self._inside(path)
        if not made.parent.is_dir():
            raise PathRefused("NOT_FOUND", f"the folder does not exist: {Path(os.fspath(path)).parent}")
        if made.exists() and (not made.is_file() or overwrite is not True):
            raise PathRefused("EXISTS", f"already exists: {path}")
        return made

    def context(self) -> dict[str, object]:
        return {"resolve_read": self.resolve_read, "resolve_write": self.resolve_write}
