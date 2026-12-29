"""An agent's terminal output as styled lines, the one shape both front ends draw.

A line is a list of spans. A span is `{"t": text}` plus only the styles it has: `fg` and `bg`
as xterm-256 palette indexes, and `b`, `d`, `i`, `u`, `r` set to 1 for bold, dim, italic,
underline and reverse. Kept this small because a long session sends thousands of them.
"""

from __future__ import annotations

import re

Span = dict
Line = list[Span]

#: CSI sequences (colours, cursor moves) and OSC sequences (hyperlinks, titles).
_ESCAPE = re.compile(r"\x1b\[([0-9;:?]*)([@-~])|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")

_FLAGS = {1: "b", 2: "d", 3: "i", 4: "u", 7: "r"}
_UNFLAGS = {22: ("b", "d"), 23: ("i",), 24: ("u",), 27: ("r",)}


def nearest_256(r: int, g: int, b: int) -> int:
    """The closest entry in the xterm 6x6x6 colour cube."""
    levels = (0, 95, 135, 175, 215, 255)

    def step(v: int) -> int:
        return min(range(6), key=lambda i: abs(levels[i] - v))

    return 16 + 36 * step(r) + 6 * step(g) + step(b)


def _apply_sgr(params: str, style: dict) -> None:
    codes = [int(c) if c.isdigit() else 0 for c in params.replace(":", ";").split(";")] if params else [0]
    i = 0
    while i < len(codes):
        code = codes[i]
        if code == 0:
            style.clear()
        elif code in _FLAGS:
            style[_FLAGS[code]] = 1
        elif code in _UNFLAGS:
            for key in _UNFLAGS[code]:
                style.pop(key, None)
        elif code in (38, 48):
            key = "fg" if code == 38 else "bg"
            if codes[i + 1 : i + 2] == [5] and i + 2 < len(codes):
                style[key] = codes[i + 2]
                i += 2
            elif codes[i + 1 : i + 2] == [2] and i + 4 < len(codes):
                style[key] = nearest_256(*codes[i + 2 : i + 5])
                i += 4
        elif code in (39, 49):
            style.pop("fg" if code == 39 else "bg", None)
        elif 30 <= code <= 37 or 90 <= code <= 97:
            style["fg"] = code - 30 if code < 90 else code - 82
        elif 40 <= code <= 47 or 100 <= code <= 107:
            style["bg"] = code - 40 if code < 100 else code - 92
        i += 1


def _push(line: Line, text: str, style: dict) -> None:
    if not text:
        return
    if line and {k: v for k, v in line[-1].items() if k != "t"} == style:
        line[-1]["t"] += text
    else:
        line.append({"t": text, **style})


def _rstrip(line: Line) -> Line:
    while line:
        line[-1]["t"] = line[-1]["t"].rstrip()
        if line[-1]["t"]:
            break
        line.pop()
    return line


def parse_ansi(text: str) -> list[Line]:
    """Terminal output with SGR colour codes as styled lines. Every other escape is dropped."""
    lines: list[Line] = []
    style: dict = {}
    for raw in text.split("\n"):
        line: Line = []
        at = 0
        for match in _ESCAPE.finditer(raw):
            _push(line, raw[at : match.start()], style)
            if match.group(2) == "m":
                _apply_sgr(match.group(1), style)
            at = match.end()
        _push(line, raw[at:].replace("\r", ""), style)
        lines.append(_rstrip(line))
    while lines and not lines[-1]:
        lines.pop()
    return lines
