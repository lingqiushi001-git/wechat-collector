from __future__ import annotations

import re

# Scan block fences first so an unmatched inline backtick cannot hide a fence.
_FENCE = re.compile(
    r"^[ \t]{0,3}(?:(?P<backtick>`{3,})[^`\n]*|(?P<tilde>~{3,})[^\n]*)\n"
    r"[\s\S]*?(?:^[ \t]{0,3}(?(backtick)(?P=backtick)`*|(?P=tilde)~*)[ \t]*(?=\n|$)|\Z)",
    re.MULTILINE,
)
_INLINE_IMAGE = re.compile(
    r"(?<!`)(?P<ticks>`+)(?!`)[\s\S]*?(?<!`)(?P=ticks)(?!`)"
    r"|(?<!\\)!\[(?:\\[^\n]|[^\]\\\n])*\]\([ \t]*(?:\n[ \t]*)?"
    r"(?:<(?P<angle>[^<>\n]+)>|(?P<bare>(?:[^\s<>()\\]|\([^()\s]*\))+))"
    r"""(?:[ \t]+(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\)))?[ \t]*\)""",
)


def _inline_images(body: str, start: int, end: int):
    for match in _INLINE_IMAGE.finditer(body, start, end):
        group = "angle" if match["angle"] is not None else "bare"
        if match[group] is not None:
            yield match.span(group), match[group]


def archived_images(body: str):
    """Yield each image destination's span and text in document order."""
    start = 0
    for fence in _FENCE.finditer(body):
        yield from _inline_images(body, start, fence.start())
        start = fence.end()
    yield from _inline_images(body, start, len(body))
