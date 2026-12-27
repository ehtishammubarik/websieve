"""Fenced-code-block scanner shared by normalization and chunking.

Both stages must agree on what counts as a fence, otherwise chunking can
protect a block whose indentation normalization already destroyed.
"""

from __future__ import annotations

import re

_FENCE_OPEN = re.compile(r"^[ \t]*(`{3,}|~{3,})")


def fence_marker(line: str) -> str | None:
    """Return the marker character when ``line`` opens a fenced code block."""
    match = _FENCE_OPEN.match(line)
    return match.group(1)[0] if match else None


def fence_closes(line: str, marker: str) -> bool:
    """Whether ``line`` closes a fence opened with ``marker``."""
    return bool(re.match(rf"^[ \t]*{re.escape(marker)}{{3,}}[ \t]*$", line))


def protected_lines(lines: list[str]) -> list[bool]:
    """Mark lines inside complete fenced blocks; unterminated fences are prose.

    An unclosed opening fence must not shield the rest of the document from
    normalization, so a fence is only protected when a matching closer exists.
    """
    flags = [False] * len(lines)
    index = 0
    while index < len(lines):
        marker = fence_marker(lines[index])
        if marker is None:
            index += 1
            continue
        close = index + 1
        while close < len(lines) and not fence_closes(lines[close], marker):
            close += 1
        if close < len(lines):
            for i in range(index, close + 1):
                flags[i] = True
            index = close + 1
        else:
            index += 1
    return flags
