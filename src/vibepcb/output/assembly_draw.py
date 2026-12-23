"""Assembly drawings of an :class:`~vibepcb.output.assembly.Assembly`: a printable PDF and an interactive HTML.

The base of every view is ``kicad-cli pcb export svg`` (board outline from Edge.Cuts, pads from the side's
mask layer, black-and-white), embedded under a board -> page transform that mirrors the bottom side in x
(the board turned over, as the person holding it sees it). Part outlines (courtyards), orientation marks and
reference labels are drawn on top in page coordinates, so text is never mirrored. Labels go inside the part when
they fit, else next to it, else on a leader line; :func:`place_labels` never lets two labels overlap.

``write_pdf``: A4 landscape pages (title + assembly order table, one overall drawing per side, two assembly steps
per page, pin maps and the net list from :mod:`vibepcb.output.assembly_pins`), SVG pages joined by ``rsvg-convert``. ``render_html``: one self-contained file (inline SVG, CSS, JS).
"""

from __future__ import annotations

import json
import math
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from vibepcb.core import proc
from vibepcb.output import assembly as asm
from vibepcb.output import assembly_pins as pins
from vibepcb.output.assembly_svg import (
    FONT,
    FOOTER_H,
    MARGIN,
    PAGE_H,
    PAGE_W,
    View,
    esc,
    fit_view,
    num,
    poly,
    text_lines,
    text_width,
    wrap,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from vibepcb.output.assembly import Assembly, Box, Part, Point, Step

LABEL_MIN = 1.5  # mm: smallest reference text inside a part
LABEL_OUT = 1.8  # mm: reference text next to a part / on a leader
STEPS_PER_PAGE = 2
RING_MAX = 6  # a step with up to this many parts rings its small ones (more rings clutter a dense step)
RING_PART = 6.0  # mm on the page: parts smaller than this are hard to spot without a ring
PRINT_CSS = """
text { font-family: %(font)s; fill: #111; }
.board-bg { fill: #fff; }
.kpads { color: #b9b9b9; }
.kedge { color: #222; }
.body { fill: none; stroke: #8c8c8c; stroke-width: 0.16; }
.other .body { stroke: #b0b0b0; stroke-dasharray: 0.6 0.5; }
.tp .body { stroke: #9a9a9a; stroke-dasharray: 0.4 0.4; }
.done .body { fill: #dcdcdc; stroke: #9a9a9a; }
.hl .body { fill: #ffb300; fill-opacity: 0.55; stroke: #c25e00; stroke-width: 0.45; }
.ring { fill: none; stroke: #e07800; stroke-width: 0.4; stroke-opacity: 0.8; }
.markpad { fill: #d0021b; fill-opacity: 0.75; }
.markpad.open { fill: none; stroke: #d0021b; stroke-width: 0.35; }
.np { stroke: none; }
.np.gnd { fill: #1c57b8; }
.np.supply { fill: #9c36b5; }
.np.signal { fill: #b9b9b9; }
.np.nc { fill: #fff; stroke: #888; stroke-width: 0.15; stroke-dasharray: 0.4 0.3; }
.net { font-weight: bold; }
.net.gnd { fill: #1c57b8; }
.net.supply { fill: #862e9c; }
.net.nc { fill: #888; font-weight: normal; font-style: italic; }
.tie { stroke: #2b9a3e; stroke-width: 0.8; stroke-linecap: round; }
.pinline { stroke: #777; stroke-width: 0.12; fill: none; }
.mapbody { fill: #f7f7f7; stroke: #8c8c8c; stroke-width: 0.16; }
.mark { stroke: #d0021b; fill: none; stroke-linecap: round; }
.markdot { fill: #d0021b; }
.ref { font-weight: bold; paint-order: stroke; stroke: #fff; stroke-width: 0.35; stroke-linejoin: round; }
.tp .ref { fill: #333; font-weight: normal; font-style: italic; }
.leader { stroke: #333; stroke-width: 0.16; fill: none; }
.leaderdot { fill: #333; }
.hole { fill: none; stroke: #444; stroke-width: 0.2; }
.dim { stroke: #555; stroke-width: 0.15; fill: none; }
.dimtext { fill: #555; }
.halo { paint-order: stroke; stroke: #fff; stroke-width: 0.6; }
.frame { fill: none; stroke: #222; stroke-width: 0.3; }
.rule { stroke: #bbb; stroke-width: 0.15; }
.head { font-weight: bold; }
.muted { fill: #666; }
.warn { fill: #b00016; }
.box { fill: none; stroke: #222; stroke-width: 0.25; }
.badge { fill: #222; }
.badge-text { fill: #fff; font-weight: bold; }
.legend-hl { fill: #ffb300; fill-opacity: 0.55; stroke: #c25e00; stroke-width: 0.45; }
.legend-done { fill: #dcdcdc; stroke: #9a9a9a; stroke-width: 0.16; }
""" % {"font": FONT}  # noqa: UP031 - CSS braces


class AssemblyError(RuntimeError):
    """A drawing could not be made (kicad-cli / rsvg-convert failed)."""


# --- base drawing (kicad-cli) ----------------------------------------------------


@dataclass(frozen=True)
class Base:
    """Board-coordinate SVG content per side: pads (mask layer) and the outline (Edge.Cuts); colours are
    ``__INK__`` / ``__PAPER__`` placeholders, the outline width ``__EDGEW__``."""

    pads: dict[str, str]
    edge: str


_SVG_BODY = re.compile(r"<svg\b[^>]*>(.*)</svg>", re.DOTALL)


def _inner(svg: str) -> str:
    m = _SVG_BODY.search(svg)
    body = m[1] if m else ""
    body = re.sub(r"<title>.*?</title>|<desc>.*?</desc>", "", body, flags=re.DOTALL)
    body = re.sub(r"#000000", "__INK__", body, flags=re.IGNORECASE)
    return re.sub(r"#FFFFFF", "__PAPER__", body, flags=re.IGNORECASE)


def kicad_base(pcb: Path, kicad_cli: str | None = None) -> Base | None:
    """The base drawing from ``kicad-cli pcb export svg`` (None without kicad-cli)."""
    cli = kicad_cli or shutil.which("kicad-cli")
    if cli is None:
        return None
    out: dict[str, str] = {}
    with tempfile.TemporaryDirectory(prefix="vibepcb-assembly-") as tmp:
        for name, layer in (("top", "F.Mask"), ("bottom", "B.Mask"), ("edge", "Edge.Cuts")):
            target = Path(tmp) / f"{name}.svg"
            result = proc.run([cli, "pcb", "export", "svg", "-o", str(target), "--mode-single", "--layers", layer,
                               "--black-and-white", "--exclude-drawing-sheet", "--drill-shape-opt", "2", str(pcb)])  # fmt: skip
            if result.returncode != 0 or not target.exists():
                msg = f"kicad-cli pcb export svg ({layer}) failed:\n{result.stdout}{result.stderr}"
                raise AssemblyError(msg)
            out[name] = _inner(target.read_text(encoding="utf-8"))
    edge = re.sub(r"stroke-width:\s*[0-9.]+", "stroke-width:__EDGEW__", out.pop("edge"))
    return Base(pads=out, edge=edge)


def _fallback_pads(parts: Iterable[Part], side: str) -> str:
    """Pads drawn from the footprint data (no kicad-cli): rectangles, ellipses for round pads."""
    items = []
    for part in parts:
        for pad in part.pads:
            if part.side != side and not pad.tht:
                continue
            pts = " ".join(f"{num(x)},{num(y)}" for x, y in pad.corners)
            items.append(f'<polygon points="{pts}" fill="__INK__"/>')
    return "".join(items)


def _base_svg(base: Base | None, assembly: Assembly, view: View, *, paper: str) -> str:
    if base is not None:
        pads, edge = base.pads[view.side], base.edge
    else:
        x0, y0, x1, y1 = assembly.outline
        pads = _fallback_pads(assembly.parts, view.side)
        edge = (f'<rect x="{num(x0)}" y="{num(y0)}" width="{num(x1 - x0)}" height="{num(y1 - y0)}" '
                'style="fill:none;stroke:__INK__;stroke-width:__EDGEW__"/>')  # fmt: skip
    edge = edge.replace("__EDGEW__", num(0.35 / view.scale))
    sub = {"__INK__": "currentColor", "__PAPER__": paper}
    for key, value in sub.items():
        pads, edge = pads.replace(key, value), edge.replace(key, value)
    return f'<g transform="{view.matrix}"><g class="kpads">{pads}</g><g class="kedge">{edge}</g></g>'


# --- label placement -------------------------------------------------------------


@dataclass(frozen=True)
class Label:
    ref: str
    text: str
    x: float  # centre, page mm
    y: float
    size: float
    vertical: bool = False
    leader: tuple[Point, Point] | None = None  # label edge -> part

    @property
    def box(self) -> Box:
        w, h = text_width(self.text, self.size, bold=True), self.size * 0.78
        if self.vertical:
            w, h = h, w
        return self.x - w / 2, self.y - h / 2, self.x + w / 2, self.y + h / 2


class _Grid:
    """Boxes in 4 mm buckets: overlap queries without testing every box."""

    def __init__(self, cell: float = 4.0) -> None:
        self.cell = cell
        self.items: dict[tuple[int, int], list[tuple[Box, str]]] = {}

    def _cells(self, b: Box) -> Iterable[tuple[int, int]]:
        c = self.cell
        for i in range(math.floor(b[0] / c), math.floor(b[2] / c) + 1):
            for j in range(math.floor(b[1] / c), math.floor(b[3] / c) + 1):
                yield i, j

    def add(self, b: Box, key: str) -> None:
        for cell in self._cells(b):
            self.items.setdefault(cell, []).append((b, key))

    def hits(self, b: Box, *, ignore: str | None = None) -> list[str]:
        found = []
        for cell in self._cells(b):
            for other, key in self.items.get(cell, ()):
                if key != ignore and _overlap(b, other):
                    found.append(key)
        return found


def _overlap(a: Box, b: Box, eps: float = 1e-6) -> bool:
    return a[0] < b[2] - eps and b[0] < a[2] - eps and a[1] < b[3] - eps and b[1] < a[3] - eps


def _inside(a: Box, b: Box) -> bool:
    return a[0] >= b[0] and a[1] >= b[1] and a[2] <= b[2] and a[3] <= b[3]


def _grow(b: Box, d: float) -> Box:
    return b[0] - d, b[1] - d, b[2] + d, b[3] + d


def _segment_hits_box(p: Point, q: Point, b: Box) -> bool:
    """Liang-Barsky: whether segment p-q passes through the open box ``b``."""
    t0, t1 = 0.0, 1.0
    dx, dy = q[0] - p[0], q[1] - p[1]
    for denom, dist in ((-dx, p[0] - b[0]), (dx, b[2] - p[0]), (-dy, p[1] - b[1]), (dy, b[3] - p[1])):
        if abs(denom) < 1e-12:
            if dist < 0:
                return False
            continue
        t = dist / denom
        if denom < 0:
            t0 = max(t0, t)
        else:
            t1 = min(t1, t)
        if t0 > t1:
            return False
    return t1 - t0 > 1e-6


def _segments_cross(a: Point, b: Point, c: Point, d: Point) -> bool:
    def orient(p: Point, q: Point, r: Point) -> float:
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    return orient(a, b, c) * orient(a, b, d) < 0 and orient(c, d, a) * orient(c, d, b) < 0


def _clip_to_box(inner: Point, outer: Point, b: Box) -> Point:
    """Where the segment from ``inner`` (inside ``b``) towards ``outer`` leaves ``b``."""
    dx, dy = outer[0] - inner[0], outer[1] - inner[1]
    t = 1.0
    for d, lo, hi, s in ((dx, b[0], b[2], inner[0]), (dy, b[1], b[3], inner[1])):
        if d > 1e-12:
            t = min(t, (hi - s) / d)
        elif d < -1e-12:
            t = min(t, (lo - s) / d)
    return inner[0] + dx * t, inner[1] + dy * t


def place_labels(
    items: Sequence[tuple[str, str, Box]],
    obstacles: Sequence[tuple[Box, str]],
    bounds: Box,
    *,
    size: float,
    outside_size: float = LABEL_OUT,
    min_size: float = LABEL_MIN,
    max_leader: float = 90.0,
    pads: dict[str, list[Box]] | None = None,
) -> list[Label]:
    """Reference labels for ``items`` (``key, text, part box`` in page mm), none overlapping another label.

    In order of preference: inside the part's box (horizontal, then vertical, ``size`` down to ``min_size``),
    next to it (no other part or label covered), on a leader line from a free spot nearby (the shortest one that
    crosses no label and as few parts / leaders as possible); as a last resort a free spot anywhere in ``bounds``.
    ``obstacles`` (``box, key``) are what an outside label must not cover: parts (its own included), marks.
    ``pads``: per key, the part's own pads; an inside label keeps off them when there is room.
    """
    labels: dict[str, Label] = {}
    placed = _Grid()  # label boxes
    blocked = _Grid()
    for b, key in obstacles:
        blocked.add(b, key)
    targets = _Grid()  # the labelled parts: a label right next to another one reads as its label
    for key, _, b in items:
        targets.add(b, key)
    leaders: list[tuple[Point, Point]] = []
    rest = []
    sizes = [round(size - 0.1 * i, 2) for i in range(round((size - min_size) / 0.1) + 1)]
    preferred = [s for s in sizes if s >= size * 0.8] or sizes[:1]
    smaller = [s for s in sizes if s not in preferred]
    pad = 0.15
    for key, text, b in sorted(items, key=lambda it: -(it[2][2] - it[2][0]) * (it[2][3] - it[2][1])):
        room = _grow(b, -pad)
        own_pads = (pads or {}).get(key, [])
        found = None
        for options in (preferred, smaller):
            for vertical in (False, True):
                for avoid in [own_pads, []] if own_pads else [[]]:
                    for s in options:
                        found = _inside_label(key, text, room, s, vertical, placed, blocked, avoid)
                        if found:
                            break
                    if found:
                        break
                if found:
                    break
            if found:
                break
        if found:
            labels[key] = found
            placed.add(found.box, key)
        else:
            rest.append((key, text, b))

    def crowding(it: tuple[str, str, Box]) -> int:
        return len(blocked.hits(_grow(it[2], 4.0)))

    for key, text, b in sorted(rest, key=lambda it: (-crowding(it), it[0])):
        label = _adjacent(key, text, b, outside_size, bounds, placed, blocked, leaders, targets)
        if label is None:
            label = _leader(key, text, b, outside_size, bounds, placed, blocked, leaders, max_leader, targets)
        if label is None:  # nowhere free: overlap parts, never labels
            label = _leader(key, text, b, outside_size, bounds, placed, None, leaders, max(PAGE_W, PAGE_H), targets)
        if label is None:
            label = Label(key, text, (b[0] + b[2]) / 2, (b[1] + b[3]) / 2, min_size)
        labels[key] = label
        placed.add(label.box, key)
        if label.leader:
            leaders.append(label.leader)
    return [labels[key] for key, _, _ in items]


def _inside_label(
    key: str, text: str, room: Box, size: float, vertical: bool, placed: _Grid, blocked: _Grid, pads: list[Box]
) -> Label | None:
    """A label inside ``room`` (centred, else against one of its sides), covering no other part / label / mark
    (nor one of ``pads``)."""
    probe = Label(key, text, 0, 0, size, vertical).box
    w, h = probe[2] - probe[0], probe[3] - probe[1]
    if w > room[2] - room[0] or h > room[3] - room[1]:
        return None
    cx, cy = (room[0] + room[2]) / 2, (room[1] + room[3]) / 2
    spots = [(cx, cy), (cx, room[1] + h / 2), (cx, room[3] - h / 2), (room[0] + w / 2, cy), (room[2] - w / 2, cy)]
    for x, y in spots:
        label = Label(key, text, x, y, size, vertical)
        box = label.box
        if placed.hits(box) or blocked.hits(_grow(box, -0.05), ignore=key):
            continue
        if any(_overlap(box, p) for p in pads):
            continue
        return label
    return None


def _free(box: Box, bounds: Box, placed: _Grid, blocked: _Grid | None, leaders: list[tuple[Point, Point]]) -> bool:
    if not _inside(box, bounds) or placed.hits(_grow(box, 0.25)):
        return False
    if blocked is not None and blocked.hits(_grow(box, 0.1)):
        return False
    return not any(_segment_hits_box(p, q, _grow(box, 0.15)) for p, q in leaders)


def _adjacent(
    key: str,
    text: str,
    b: Box,
    size: float,
    bounds: Box,
    placed: _Grid,
    blocked: _Grid,
    leaders: list[tuple[Point, Point]],
    targets: _Grid,
) -> Label | None:
    """A label right next to its part, clear of every other labelled part (else it is ambiguous)."""
    w, h = text_width(text, size, bold=True), size * 0.78
    cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
    g = 0.35
    spots = [
        (b[2] + g + w / 2, cy), (b[0] - g - w / 2, cy), (cx, b[1] - g - h / 2), (cx, b[3] + g + h / 2),
        (b[2] + g + w / 2, b[1] - g - h / 2), (b[0] - g - w / 2, b[1] - g - h / 2),
        (b[2] + g + w / 2, b[3] + g + h / 2), (b[0] - g - w / 2, b[3] + g + h / 2),
    ]  # fmt: skip
    for x, y in spots:
        label = Label(key, text, x, y, size)
        if _free(label.box, bounds, placed, blocked, leaders) and not targets.hits(_grow(label.box, 1.0), ignore=key):
            return label
    return None


def _leader(
    key: str,
    text: str,
    b: Box,
    size: float,
    bounds: Box,
    placed: _Grid,
    blocked: _Grid | None,
    leaders: list[tuple[Point, Point]],
    max_leader: float,
    targets: _Grid,
) -> Label | None:
    cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
    h = size * 0.78
    best: tuple[float, Label] | None = None
    r = max(b[2] - b[0], b[3] - b[1]) / 2 + h + 1.0
    first_hit = None
    while r <= max_leader and (first_hit is None or r <= first_hit + 4.0):
        steps = max(16, int(2 * math.pi * r / 1.5))
        for i in range(steps):
            a = 2 * math.pi * i / steps
            x, y = cx + r * math.cos(a), cy + r * math.sin(a)
            label = Label(key, text, x, y, size)
            box = label.box
            if not _free(box, bounds, placed, blocked, leaders):
                continue
            start = _clip_to_box((x, y), (cx, cy), _grow(box, 0.3))
            end = (cx, cy)
            if any(_segment_hits_box(start, end, _grow(o, -0.05)) for o in _boxes_near(placed, start, end)):
                continue
            crossings = sum(_segments_cross(start, end, p, q) for p, q in leaders)
            parts = 0 if blocked is None else len(set(_segment_keys(blocked, start, end, key)))
            beside = bool(targets.hits(_grow(box, 0.8), ignore=key))
            cost = r + 8.0 * crossings + 5.0 * parts + 4.0 * beside  # across / beside another part is ambiguous
            if best is None or cost < best[0]:
                best = (cost, Label(key, text, x, y, size, leader=(start, end)))
            first_hit = first_hit if first_hit is not None else r
        r += 1.2
    return None if best is None else best[1]


def _segment_bbox(p: Point, q: Point) -> Box:
    return min(p[0], q[0]), min(p[1], q[1]), max(p[0], q[0]), max(p[1], q[1])


def _boxes_near(grid: _Grid, p: Point, q: Point) -> list[Box]:
    seen: dict[Box, None] = {}
    for cell in grid._cells(_segment_bbox(p, q)):
        for b, _ in grid.items.get(cell, ()):
            seen[b] = None
    return list(seen)


def _segment_keys(grid: _Grid, p: Point, q: Point, own: str) -> list[str]:
    keys = []
    for cell in grid._cells(_segment_bbox(p, q)):
        for b, key in grid.items.get(cell, ()):
            if key != own and _segment_hits_box(p, q, b):
                keys.append(key)
    return keys


# --- one side --------------------------------------------------------------------


def _mark_svg(part: Part, view: View, *, size: float) -> tuple[str, list[Box]]:
    """The orientation mark of a part (page coordinates) and the boxes it covers. A pad with a net is only framed:
    its fill shows the net's colour."""
    mark = part.mark
    pad = part.pad(mark.pad) if mark is not None else None
    if mark is None or pad is None:
        return "", []
    corners = [view.page(x, y) for x, y in pad.corners]
    out = [poly(corners, "markpad open" if pad.net else "markpad")]
    px, py = view.page(pad.x, pad.y)
    if mark.kind == "pin1" or len({p.number for p in part.pads}) != 2:
        cx, cy = view.page(part.x, part.y)
        dx, dy = px - cx, py - cy
    else:
        other = next(p for p in part.pads if p.number and p.number != pad.number)
        ox, oy = view.page(other.x, other.y)
        dx, dy = px - ox, py - oy
    length = math.hypot(dx, dy) or 1.0
    dx, dy = (dx / length, dy / length) if length > 1e-9 else (-1.0, 0.0)
    reach = max((x - px) * dx + (y - py) * dy for x, y in corners)  # pad edge along the direction
    across = max(abs(-(x - px) * dy + (y - py) * dx) for x, y in corners)
    boxes: list[Box] = []
    if mark.kind == "pin1":
        r = size * 0.32
        mx, my = px + dx * (reach + r + 0.25), py + dy * (reach + r + 0.25)
        out.append(f'<circle class="markdot" cx="{num(mx)}" cy="{num(my)}" r="{num(r)}"/>')
        boxes.append((mx - r, my - r, mx + r, my + r))
    elif mark.kind == "cathode":
        w = max(size * 0.22, 0.3)
        mx, my = px + dx * (reach + w / 2 + 0.2), py + dy * (reach + w / 2 + 0.2)
        half = max(across, size * 0.35)
        a, b = (mx - dy * half, my + dx * half), (mx + dy * half, my - dx * half)
        out.append(f'<line class="mark" x1="{num(a[0])}" y1="{num(a[1])}" x2="{num(b[0])}" y2="{num(b[1])}" '
                   f'stroke-width="{num(w)}"/>')  # fmt: skip
        boxes.append(_grow(_segment_bbox(a, b), w / 2))
    else:  # plus
        arm, w = size * 0.42, max(size * 0.16, 0.25)
        mx, my = px + dx * (reach + arm + 0.35), py + dy * (reach + arm + 0.35)
        out.append(f'<path class="mark" d="M{num(mx - arm)} {num(my)}H{num(mx + arm)}M{num(mx)} {num(my - arm)}'
                   f'V{num(my + arm)}" stroke-width="{num(w)}"/>')  # fmt: skip
        boxes.append((mx - arm, my - arm, mx + arm, my + arm))
    return "".join(out), boxes


def _dimensions(view: View) -> tuple[str, list[Box]]:
    """Board width under the board, height left of it."""
    x0, y0, x1, y1 = view.board_box
    width, height = view.outline[2] - view.outline[0], view.outline[3] - view.outline[1]
    off, t = 4.0, 2.2
    by, lx = y1 + off, x0 - off
    out = [
        f'<path class="dim" d="M{num(x0)} {num(y1 + 0.8)}V{num(by + 1)}M{num(x1)} {num(y1 + 0.8)}V{num(by + 1)}'
        f'M{num(x0)} {num(by)}H{num(x1)}M{num(x0 - 0.8)} {num(y0)}H{num(lx - 1)}M{num(x0 - 0.8)} {num(y1)}H{num(lx - 1)}'
        f'M{num(lx)} {num(y0)}V{num(y1)}"/>',
        _arrow(x0, by, 1, 0), _arrow(x1, by, -1, 0), _arrow(lx, y0, 0, 1), _arrow(lx, y1, 0, -1),
        f'<text class="dimtext halo" x="{num((x0 + x1) / 2)}" y="{num(by - 0.6)}" font-size="{t}" text-anchor="middle" '
        f'>{width:.1f} mm</text>',
        f'<text class="dimtext" x="{num(lx - 0.6)}" y="{num((y0 + y1) / 2)}" font-size="{t}" text-anchor="middle" '
        f'transform="rotate(-90 {num(lx - 0.6)} {num((y0 + y1) / 2)})">{height:.1f} mm</text>',
    ]  # fmt: skip
    tw = text_width(f"{width:.1f} mm", t)
    boxes = [
        ((x0 + x1) / 2 - tw / 2, by - t, (x0 + x1) / 2 + tw / 2, by + 0.5),
        (lx - t - 0.6, (y0 + y1) / 2 - tw / 2, lx + 0.5, (y0 + y1) / 2 + tw / 2),
    ]
    return "".join(out), boxes


def _arrow(x: float, y: float, dx: float, dy: float) -> str:
    s, w = 1.2, 0.45
    return (f'<path class="dimtext" d="M{num(x)} {num(y)}L{num(x + dx * s - dy * w)} {num(y + dy * s + dx * w)}'
            f'L{num(x + dx * s + dy * w)} {num(y + dy * s - dx * w)}Z"/>')  # fmt: skip


@dataclass(frozen=True)
class Drawing:
    svg: str
    labels: list[Label]


def draw_side(
    assembly: Assembly,
    view: View,
    base: Base | None,
    bounds: Box,
    *,
    highlight: frozenset[str] | None = None,
    done: frozenset[str] = frozenset(),
    label_size: float | None = None,
    dimensions: bool = True,
    interactive: bool = False,
    paper: str = "#ffffff",
) -> Drawing:
    """One side of the board in page coordinates: base, part outlines, marks, labels.

    ``highlight``: the parts of an assembly step (only they get labels and marks; None = an overall drawing,
    every part labelled and marked). ``done``: parts of earlier steps (filled grey).
    """
    side = view.side
    mine = [p for p in assembly.parts if p.side == side]
    through = [p for p in assembly.parts if p.side != side and p.tht]
    size = label_size or min(3.2, max(1.8, 0.85 * view.scale))
    out = [_base_svg(base, assembly, view, paper=paper)]
    obstacles: list[tuple[Box, str]] = []
    nets = pins.has_nets(assembly)
    for part in through:  # through-hole parts of the other side: their pins come through here
        pads = pins.pads_svg(assembly, part, view, interactive=interactive, only_tht=True) if nets else ""
        out.append(f'<g class="part other" data-ref="{esc(part.ref)}">'
                   f'{poly((view.page(x, y) for x, y in part.outline), "body")}{pads if highlight is None else ""}</g>')  # fmt: skip
        obstacles += [(view.box(pad.corners), "") for pad in part.pads if pad.tht]
    labelled = []
    pad_boxes: dict[str, list[Box]] = {}
    for part in sorted(mine, key=lambda p: (p.ref not in (highlight or ()), asm.natural_key(p.ref))):
        state = []
        if part.testpoint:
            state.append("tp")
        if highlight is not None and part.ref in highlight:
            state.append("hl")
        elif part.ref in done:
            state.append("done")
        box = view.box(part.outline)
        obstacles.append((box, part.ref))
        show = highlight is None or part.ref in highlight
        mark, mark_boxes = _mark_svg(part, view, size=size) if show else ("", [])
        obstacles += [(b, f"{part.ref}#mark") for b in mark_boxes]  # not even its own label covers a mark
        cls = " ".join(["part", *state])
        ring = ""
        small = max(box[2] - box[0], box[3] - box[1]) < RING_PART
        if highlight is not None and part.ref in highlight and len(highlight) <= RING_MAX and small:
            r = max(math.hypot(box[2] - box[0], box[3] - box[1]) / 2 + 1.0, 2.6)
            cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
            ring = f'<circle class="ring" cx="{num(cx)}" cy="{num(cy)}" r="{num(r)}"/>'
        pads = pins.pads_svg(assembly, part, view, interactive=interactive) if nets and show else ""
        out.append(f'<g class="{cls}" data-ref="{esc(part.ref)}">{ring}'
                   f'{poly((view.page(x, y) for x, y in part.outline), "body")}{pads}{mark}</g>')  # fmt: skip
        if show:
            labelled.append((part.ref, part.ref, box))
            pad_boxes[part.ref] = [view.box(p.corners) for p in part.pads]
    for hole in assembly.holes:
        hx, hy = view.page(hole.x, hole.y)
        r = hole.diameter / 2 * view.scale
        out.append(f'<circle class="hole" cx="{num(hx)}" cy="{num(hy)}" r="{num(r)}"/>')
        obstacles.append(((hx - r, hy - r, hx + r, hy + r), ""))
    if dimensions:
        dims, dim_boxes = _dimensions(view)
        out.append(dims)
        obstacles += [(b, "") for b in dim_boxes]
    labels = place_labels(
        labelled, obstacles, bounds, size=size, outside_size=min(size, LABEL_OUT + 0.2), pads=pad_boxes
    )
    out.append(_labels_svg(labels, assembly, interactive=interactive))
    return Drawing("".join(out), labels)


def _labels_svg(labels: list[Label], assembly: Assembly, *, interactive: bool) -> str:
    by_ref = assembly.by_ref
    out = []
    for label in labels:
        tp = " tp" if by_ref[label.ref].testpoint else ""
        attrs = f' data-ref="{esc(label.ref)}"' if interactive else ""
        out.append(f'<g class="lbl{tp}"{attrs}>')
        if label.leader:
            (sx, sy), (ex, ey) = label.leader
            out.append(f'<line class="leader" x1="{num(sx)}" y1="{num(sy)}" x2="{num(ex)}" y2="{num(ey)}"/>'
                       f'<circle class="leaderdot" cx="{num(ex)}" cy="{num(ey)}" r="0.3"/>')  # fmt: skip
        baseline = label.size * 0.36
        if label.vertical:
            x, y = label.x + baseline, label.y
            rot = f' transform="rotate(-90 {num(x)} {num(y)})"'
        else:
            x, y, rot = label.x, label.y + baseline, ""
        out.append(f'<text class="ref" x="{num(x)}" y="{num(y)}" font-size="{num(label.size)}" '
                   f'text-anchor="middle"{rot}>{esc(label.text)}</text></g>')  # fmt: skip
    return "".join(out)


# --- PDF pages ---------------------------------------------------------------------


def _page(body: str, *, number: int, total: int, assembly: Assembly, title: str) -> str:
    rev = f" rev {assembly.revision}" if assembly.revision else ""
    y = PAGE_H - MARGIN + 0.2
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{PAGE_W}mm" height="{PAGE_H}mm" '
        f'viewBox="0 0 {PAGE_W} {PAGE_H}"><style>{PRINT_CSS}</style>'
        f'<rect x="0" y="0" width="{PAGE_W}" height="{PAGE_H}" class="board-bg"/>{body}'
        f'<line class="rule" x1="{MARGIN}" y1="{PAGE_H - MARGIN - FOOTER_H + 2}" x2="{PAGE_W - MARGIN}" '
        f'y2="{PAGE_H - MARGIN - FOOTER_H + 2}"/>'
        f'<text x="{MARGIN}" y="{num(y)}" font-size="2.6" class="head">{esc(assembly.name)}{esc(rev)} - assembly</text>'
        f'<text x="{PAGE_W / 2}" y="{num(y)}" font-size="2.6" text-anchor="middle">{esc(title)}</text>'
        f'<text x="{PAGE_W - MARGIN}" y="{num(y)}" font-size="2.6" text-anchor="end">page {number} / {total}</text>'
        "</svg>"
    )  # fmt: skip


def _side_title(side: str) -> tuple[str, str]:
    if side == "bottom":
        return (
            "BOTTOM SIDE - seen from below",
            "board turned over around its vertical axis: left and right are swapped against the top view",
        )
    return "TOP SIDE - seen from above", "as in the layout (CAD view)"


def _badge(x: float, y: float, text: str, size: float = 3.0) -> tuple[str, float]:
    w = text_width(text, size, bold=True) + 2.4
    return (
        f'<rect class="badge" x="{num(x)}" y="{num(y)}" width="{num(w)}" height="{num(size * 1.5)}" rx="0.8"/>'
        f'<text class="badge-text" x="{num(x + 1.2)}" y="{num(y + size * 1.08)}" font-size="{size}">{esc(text)}</text>',
        w,
    )


def _legend(x: float, y: float, *, step: bool = False, nets: bool = False) -> str:
    """Mark legend, one row (page mm)."""
    s = 2.4
    items = []
    cx = x
    items.append(f'<circle class="markdot" cx="{num(cx + 0.8)}" cy="{num(y - 0.8)}" r="0.8"/>')
    items.append(f'<text x="{num(cx + 2.4)}" y="{num(y)}" font-size="{s}">pin 1</text>')
    cx += 2.4 + text_width("pin 1", s) + 4
    items.append(f'<line class="mark" x1="{num(cx + 0.8)}" y1="{num(y - 2.2)}" x2="{num(cx + 0.8)}" y2="{num(y + 0.6)}" '
                 'stroke-width="0.6"/>')  # fmt: skip
    items.append(f'<text x="{num(cx + 2.4)}" y="{num(y)}" font-size="{s}">cathode (K)</text>')
    cx += 2.4 + text_width("cathode (K)", s) + 4
    items.append(f'<path class="mark" d="M{num(cx)} {num(y - 0.8)}H{num(cx + 1.8)}M{num(cx + 0.9)} {num(y - 1.7)}'
                 f'V{num(y + 0.1)}" stroke-width="0.45"/>')  # fmt: skip
    items.append(f'<text x="{num(cx + 2.8)}" y="{num(y)}" font-size="{s}">+ (polarised capacitor)</text>')
    cx += 2.8 + text_width("+ (polarised capacitor)", s) + 4
    items.append(
        f'<rect class="markpad{" open" if nets else ""}" x="{num(cx)}" y="{num(y - 1.8)}" width="2.4" height="2"/>'
    )
    items.append(f'<text x="{num(cx + 3.2)}" y="{num(y)}" font-size="{s}">the marked pad</text>')
    cx += 3.2 + text_width("the marked pad", s) + 4
    if step:
        items.append(f'<rect class="legend-hl" x="{num(cx)}" y="{num(y - 1.9)}" width="3" height="2.2"/>')
        items.append(f'<text x="{num(cx + 3.8)}" y="{num(y)}" font-size="{s}">this step</text>')
        cx += 3.8 + text_width("this step", s) + 4
        items.append(f'<rect class="legend-done" x="{num(cx)}" y="{num(y - 1.9)}" width="3" height="2.2"/>')
        items.append(f'<text x="{num(cx + 3.8)}" y="{num(y)}" font-size="{s}">earlier steps</text>')
    return "".join(items)


def _summary_lines(assembly: Assembly, *, pdf: bool = True) -> list[str]:
    fitted = [p for p in assembly.parts if p.in_bom and not p.dnp and not p.testpoint]
    per_side = {s: sum(p.side == s for p in fitted) for s in asm.SIDES}
    tht = sum(p.tht for p in fitted)
    order: list[str] = []
    for step in assembly.steps:
        label = "through-hole" if step.rank >= asm.THT_RANK else f"{step.side} SMD"
        if not order or order[-1] != label:
            order.append(label)
    lines = [
        f"{len(fitted)} parts in {len(assembly.steps)} steps: top {per_side['top']}, bottom {per_side['bottom']}"
        f" ({tht} through-hole)",
        "Order: " + " -> ".join(order) + "; within a side: fine-pitch / leadless ICs, ICs, small parts, large parts, "
        "connectors",
    ]
    if pdf and pins.has_nets(assembly):
        lines.append("Nets: beside each checkbox, as on the drawing: left | right or upper / lower pad (K / A, + / - for "
                     "polarised parts); pin maps beside their step or, like the net list (what may beep), on the last pages")  # fmt: skip
    if assembly.testpoints:
        lines.append("Not assembled (test points, bare pads): " + ", ".join(p.ref for p in assembly.testpoints))
    if assembly.not_fitted:
        lines.append("Not fitted (DNP / not in the BOM): " + ", ".join(p.ref for p in assembly.not_fitted))
    return lines


TABLE_COLS = (
    ("Step", 10.0),
    ("Side", 14.0),
    ("Value", 36.0),
    ("Package", 40.0),
    ("Qty", 8.0),
    ("References", 74.0),
    ("Note", 0.0),
)


def _table_rows(steps: list[Step], size: float) -> list[tuple[Step, list[list[str]], float]]:
    total = PAGE_W - 2 * MARGIN
    widths = [w for _, w in TABLE_COLS]
    widths[-1] = total - sum(widths[:-1])
    rows = []
    for step in steps:
        side = "THT " + step.side if step.rank >= asm.THT_RANK else step.side
        cells = [
            str(step.number),
            side,
            step.value,
            step.footprint,
            str(len(step.refs)),
            ", ".join(step.refs),
            step.note,
        ]
        wrapped = [wrap(c, size, w - 1.6, bold=i in (0, 2)) for i, (c, w) in enumerate(zip(cells, widths, strict=True))]
        height = max(len(w) for w in wrapped) * size * 1.25 + 1.2
        rows.append((step, wrapped, height))
    return rows


def _table(rows: list[tuple[Step, list[list[str]], float]], x: float, y: float, size: float) -> str:
    total = PAGE_W - 2 * MARGIN
    widths = [w for _, w in TABLE_COLS]
    widths[-1] = total - sum(widths[:-1])
    out = [f'<rect x="{num(x)}" y="{num(y)}" width="{num(total)}" height="{num(size * 1.9)}" fill="#e8e8e8"/>']
    cx = x
    for (name, _), w in zip(TABLE_COLS, widths, strict=True):
        out.append(
            f'<text class="head" x="{num(cx + 0.8)}" y="{num(y + size * 1.35)}" font-size="{num(size)}">{name}</text>'
        )
        cx += w
    y += size * 1.9
    for step, wrapped, height in rows:
        cx = x
        for i, (lines, w) in enumerate(zip(wrapped, widths, strict=True)):
            cls = "warn" if i == len(widths) - 1 and step.note else ("head" if i in (0, 2) else "")
            out.append(text_lines(cx + 0.8, y + size * 1.1, lines, size, cls, lead=1.25))
            cx += w
        y += height
        out.append(f'<line class="rule" x1="{num(x)}" y1="{num(y)}" x2="{num(x + total)}" y2="{num(y)}"/>')
    return "".join(out)


def title_pages(assembly: Assembly) -> list[tuple[str, str]]:
    """Title page(s): board data, summary, warnings, legend and the assembly order table (continued as needed)."""
    size = 2.25
    rows = _table_rows(assembly.steps, size)
    rev = f"revision {assembly.revision}" if assembly.revision else "revision -"
    head = [
        f'<text class="head" x="{MARGIN}" y="{MARGIN + 8}" font-size="8">{esc(assembly.name)}</text>',
        f'<text x="{num(MARGIN + text_width(assembly.name, 8, bold=True) + 3)}" y="{MARGIN + 8}" font-size="5" class="muted">'
        "assembly drawing - hand soldering</text>",
        text_lines(
            MARGIN, MARGIN + 15,
            [f"{rev} \u00b7 design date {assembly.date or '-'} \u00b7 board {assembly.width:.1f} x "
             f"{assembly.height:.1f} mm, {assembly.copper_layers} copper layers, {assembly.thickness:g} mm thick"],
            3.2,
        ),
        text_lines(MARGIN, MARGIN + 21, _summary_lines(assembly), 2.8, lead=1.35),
    ]  # fmt: skip
    y = MARGIN + 21 + len(_summary_lines(assembly)) * 2.8 * 1.35
    if assembly.warnings:
        lines = [f"CHECK: {w}" for w in assembly.warnings]
        head.append(text_lines(MARGIN, y + 1, lines, 2.8, "warn", lead=1.35))
        y += len(lines) * 2.8 * 1.35 + 1
    head.append(f'<text class="head" x="{MARGIN}" y="{num(y + 3)}" font-size="2.8">Marks on the drawings:</text>')
    head.append(_legend(MARGIN + 38, y + 3, nets=pins.has_nets(assembly)))
    hint = "Tick each reference on the step pages when it is soldered."
    if assembly.side_parts("bottom"):
        hint = (
            "Bottom-side drawings are seen from below (board turned over left-right), references stay readable. " + hint
        )
    head.append(f'<text class="muted" x="{MARGIN}" y="{num(y + 7.5)}" font-size="2.6">{esc(hint)}</text>')
    y += 11
    pages: list[tuple[str, str]] = []
    bottom = PAGE_H - MARGIN - FOOTER_H
    body = list(head)
    body.append(f'<text class="head" x="{MARGIN}" y="{num(y + 2)}" font-size="3.4">Assembly order</text>')
    y += 4
    chunk: list[tuple[Step, list[list[str]], float]] = []
    start = y
    for row in rows:
        if chunk and start + size * 1.9 + sum(r[2] for r in chunk) + row[2] > bottom:
            body.append(_table(chunk, MARGIN, start, size))
            pages.append(("".join(body), "assembly order"))
            body, chunk, start = [], [], MARGIN + 4
            body.append(
                f'<text class="head" x="{MARGIN}" y="{MARGIN + 2}" font-size="3.4">Assembly order (cont.)</text>'
            )
        chunk.append(row)
    body.append(_table(chunk, MARGIN, start, size))
    pages.append(("".join(body), "assembly order"))
    return pages


def overview_page(assembly: Assembly, side: str, base: Base | None) -> tuple[str, str]:
    title, sub = _side_title(side)
    nets = pins.has_nets(assembly)
    top = MARGIN + 13
    area = (MARGIN + 9, top + 3, PAGE_W - MARGIN - 4, PAGE_H - MARGIN - FOOTER_H - 7)
    view = fit_view(side, assembly.outline, area)
    bounds = (MARGIN, top, PAGE_W - MARGIN, PAGE_H - MARGIN - FOOTER_H + 1)
    drawing = draw_side(assembly, view, base, bounds)
    count = sum(1 for p in assembly.parts if p.side == side and not p.testpoint)
    badge, w = _badge(MARGIN, MARGIN, title, 4.0)
    body = [
        badge,
        f'<text x="{num(MARGIN + w + 3)}" y="{MARGIN + 4.4}" font-size="3">{esc(sub)}</text>',
        f'<text class="muted" x="{MARGIN}" y="{MARGIN + 10.5}" font-size="2.5">{count} parts on this side, '
        f"scale {view.scale:.2f} : 1</text>",
        _legend(MARGIN + 60 if nets else PAGE_W - MARGIN - 150, MARGIN + 10.5, nets=nets),
        pins.net_legend(MARGIN + 170, MARGIN + 10.5) if nets else "",
        drawing.svg,
    ]
    return "".join(body), f"{side} side"


def step_panels(
    assembly: Assembly, base: Base | None, map_page: dict[str, int] | None = None, inline: set[str] | None = None
) -> list[tuple[str, str]]:
    """Two steps per page: the step's parts highlighted on their side (earlier steps filled grey), its data
    and a checkbox per reference with the part's nets and the pin maps that fit beside it.
    ``map_page``: ref -> page number of a pin map that does not; ``inline`` collects the parts mapped here."""
    pages = []
    nets = pins.has_nets(assembly)
    panel_h = (PAGE_H - 2 * MARGIN - FOOTER_H - 6) / STEPS_PER_PAGE
    done_by_side: dict[str, set[str]] = {s: set() for s in asm.SIDES}
    total = len(assembly.steps)
    steps = assembly.steps
    for i in range(0, total, STEPS_PER_PAGE):
        body = [_legend(MARGIN, MARGIN + 2.5, step=True, nets=nets)]
        if nets:
            body.append(pins.net_legend(MARGIN + 142, MARGIN + 2.5, ties=True))
        for j, step in enumerate(steps[i : i + STEPS_PER_PAGE]):
            y0 = MARGIN + 5 + j * panel_h
            body.append(_step_panel(assembly, base, step, y0, panel_h, frozenset(done_by_side[step.side]), total,
                                    map_page or {}, inline if inline is not None else set()))  # fmt: skip
            done_by_side[step.side].update(step.refs)
            if j:
                body.append(
                    f'<line class="rule" x1="{MARGIN}" y1="{num(y0 - 1)}" x2="{PAGE_W - MARGIN}" y2="{num(y0 - 1)}"/>'
                )
        last = steps[min(i + STEPS_PER_PAGE, total) - 1].number
        pages.append(("".join(body), f"steps {steps[i].number}-{last}" if last != steps[i].number else f"step {last}"))
    return pages


def _step_panel(
    assembly: Assembly,
    base: Base | None,
    step: Step,
    y0: float,
    h: float,
    done: frozenset[str],
    total: int,
    map_page: dict[str, int],
    inline: set[str],
) -> str:
    min_info = 90.0
    full = (MARGIN + 7, y0 + 3, PAGE_W - MARGIN - min_info - 10, y0 + h - 4)
    view = fit_view(step.side, assembly.outline, full)
    # the drawing as large as the panel height allows, left-aligned; the info column takes the rest
    view = View(view.side, view.scale, view.outline, full[0], view.oy)
    right = view.board_box[2] + 8
    info_w = PAGE_W - MARGIN - right - 2
    bounds = (MARGIN, y0, right - 1, y0 + h - 1)
    drawing = draw_side(assembly, view, base, bounds, highlight=frozenset(step.refs), done=done,
                        label_size=min(3.0, max(2.0, 0.7 * view.scale)), dimensions=False)  # fmt: skip
    x = right + 2
    out = [
        drawing.svg,
        f'<line class="rule" x1="{num(x - 2)}" y1="{num(y0)}" x2="{num(x - 2)}" y2="{num(y0 + h - 2)}"/>',
    ]
    out.append(f'<text class="head" x="{num(x)}" y="{num(y0 + 6)}" font-size="5">Step {step.number}'
               f'<tspan class="muted" font-size="3"> / {total}</tspan></text>')  # fmt: skip
    side = f"{step.side.upper()} side" + (" (seen from below)" if step.side == "bottom" else "")
    if step.rank >= asm.THT_RANK:
        side = f"THROUGH-HOLE, {side}"
    head_w = text_width(f"Step {step.number}", 5, bold=True) + text_width(f" / {total}", 3, bold=True)
    badge, _ = _badge(x + head_w + 3, y0 + 1.6, side, 2.6)
    out.append(badge)
    y = y0 + 13
    out.append(text_lines(x, y, wrap(step.value, 4.4, info_w - 4, bold=True)[:2], 4.4, "head"))
    y += 4.4 * 1.3 * min(2, len(wrap(step.value, 4.4, info_w - 4, bold=True))) + 0.5
    details = [f"package {step.footprint}", f"qty {len(step.refs)} - {step.category}"]
    if step.mpn and step.mpn != step.value:
        details.insert(1, f"MPN {step.mpn}")
    if step.lcsc:
        details.insert(1, f"LCSC {step.lcsc}")
    lines = [line for d in details for line in wrap(d, 2.7, info_w - 4)]
    out.append(text_lines(x, y, lines, 2.7))
    y += len(lines) * 2.7 * 1.3 + 1
    if step.note:
        note = [line for n in step.note.split("; ") for line in wrap(n, 2.6, info_w - 4)]
        out.append(text_lines(x, y, note, 2.6, "warn"))
        y += len(note) * 2.6 * 1.3 + 1
    area = (x, y + 1, x + info_w - 4, y0 + h - 2)
    boxes, end = _checklist(assembly, step, view, area, map_page)
    out.append(boxes)
    maps = [pins.pin_map(assembly, part) for ref in step.refs if pins.needs_map(part := assembly.by_ref[ref])]
    for scale in (1.0, 0.9, 0.8) if maps else ():
        packed = pins.pack(maps, (x, end + 1.5, area[2], y0 + h - 1.5), scale)
        if packed is not None:
            out.append(packed)
            inline.update(m.ref for m in maps)
            break
    return "".join(out)


def _checklist(assembly: Assembly, step: Step, view: View, area: Box, map_page: dict[str, int]) -> tuple[str, float]:
    """A checkbox per reference in columns, with the nets of its pads (or the page of its pin map) beside it; the
    text shrinks, then the nets are dropped, until every reference fits into ``area``. Returns the
    drawing and where it ends (y)."""
    x, y, right, bottom = area
    by_ref = assembly.by_ref
    notes = {
        ref: f"pins: page {map_page[ref]}" if ref in map_page else pins.two_pin_nets(assembly, by_ref[ref], view)
        for ref in step.refs
    }
    for size, shown in ((2.8, notes), (2.4, notes), (2.0, notes), (1.7, notes), (2.8, {}), (2.0, {}), (1.5, {})):
        ref_w = max(text_width(r, size, bold=bool(shown)) for r in step.refs) + size * 1.5
        note_w = max((text_width(shown.get(r, ""), size * 0.9) for r in step.refs), default=0.0)
        col_w = max(ref_w + (note_w + size * 0.7 if note_w else 0) + size * 1.2, 16.0)
        cols = max(1, int((right - x + size * 1.2) // col_w))
        rows = math.ceil(len(step.refs) / cols)
        if y + (rows - 1) * size * 1.64 <= bottom and col_w <= right - x + size * 1.2:
            break
    out = []
    for k, ref in enumerate(step.refs):
        cx, cy = x + (k % cols) * col_w, y + (k // cols) * size * 1.64
        cls = ' class="head"' if shown else ""
        out.append(f'<rect class="box" x="{num(cx)}" y="{num(cy - size * 0.93)}" width="{num(size * 1.07)}" '
                   f'height="{num(size * 1.07)}"/>'
                   f'<text{cls} x="{num(cx + size * 1.5)}" y="{num(cy)}" font-size="{num(size)}">{esc(ref)}</text>')  # fmt: skip
        if shown.get(ref):
            out.append(f'<text x="{num(cx + ref_w + size * 0.7)}" y="{num(cy)}" font-size="{num(size * 0.9)}">'
                       f'{esc(shown[ref])}</text>')  # fmt: skip
    return "".join(out), y + (rows - 1) * size * 1.64 + size * 0.3


def pdf_pages(assembly: Assembly, base: Base | None) -> list[str]:
    """Every page of the PDF as a standalone SVG document."""
    pages = title_pages(assembly)
    side_order = list(dict.fromkeys([s.side for s in assembly.steps] + list(asm.SIDES)))
    pages += [overview_page(assembly, side, base) for side in side_order if assembly.side_parts(side)]
    inline: set[str] = set()
    step_panels(assembly, base, inline=inline)  # which maps fit beside their step; the others get pages at the end
    maps, map_index = pins.pin_map_pages(assembly, frozenset(inline))
    first_map = len(pages) + math.ceil(len(assembly.steps) / STEPS_PER_PAGE) + 1
    pages += step_panels(assembly, base, {ref: first_map + i for ref, i in map_index.items()})
    pages += maps + pins.net_pages(assembly)
    total = len(pages)
    return [
        _page(body, number=i, total=total, assembly=assembly, title=title) for i, (body, title) in enumerate(pages, 1)
    ]


def write_pdf(assembly: Assembly, base: Base | None, target: Path, work_dir: Path) -> Path:
    """``target`` (PDF) from :func:`pdf_pages`; the page SVGs stay in ``work_dir``."""
    rsvg = shutil.which("rsvg-convert")
    if rsvg is None:
        msg = "rsvg-convert not found (librsvg): needed for the assembly PDF"
        raise AssemblyError(msg)
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True)
    files = []
    for i, svg in enumerate(pdf_pages(assembly, base), 1):
        page = work_dir / f"page-{i:03d}.svg"
        page.write_text(svg, encoding="utf-8")
        files.append(str(page))
    target.parent.mkdir(parents=True, exist_ok=True)
    result = proc.run([rsvg, "-f", "pdf", "-o", str(target), *files])
    if result.returncode != 0:
        msg = f"rsvg-convert failed: {result.stderr.strip()}"
        raise AssemblyError(msg)
    return target


# --- HTML --------------------------------------------------------------------------


def _html_maps(assembly: Assembly) -> str:
    out = []
    for part in assembly.parts:
        if pins.needs_map(part):
            m = pins.pin_map(assembly, part, interactive=True)
            out.append(f'<svg class="pinmap" data-map="{esc(part.ref)}" viewBox="-1 -1 {num(m.width + 2)} '
                       f'{num(m.height + 2)}" style="max-width:{num(min(m.width, 90) * 6)}px" '
                       f'xmlns="http://www.w3.org/2000/svg">{m.svg}</svg>')  # fmt: skip
    return "".join(out)


def _html_view(assembly: Assembly, side: str, base: Base | None) -> str:
    w, h = 270.0, 270.0 * assembly.height / assembly.width + 16
    area = (9.0, 3.0, w - 4, h - 7)
    view = fit_view(side, assembly.outline, area)
    drawing = draw_side(assembly, view, base, (0, 0, w, h), interactive=True, paper="var(--paper)")
    return (
        f'<svg class="board" data-side="{side}" viewBox="0 0 {num(w)} {num(h)}" xmlns="http://www.w3.org/2000/svg" '
        f'role="img" aria-label="{side} side">{drawing.svg}</svg>'
    )


def render_html(assembly: Assembly, base: Base | None) -> str:
    """The interactive assembly page: one self-contained HTML file (no network)."""
    parts = {
        p.ref: {"value": p.value, "footprint": p.footprint, "side": p.side, "note": p.note, "mpn": p.mpn,
                "lcsc": p.lcsc, "pads": [[pad.number, pad.name, pad.net] for pad in p.pads if pad.number]}
        for p in assembly.parts
    }  # fmt: skip
    steps = [
        {"n": s.number, "side": s.side, "tht": s.rank >= asm.THT_RANK, "category": s.category, "value": s.value,
         "footprint": s.footprint, "mpn": s.mpn, "lcsc": s.lcsc, "refs": list(s.refs), "note": s.note}
        for s in assembly.steps
    ]  # fmt: skip
    data = {
        "board": assembly.name,
        "revision": assembly.revision,
        "parts": parts,
        "steps": steps,
        "summary": _summary_lines(assembly, pdf=False),
        "warnings": assembly.warnings,
        "nets": {net: {"kind": assembly.net_kind(net), "pads": pins.pad_list(pads), "count": len(pads)}
                 for net, pads in assembly.nets.items()},
        "netOrder": list(assembly.nets),
        "beeps": pins.beeps_to(assembly),
    }  # fmt: skip
    views = "".join(_html_view(assembly, side, base) for side in asm.SIDES if assembly.side_parts(side))
    rev = f" rev {assembly.revision}" if assembly.revision else ""
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True).replace("</", "<\\/")
    return (
        HTML_TEMPLATE.replace("__TITLE__", esc(f"{assembly.name}{rev} assembly"))
        .replace("__VIEWS__", views)
        .replace("__MAPS__", _html_maps(assembly))
        .replace("__DATA__", payload)
        .replace("__FONT__", FONT)
    )


HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
:root { --paper: #ffffff; --ink: #161616; --muted: #666; --line: #d6d6d6; --pad: #b9b9b9; --edge: #222;
  --body: #8c8c8c; --hl: #ffb300; --hl-line: #c25e00; --done: #d9d9d9; --mark: #d0021b; --row: #fff6dc;
  --chip: #f0f0f0; --ok: #1d7a35; --gnd: #1c57b8; --supply: #9c36b5; --probe: #00a884; color-scheme: light dark; }
@media (prefers-color-scheme: dark) { :root { --paper: #15171a; --ink: #e8e8e8; --muted: #9a9a9a; --line: #33373c;
  --pad: #5b6066; --edge: #d8d8d8; --body: #80868d; --hl: #ffb300; --hl-line: #ffcf5a; --done: #3a3e44;
  --mark: #ff4d5e; --row: #3a3220; --chip: #25292e; --ok: #4cc26d; --gnd: #5b97f5; --supply: #cc7ae0; --probe: #19e0b0; } }
* { box-sizing: border-box; }
body { margin: 0; background: var(--paper); color: var(--ink); font: 14px/1.4 __FONT__; }
header { padding: 10px 16px; border-bottom: 1px solid var(--line); }
header h1 { font-size: 19px; margin: 0 0 2px; }
header p { margin: 2px 0; color: var(--muted); font-size: 13px; }
.warn { color: var(--mark); }
main { display: grid; grid-template-columns: minmax(320px, 430px) 1fr; height: calc(100vh - 92px); }
main.nets { grid-template-columns: minmax(300px, 380px) 1fr minmax(280px, 360px); }
#nets { overflow: auto; border-left: 1px solid var(--line); padding: 8px 12px; font-size: 13px; }
#nets h2 { font-size: 14px; margin: 12px 0 4px; } #nets h2:first-child { margin-top: 0; }
#nets p { margin: 3px 0; } #nets .muted { color: var(--muted); }
#nets input { font: inherit; width: 100%; padding: 4px 6px; border: 1px solid var(--line); border-radius: 4px;
  background: var(--paper); color: var(--ink); }
.netbtn { font: inherit; font-weight: bold; margin: 2px 4px 2px 0; padding: 1px 8px; border: 1px solid var(--line);
  border-radius: 4px; background: var(--chip); color: var(--ink); cursor: pointer; }
.netbtn.gnd { color: var(--gnd); } .netbtn.supply { color: var(--supply); }
.netbtn.on { outline: 2px solid var(--probe); }
#verdict { padding: 6px 8px; border-radius: 4px; background: var(--chip); border-left: 4px solid var(--line); }
#verdict.same { border-color: var(--ok); } #verdict.via { border-color: var(--hl); }
#verdict.short { border-color: var(--mark); }
svg.pinmap { width: 100%; height: auto; display: none; } svg.pinmap.on { display: block; }
.np { stroke: none; cursor: pointer; } .np.gnd { fill: var(--gnd); } .np.supply { fill: var(--supply); }
.np.signal { fill: var(--pad); }
.np.nc { fill: var(--paper); stroke: var(--muted); stroke-width: 0.15; stroke-dasharray: 0.4 0.3; }
.np.neton { stroke: var(--probe); stroke-width: 0.7; stroke-dasharray: none; }
.np.signal.neton { fill: var(--probe); }
.np.probe { stroke: var(--ink); stroke-width: 0.7; stroke-dasharray: none; }
.net { font-weight: bold; } .net.gnd { fill: var(--gnd); } .net.supply { fill: var(--supply); }
.net.nc { fill: var(--muted); font-weight: normal; font-style: italic; }
.tie { stroke: var(--ok); stroke-width: 0.8; stroke-linecap: round; pointer-events: none; }
.pinline { stroke: var(--muted); stroke-width: 0.12; fill: none; pointer-events: none; }
.mapbody { fill: transparent; stroke: var(--body); stroke-width: 0.16; }
.pinmap .markdot { pointer-events: none; } .pinmap .muted { fill: var(--muted); } .head { font-weight: bold; }
@media (max-width: 1250px) { main.nets { grid-template-columns: minmax(280px, 340px) 1fr; }
  #nets { grid-column: 1 / -1; border-left: 0; border-top: 1px solid var(--line); }
  main.nets { height: auto; } #list { max-height: calc(100vh - 100px); } }
@media (max-width: 860px) { main, main.nets { grid-template-columns: 1fr; height: auto; } #list { max-height: 50vh; } }
#list { overflow: auto; border-right: 1px solid var(--line); }
#views { overflow: auto; padding: 8px 12px; }
.tabs { display: flex; gap: 6px; margin-bottom: 6px; align-items: center; flex-wrap: wrap; }
.tabs button { font: inherit; padding: 4px 12px; border: 1px solid var(--line); background: var(--chip);
  color: var(--ink); border-radius: 4px; cursor: pointer; }
.tabs button.on { background: var(--ink); color: var(--paper); }
.tabs .hint { color: var(--muted); font-size: 13px; }
.progress { margin-left: auto; color: var(--muted); font-size: 13px; }
svg.board { width: 100%; height: auto; max-height: calc(100vh - 150px); display: none; }
svg.board.on { display: block; }
svg text { font-family: __FONT__; fill: var(--ink); }
.kpads { color: var(--pad); } .kedge { color: var(--edge); }
.body { fill: transparent; stroke: var(--body); stroke-width: 0.16; }
.other .body { stroke-dasharray: 0.6 0.5; opacity: 0.6; }
.tp .body { stroke-dasharray: 0.4 0.4; }
.part { cursor: pointer; }
.part:hover .body { stroke: var(--hl-line); stroke-width: 0.4; }
.part.done .body { fill: var(--done); }
.part.hl .body { fill: var(--hl); fill-opacity: 0.6; stroke: var(--hl-line); stroke-width: 0.45; }
.markpad { fill: var(--mark); fill-opacity: 0.75; pointer-events: none; }
.markpad.open { fill: none; stroke: var(--mark); stroke-width: 0.35; }
.mark { stroke: var(--mark); fill: none; stroke-linecap: round; }
.markdot { fill: var(--mark); }
.ref { font-weight: bold; paint-order: stroke; stroke: var(--paper); stroke-width: 0.35; stroke-linejoin: round;
  pointer-events: none; }
.lbl.tp .ref { fill: var(--muted); font-weight: normal; font-style: italic; }
.leader { stroke: var(--muted); stroke-width: 0.16; } .leaderdot { fill: var(--muted); }
.hole { fill: none; stroke: var(--muted); stroke-width: 0.2; }
.dim { stroke: var(--muted); stroke-width: 0.15; fill: none; } .dimtext { fill: var(--muted); }
.halo { paint-order: stroke; stroke: var(--paper); stroke-width: 0.6; }
.side-head { position: sticky; top: 0; background: var(--paper); padding: 6px 12px; font-weight: bold;
  border-bottom: 1px solid var(--line); z-index: 1; }
.step { padding: 6px 12px; border-bottom: 1px solid var(--line); cursor: pointer; }
.step:hover, .step.on { background: var(--row); }
.step.complete .title { color: var(--ok); }
.step .title { font-weight: bold; }
.step .meta { color: var(--muted); font-size: 12px; }
.step .note { color: var(--mark); font-size: 12px; }
.refs { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 4px; }
.refs label { background: var(--chip); border-radius: 3px; padding: 1px 6px 1px 3px; font-size: 13px;
  display: inline-flex; align-items: center; gap: 3px; cursor: pointer; }
.refs label.hover { outline: 2px solid var(--hl-line); }
.refs input { margin: 0; }
#tip { position: fixed; pointer-events: none; background: var(--ink); color: var(--paper); padding: 4px 8px;
  border-radius: 4px; font-size: 13px; display: none; z-index: 5; max-width: 340px; }
.extra { padding: 8px 12px; color: var(--muted); font-size: 13px; }
</style>
</head>
<body>
<header><h1 id="h"></h1><p id="summary"></p><p id="warnings" class="warn"></p></header>
<main>
<div id="list"></div>
<div id="views">
<div class="tabs"><button data-side="top">Top</button><button data-side="bottom">Bottom (seen from below)</button>
<span class="hint" id="hint"></span><span class="progress" id="progress"></span></div>
__VIEWS__
</div>
<div id="nets" hidden>
<h2>Should this beep?</h2>
<p class="muted">Click two pads (drawing or pin map) to compare them.</p>
<p id="verdict">-</p>
<h2>Net</h2>
<div id="railbtns"></div>
<input id="netfind" list="netnames" placeholder="find a net, e.g. GND" aria-label="find a net">
<datalist id="netnames"></datalist>
<div id="netinfo"></div>
<h2>Pins <span class="muted" id="pinref"></span></h2>
<p class="muted" id="pinhint">Click a part or a step. Green bar: same net, a solder bridge there is no short.</p>
<div id="pintext"></div>
__MAPS__
</div>
</main>
<div id="tip"></div>
<script id="data" type="application/json">__DATA__</script>
<script>
(function () {
  "use strict";
  var D = JSON.parse(document.getElementById("data").textContent);
  var KEY = "vibepcb-assembly:" + D.board + ":" + (D.revision || "");
  var checked = {};
  try { checked = JSON.parse(window.localStorage.getItem(KEY) || "{}") || {}; } catch (e) { checked = {}; }
  function save() { try { window.localStorage.setItem(KEY, JSON.stringify(checked)); } catch (e) { /* private mode */ } }
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text; return e; }
  document.getElementById("h").textContent = D.board + (D.revision ? " rev " + D.revision : "") + " - assembly";
  document.getElementById("summary").textContent = D.summary.join(" \\u00b7 ");
  document.getElementById("warnings").textContent = D.warnings.map(function (w) { return "CHECK: " + w; }).join("  ");
  var stepOf = {}, rows = {}, chips = {};
  var list = document.getElementById("list"), lastHead = "";
  D.steps.forEach(function (s) {
    var head = s.tht ? "Through-hole parts (last)" : (s.side === "bottom" ? "Bottom side SMD (seen from below)" : "Top side SMD");
    if (head !== lastHead) { list.appendChild(el("div", "side-head", head)); lastHead = head; }
    var row = el("div", "step"); row.dataset.n = s.n;
    row.appendChild(el("div", "title", s.n + ". " + s.value + "  \\u00d7" + s.refs.length));
    var meta = [s.footprint, s.category, s.side + " side"];
    if (s.lcsc) meta.push("LCSC " + s.lcsc);
    if (s.mpn && s.mpn !== s.value) meta.push("MPN " + s.mpn);
    row.appendChild(el("div", "meta", meta.join(" \\u00b7 ")));
    if (s.note) row.appendChild(el("div", "note", s.note));
    var refs = el("div", "refs");
    s.refs.forEach(function (r) {
      stepOf[r] = s;
      var lab = el("label"); var box = el("input"); box.type = "checkbox"; box.checked = !!checked[r];
      box.addEventListener("click", function (ev) { ev.stopPropagation(); });
      box.addEventListener("change", function () { if (box.checked) checked[r] = 1; else delete checked[r];
        save(); refresh(); });
      lab.appendChild(box); lab.appendChild(document.createTextNode(r));
      lab.addEventListener("mouseenter", function () { hoverRef(r, true); showPins(r); });
      lab.addEventListener("mouseleave", function () { hoverRef(r, false); });
      chips[r] = lab; refs.appendChild(lab);
    });
    row.appendChild(refs);
    row.addEventListener("click", function () { select(s.n); });
    rows[s.n] = row; list.appendChild(row);
  });
  var extra = [];
  Object.keys(D.parts).forEach(function (r) { if (!stepOf[r]) extra.push(r); });
  if (extra.length) list.appendChild(el("div", "extra", "Not assembled: " + extra.join(", ")));
  var current = null;
  // --- nets: which pads belong together, and whether a beep between two pads is a short
  var hasNets = D.netOrder.length > 0, padEls = document.querySelectorAll(".np"), probes = [], netOn = null;
  function padText(pin) {
    var i = pin.indexOf("."), r = pin.slice(0, i), n = pin.slice(i + 1), found = "";
    ((D.parts[r] || {}).pads || []).forEach(function (p) { if (p[0] === n && p[1]) found = " (" + p[1] + ")"; });
    return r + " pad " + n + found;
  }
  function selectNet(net) {
    netOn = net;
    padEls.forEach(function (e) { e.classList.toggle("neton", !!net && e.dataset.net === net); });
    document.querySelectorAll(".netbtn").forEach(function (b) { b.classList.toggle("on", b.dataset.net === net); });
    var box = document.getElementById("netinfo"), info = D.nets[net]; box.textContent = "";
    if (!info) return;
    box.appendChild(el("p", "", net + ": " + info.count + (info.count === 1 ? " pad" : " pads") + ", " +
      (info.kind === "gnd" ? "ground" : info.kind)));
    box.appendChild(el("p", "muted", info.pads));
    (D.beeps[net] || []).forEach(function (b) {
      box.appendChild(el("p", "", "beeps too, no short: " + b[0] + " (via " + b[1] + ")")); });
  }
  function verdict() {
    var v = document.getElementById("verdict"), a = probes[0], b = probes[1];
    v.className = "";
    if (!a) { v.textContent = "-"; return; }
    function name(p) { return padText(p.pin) + ": " + (p.net || "not connected"); }
    if (!b) { v.textContent = name(a) + " - now the second pad"; return; }
    var text = name(a) + "  \u2194  " + name(b) + ". ", via = null;
    if (a.pin === b.pin) { v.className = "same"; v.textContent = text + "Same pin."; return; }
    if (a.net && a.net === b.net) { v.className = "same"; v.textContent = text + "Same net: a beep is correct."; return; }
    (D.beeps[a.net] || []).forEach(function (x) { if (x[0] === b.net) via = x[1]; });
    if (via) { v.className = "via"; v.textContent = text + "Different nets, but joined by " + via +
      " (low ohm): a beep is normal once it is soldered; before that it is a short."; return; }
    v.className = "short"; v.textContent = text + "Different nets: a steady beep is a short.";
  }
  function probe(e) {
    if (probes.length === 2) probes = [];
    probes.push({ pin: e.dataset.pin, net: e.dataset.net });
    padEls.forEach(function (p) {
      p.classList.toggle("probe", probes.some(function (q) { return q.pin === p.dataset.pin; })); });
    selectNet(e.dataset.net); verdict();
  }
  function showPins(r) {
    if (!hasNets || !D.parts[r]) return;
    var mapped = false, box = document.getElementById("pintext"); box.textContent = "";
    document.querySelectorAll("svg.pinmap").forEach(function (m) {
      var on = m.dataset.map === r; m.classList.toggle("on", on); mapped = mapped || on; });
    document.getElementById("pinref").textContent = r;
    if (!mapped) D.parts[r].pads.forEach(function (p) {
      box.appendChild(el("p", "", "pad " + p[0] + (p[1] ? " (" + p[1] + ")" : "") + ": " + (p[2] || "not connected"))); });
  }
  if (hasNets) {
    document.querySelector("main").classList.add("nets");
    document.getElementById("nets").hidden = false;
    D.netOrder.forEach(function (net) {
      var o = el("option"); o.value = net; document.getElementById("netnames").appendChild(o);
      if (D.nets[net].kind === "signal") return;
      var b = el("button", "netbtn " + D.nets[net].kind, net); b.dataset.net = net;
      b.addEventListener("click", function () { selectNet(netOn === net ? null : net); });
      document.getElementById("railbtns").appendChild(b);
    });
    document.getElementById("netfind").addEventListener("input", function (ev) {
      var want = ev.target.value.toLowerCase();
      D.netOrder.forEach(function (net) { if (net.toLowerCase() === want) selectNet(net); });
    });
    padEls.forEach(function (e) {
      e.addEventListener("click", function () { probe(e); });
    });
  }
  function show(side) {
    document.querySelectorAll("svg.board").forEach(function (s) { s.classList.toggle("on", s.dataset.side === side); });
    document.querySelectorAll(".tabs button").forEach(function (b) { b.classList.toggle("on", b.dataset.side === side); });
    document.getElementById("hint").textContent = side === "bottom" ?
      "mirrored: the board turned over left-right" : "";
  }
  function partEls(r) { return document.querySelectorAll('[data-ref="' + r.replace(/"/g, "") + '"]'); }
  function select(n) {
    current = n;
    Object.keys(rows).forEach(function (k) { rows[k].classList.toggle("on", +k === n); });
    document.querySelectorAll(".hl").forEach(function (e) { e.classList.remove("hl"); });
    var s = D.steps[n - 1]; if (!s) return;
    s.refs.forEach(function (r) { partEls(r).forEach(function (e) { e.classList.add("hl"); }); });
    show(s.side); showPins(s.refs[0]);
  }
  function refresh() {
    var done = 0, total = 0;
    D.steps.forEach(function (s) {
      var all = true;
      s.refs.forEach(function (r) { total++; if (checked[r]) done++; else all = false;
        partEls(r).forEach(function (e) { if (e.classList.contains("part")) e.classList.toggle("done", !!checked[r]); }); });
      rows[s.n].classList.toggle("complete", all);
    });
    document.getElementById("progress").textContent = done + " / " + total + " soldered";
  }
  var tip = document.getElementById("tip");
  function hoverRef(r, on) {
    if (chips[r]) chips[r].classList.toggle("hover", on);
    partEls(r).forEach(function (e) { if (e.classList.contains("part")) e.querySelector(".body").style.strokeWidth = on ? "0.6" : ""; });
  }
  document.querySelectorAll("svg.board .part").forEach(function (g) {
    var r = g.dataset.ref, p = D.parts[r];
    function tipText(pad) {
      var s = stepOf[r];
      tip.textContent = (pad ? padText(pad.dataset.pin) + " = " + (pad.dataset.net || "not connected") + " \u00b7 " : "") + r + ": " + (p ? p.value + " \\u00b7 " + p.footprint : "") + (s ? " \\u00b7 step " + s.n : " \\u00b7 not assembled") +
        (p && p.note ? " \\u00b7 " + p.note : "");
    }
    g.querySelectorAll(".np").forEach(function (e) {
      e.addEventListener("mouseenter", function () { tipText(e); });
      e.addEventListener("mouseleave", function () { tipText(null); });
    });
    g.addEventListener("mouseenter", function () {
      hoverRef(r, true); tipText(null);
      var s = stepOf[r];
      tip.style.display = "block";
      if (s && rows[s.n]) rows[s.n].scrollIntoView({block: "nearest"});
    });
    g.addEventListener("mousemove", function (ev) { tip.style.left = (ev.clientX + 14) + "px"; tip.style.top = (ev.clientY + 12) + "px"; });
    g.addEventListener("mouseleave", function () { hoverRef(r, false); tip.style.display = "none"; });
    g.addEventListener("click", function () { var s = stepOf[r]; if (s) { select(s.n); rows[s.n].scrollIntoView({block: "center"}); } showPins(r); });
  });
  document.querySelectorAll(".tabs button").forEach(function (b) { b.addEventListener("click", function () { show(b.dataset.side); }); });
  refresh();
  if (D.steps.length) select(D.steps[0].n); else show("top");
})();
</script>
</body>
</html>
"""


def write(
    pcb: Path,
    out_dir: Path,
    work_dir: Path,
    *,
    circuit_json: Path | None = None,
    bom_csv: Path | None = None,
    rails: Iterable[str] = (),
) -> list[Path]:
    """``<stem>-assembly.pdf`` and ``<stem>-assembly.html`` of the board ``pcb`` into ``out_dir``
    (page SVGs in ``work_dir``); ``rails``: supply nets from ``intent.toml``."""
    assembly = asm.collect(pcb, pcb.with_suffix(".kicad_sch"), circuit_json=circuit_json, bom_csv=bom_csv, rails=rails)
    base = kicad_base(pcb)
    out_dir.mkdir(parents=True, exist_ok=True)
    pdf = write_pdf(assembly, base, out_dir / f"{pcb.stem}-assembly.pdf", work_dir)
    page = out_dir / f"{pcb.stem}-assembly.html"
    page.write_text(render_html(assembly, base), encoding="utf-8")
    return [pdf, page]
