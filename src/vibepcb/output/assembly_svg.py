"""Drawing primitives of the assembly documents: page constants, text metrics, the board -> page :class:`View`.

Shared by :mod:`vibepcb.output.assembly_draw` (the drawings) and :mod:`vibepcb.output.assembly_pins` (pin / net maps).
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

    from vibepcb.output.assembly import Box, Point

PAGE_W, PAGE_H = 297.0, 210.0  # A4 landscape, mm (SVG user unit = 1 mm)
MARGIN = 8.0
FOOTER_H = 7.0
FONT = "DejaVu Sans, Arial, Helvetica, sans-serif"
# DejaVu Sans advance widths (em), an upper bound for Arial / Helvetica too: text boxes for collision tests
_WIDTH = dict.fromkeys("0123456789", 0.64) | {
    "A": 0.69, "B": 0.69, "C": 0.72, "D": 0.77, "E": 0.64, "F": 0.58, "G": 0.78, "H": 0.76, "I": 0.30, "J": 0.50,
    "K": 0.69, "L": 0.58, "M": 0.87, "N": 0.75, "O": 0.79, "P": 0.67, "Q": 0.79, "R": 0.72, "S": 0.67, "T": 0.62,
    "U": 0.74, "V": 0.69, "W": 0.99, "X": 0.69, "Y": 0.67, "Z": 0.69, " ": 0.32, ".": 0.32, ",": 0.32, "-": 0.37,
    "/": 0.34, "(": 0.39, ")": 0.39, ":": 0.34, "_": 0.50, "+": 0.84, "i": 0.28, "l": 0.28, "j": 0.28, "f": 0.36,
    "t": 0.40, "r": 0.42, "m": 0.98, "w": 0.82,
}  # fmt: skip


def text_width(text: str, size: float, *, bold: bool = False) -> float:
    """Advance width of ``text`` (mm) at font size ``size``; bold glyphs are ~10 % wider."""
    return sum(_WIDTH.get(c, 0.62 if c.islower() else 0.72) for c in text) * size * (1.13 if bold else 1.03)


def esc(text: str) -> str:
    return html.escape(text, quote=True)


def num(v: float) -> str:
    return f"{v:.3f}".rstrip("0").rstrip(".")


# --- view: board mm -> page mm -------------------------------------------------


@dataclass(frozen=True)
class View:
    """Board -> page transform. The bottom side is mirrored in x: the board turned over around its vertical axis."""

    side: str
    scale: float
    outline: Box  # board extent
    ox: float  # page position of the board's left / top edge
    oy: float

    @property
    def mirrored(self) -> bool:
        return self.side == "bottom"

    def page(self, x: float, y: float) -> Point:
        bx0, by0, bx1, _ = self.outline
        if self.mirrored:
            x = bx0 + bx1 - x
        return self.ox + (x - bx0) * self.scale, self.oy + (y - by0) * self.scale

    def box(self, points: Iterable[Point]) -> Box:
        pts = [self.page(x, y) for x, y in points]
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        return min(xs), min(ys), max(xs), max(ys)

    @property
    def matrix(self) -> str:
        bx0, by0, bx1, _ = self.outline
        s = self.scale
        a, e = (-s, self.ox + bx1 * s) if self.mirrored else (s, self.ox - bx0 * s)
        return f"matrix({num(a)} 0 0 {num(s)} {num(e)} {num(self.oy - by0 * s)})"

    @property
    def board_box(self) -> Box:
        bx0, by0, bx1, by1 = self.outline
        return self.ox, self.oy, self.ox + (bx1 - bx0) * self.scale, self.oy + (by1 - by0) * self.scale


def fit_view(side: str, outline: Box, area: Box, *, max_scale: float = 12.0) -> View:
    """The view that fits the board into ``area`` (page mm), centred."""
    bw, bh = outline[2] - outline[0], outline[3] - outline[1]
    aw, ah = area[2] - area[0], area[3] - area[1]
    scale = min(aw / bw, ah / bh, max_scale)
    return View(side, scale, outline, area[0] + (aw - bw * scale) / 2, area[1] + (ah - bh * scale) / 2)


def poly(points: Iterable[Point], cls: str) -> str:
    return f'<polygon class="{cls}" points="{" ".join(f"{num(x)},{num(y)}" for x, y in points)}"/>'


def wrap(text: str, size: float, width: float, *, bold: bool = False) -> list[str]:
    """``text`` in lines no wider than ``width`` (mm): broken after spaces / commas / semicolons, a word longer
    than a line after the character where it stops fitting."""

    def fits(t: str) -> bool:
        return text_width(t, size, bold=bold) <= width

    lines: list[str] = []
    for paragraph in text.split("\n"):
        line = ""
        for word in re.split(r"(?<=[ ,;-])|(?=\()", paragraph):
            if line and not fits(line + word.rstrip()):
                lines.append(line.rstrip())
                line = word.lstrip()
            else:
                line += word
            while not fits(line.rstrip()) and len(line) > 1:  # one word wider than the column
                cut = max(i for i in range(1, len(line)) if fits(line[:i]) or i == 1)
                lines.append(line[:cut])
                line = line[cut:]
        lines.append(line.rstrip())
    return lines or [""]


def text_lines(x: float, y: float, lines: list[str], size: float, cls: str = "", lead: float = 1.3) -> str:
    c = f' class="{cls}"' if cls else ""
    return "".join(
        f'<text{c} x="{num(x)}" y="{num(y + i * size * lead)}" font-size="{num(size)}">{esc(line)}</text>'
        for i, line in enumerate(lines)
    )
