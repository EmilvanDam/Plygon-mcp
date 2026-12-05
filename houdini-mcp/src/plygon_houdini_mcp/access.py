"""Read-only switch for the MCP server process.

PLYGON_READ_ONLY=1 or the --read-only flag blocks write tools.
The flag is removed from argv before FastMCP parses arguments.
"""

from __future__ import annotations

import os
import sys

_TRUTHY = {"1", "true", "yes", "on"}
_flag = False


class ReadOnlyError(RuntimeError):
    """Raised when a write tool is called while read-only mode is on."""


def read_only_enabled() -> bool:
    if _flag:
        return True
    return os.environ.get("PLYGON_READ_ONLY", "").strip().lower() in _TRUTHY


def set_read_only(enabled: bool) -> None:
    global _flag
    _flag = bool(enabled)


def consume_read_only_arg(argv: list[str] | None = None) -> bool:
    """Drop --read-only from argv. Return True when the flag was present."""
    args = sys.argv if argv is None else argv
    found = False
    kept: list[str] = []
    for item in args:
        if item == "--read-only":
            found = True
            continue
        kept.append(item)
    if argv is None:
        sys.argv[:] = kept
    else:
        argv[:] = kept
    if found:
        set_read_only(True)
    return found
