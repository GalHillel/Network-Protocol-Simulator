"""The only code that turns a name from the network into a path on disk."""

from __future__ import annotations

import os
import secrets
from pathlib import Path
from typing import BinaryIO

MAX_NAME = 255
# "/" and "\" would leave the folder, ":" is a drive or an NTFS stream.
_FORBIDDEN = set('/\\:*?"<>|')
_DEVICES = {"con", "prn", "aux", "nul"} | {f"{d}{n}" for d in ("com", "lpt") for n in range(1, 10)}


class NameRefused(ValueError):
    """The name cannot be a plain file inside the shared folder."""


def check_name(name: str) -> str:
    if not name or len(name.encode("utf-8", "surrogatepass")) > MAX_NAME:
        raise NameRefused("the file name is empty or too long")
    if name in (".", "..") or name != name.strip() or name.endswith("."):
        raise NameRefused("the file name is not a plain name")
    if any(char in _FORBIDDEN or ord(char) < 32 or 0xD800 <= ord(char) < 0xE000 for char in name):
        raise NameRefused("the file name has a character that is not allowed")
    if name.split(".", maxsplit=1)[0].lower() in _DEVICES:
        raise NameRefused("the file name is reserved by the system")
    return name


def shared_file(root: Path, name: str) -> Path:
    """The regular file ``name`` directly inside ``root``.

    Raises NameRefused for a name that could lead elsewhere, also through a
    symbolic link, and FileNotFoundError if there is no such file.
    """
    root = root.resolve()
    path = (root / check_name(name)).resolve()
    if path.parent != root:
        raise NameRefused("the file is outside the shared folder")
    if not path.is_file():
        raise FileNotFoundError(name)
    return path


class Download:
    """A file that appears under its name only once it is complete and verified."""

    def __init__(self, folder: Path, name: str, *, replace: bool = False) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder.resolve() / check_name(name)
        self._replace = replace
        if self.path.exists() and not replace:
            raise FileExistsError(f"{self.path} already exists")
        self._part = self.path.with_name(f".{secrets.token_hex(6)}.part")
        self._file: BinaryIO | None = open(self._part, "xb")

    def write(self, data: bytes) -> None:
        assert self._file is not None
        self._file.write(data)

    def commit(self) -> Path:
        assert self._file is not None
        self._file.close()
        self._file = None
        if self._replace:
            os.replace(self._part, self.path)
        else:
            # A hard link fails if the name was taken meanwhile; a rename may not.
            try:
                os.link(self._part, self.path)
            except FileExistsError:
                raise
            except OSError:  # no hard links on this file system
                os.rename(self._part, self.path)
            else:
                os.unlink(self._part)
        return self.path

    def discard(self) -> None:
        """Remove the partial file. Does nothing after ``commit``."""
        if self._file is not None:
            self._file.close()
            self._file = None
        self._part.unlink(missing_ok=True)

    def __enter__(self) -> Download:
        return self

    def __exit__(self, *_: object) -> None:
        self.discard()
