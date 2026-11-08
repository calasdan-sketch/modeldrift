"""Escape untrusted text before it reaches a terminal.

Everything a model or an endpoint sends back is untrusted. Printed
raw, it can carry ANSI escape sequences (rewrite the screen, hide
or forge report lines, set the window title), carriage returns
(overwrite a line), and bidirectional / zero-width characters
(make a line read differently from what it contains). safe_text
turns every such character into a visible escape (\\x1b, \\u202e)
and leaves ordinary text, newlines, and tabs alone.
"""

from __future__ import annotations

import unicodedata

_BIDI_AND_INVISIBLE = {
    0x061C, 0x180E, 0x200B, 0x200C, 0x200D, 0x200E, 0x200F,
    0x2028, 0x2029, 0x202A, 0x202B, 0x202C, 0x202D, 0x202E,
    0x2060, 0x2061, 0x2062, 0x2063, 0x2064,
    0x2066, 0x2067, 0x2068, 0x2069, 0xFEFF,
}


# More invisible or layout-changing code points that the Unicode
# general category alone does not catch (fillers, combining grapheme
# joiner, Mongolian variation selectors, the unassigned slot inside
# the bidi-control block, the interlinear / object-replacement block).
_EXTRA_INVISIBLE = {0x034F, 0x115F, 0x1160, 0x2065, 0x3164, 0xFFA0}
_EXTRA_RANGES = ((0x180B, 0x180F), (0xFFF0, 0xFFFC))
# Categories escaped wholesale: control (Cc), format (Cf: soft hyphen,
# the deprecated 206A-206F controls, musical formatting, ...), lone
# surrogates (Cs; they make print() raise), private use (Co), and
# line / paragraph separators (Zl, Zp).
_BAD_CATEGORIES = {"Cc", "Cf", "Cs", "Co", "Zl", "Zp"}


def _bad(ch: str) -> bool:
    cp = ord(ch)
    if ch in "\n\t":
        return False
    if cp < 0x20 or cp == 0x7F or 0x80 <= cp <= 0x9F:
        return True
    if cp in _BIDI_AND_INVISIBLE or cp in _EXTRA_INVISIBLE:
        return True
    if any(lo <= cp <= hi for lo, hi in _EXTRA_RANGES):
        return True
    if 0xE0000 <= cp <= 0xE007F:  # tag characters (hidden text)
        return True
    return unicodedata.category(ch) in _BAD_CATEGORIES


def safe_text(text: object) -> str:
    """Return text with control / bidi / invisible characters escaped."""
    s = text if isinstance(text, str) else str(text)
    if all(not _bad(c) for c in s):
        return s
    out = []
    for ch in s:
        if _bad(ch):
            cp = ord(ch)
            out.append(f"\\x{cp:02x}" if cp < 0x100 else
                       f"\\u{cp:04x}" if cp < 0x10000 else f"\\U{cp:08x}")
        else:
            out.append(ch)
    return "".join(out)


def one_line(text: object) -> str:
    """safe_text, with newlines and tabs flattened to spaces: for
    text (endpoint error bodies) that must not be able to start a
    fake report line of its own."""
    return " ".join(safe_text(text).split())
