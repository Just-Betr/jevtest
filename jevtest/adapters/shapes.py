"""What people write: their files read as text, and the shapes parsed YAML and JSON come in, as type guards.

``isinstance(value, dict)`` says nothing about what's inside; these say what a parser can actually produce, so
the checker follows every value from the parser to where it becomes a domain type.
"""

from __future__ import annotations

import errno
import os
import stat
import threading
from pathlib import Path
from typing import TypeGuard

from jevtest.domain.failures import JevtestError

USER_TEXT = "utf-8-sig"
"""How files people write are read (test files, `.env`, lockfiles): UTF-8 whatever the machine's locale, and a
byte-order mark (which Windows Notepad adds) is not part of the first line."""


def read_user_text(path: Path, error: type[JevtestError], shown: str, fix: str) -> str:
    """A file a person wrote, as text (see `USER_TEXT`).

    Raises:
        error: It isn't UTF-8: the message names it as `shown` and says to `fix`.
        OSError: It can't be read.
    """
    try:
        return path.read_text(encoding=USER_TEXT)
    except UnicodeDecodeError:
        raise error(f"{shown} isn't UTF-8 text: {fix}") from None


def replace_text(path: Path, text: str) -> None:
    """Write the file in one step: a run stopped partway leaves it as it was, never half written.

    A file there keeps its access, and a read-only one is refused, as writing into it would be.

    Raises:
        OSError: It can't be written.
    """
    final = path.resolve()  # a link stays a link
    mode = None
    if final.exists():
        if not os.access(final, os.W_OK):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(final))
        mode = stat.S_IMODE(final.stat().st_mode)
    part = final.with_name(f"{final.name}.{os.getpid()}.{threading.get_ident()}.part")
    try:
        part.write_text(text, encoding="utf-8")
        if mode is not None:
            part.chmod(mode)
        part.replace(final)
    except BaseException:
        part.unlink(missing_ok=True)
        raise


def is_mapping(value: object) -> TypeGuard[dict[object, object]]:
    """A YAML mapping: its keys can be any scalar YAML reads (text, numbers, true/false, dates)."""
    return isinstance(value, dict)


def is_json_object(value: object) -> TypeGuard[dict[str, object]]:
    """A JSON object (or plist dictionary): its keys are always text."""
    return isinstance(value, dict)


def is_list(value: object) -> TypeGuard[list[object]]:
    """A YAML sequence, JSON array or plist array."""
    return isinstance(value, list)


def objects_by_key(value: object) -> dict[str, dict[str, object]] | None:
    """A JSON object whose every value is an object (e.g. answers by question id), or None if it isn't one."""
    if not is_json_object(value):
        return None
    found: dict[str, dict[str, object]] = {}
    for key, item in value.items():
        if not is_json_object(item):
            return None
        found[key] = item
    return found
