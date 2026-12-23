"""Pin and net information of the assembly documents: what is GND, is this beep a short or just the same net?

``pin_map``: one part enlarged, every pad with its number, pin name and net, GND / supply pads coloured and
neighbouring pads of the same net tied by a green bar (a solder bridge there is harmless). ``pin_map_pages`` packs
the maps of all parts with three or more pins onto PDF pages, ``net_pages`` lists every net with its pads and the
nets a continuity tester beeps to through a low-ohm part. A board without net data (``pcb guide``) gets none of it.
"""

from __future__ import annotations

import itertools
import math
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from vibepcb.output import assembly as asm
from vibepcb.output.assembly_svg import (
    FOOTER_H,
    MARGIN,
    PAGE_H,
    PAGE_W,
    View,
    esc,
    num,
    poly,
    text_lines,
    text_width,
    wrap,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from vibepcb.output.assembly import Assembly, Box, Pad, Part, Point

TEXT = 2.1  # mm: pin labels
LINE = 2.5  # mm: distance of two pin labels
MAP_MIN, MAP_MAX = 13.0, 48.0  # mm: longest side of the enlarged part
GAP = 6.0  # mm between two maps on a page
KIND_TEXT = {"gnd": "ground", "supply": "supply", "signal": "signal"}


def has_nets(assembly: Assembly) -> bool:
    return any(pad.net for part in assembly.parts for pad in part.pads)


def net_text(assembly: Assembly, net: str, ref: str = "") -> str:
    """How a net is written: its name; an unnamed net (``Net-(D1-Pad1)``) by the parts it goes to from ``ref``."""
    if not net:
        return "not connected"
    if not asm.ANONYMOUS_NET.match(net):
        return net
    others = list(dict.fromkeys(r for r, _ in assembly.nets.get(net, []) if r != ref))
    return "to " + "+".join(others) if ref and others else net


def pad_shape(pad: Pad, view: View) -> list[Point]:
    """The pad's outline on the page: its rectangle, a stadium for round / oval pads."""
    corners = [view.page(x, y) for x, y in pad.corners]
    if not pad.round:
        return corners
    (ax, ay), (bx, by), _, (dx, dy) = corners
    cx, cy = view.page(pad.x, pad.y)
    u, v = (bx - ax, by - ay), (dx - ax, dy - ay)
    lu, lv = math.hypot(*u) or 1.0, math.hypot(*v) or 1.0
    u, v, lu, lv = (u, v, lu, lv) if lu >= lv else (v, u, lv, lu)  # u: the long axis
    r, straight = lv / 2, (lu - lv) / 2
    out = []
    for i in range(24):
        a = 2 * math.pi * (i + 0.5) / 24
        s, t = r * math.cos(a), r * math.sin(a)
        s += straight if s > 0 else -straight
        out.append((cx + u[0] / lu * s + v[0] / lv * t, cy + u[1] / lu * s + v[1] / lv * t))
    return out


def pads_svg(assembly: Assembly, part: Part, view: View, *, interactive: bool = False, only_tht: bool = False) -> str:
    """The pads of a part coloured by net kind (``.np`` + ``gnd`` / ``supply`` / ``signal`` / ``nc``); interactive:
    with the pad and net as data attributes for the page's script."""
    out = []
    for pad in part.pads:
        if not pad.number or (only_tht and not pad.tht):
            continue
        cls = f"np {assembly.net_kind(pad.net)}"
        shape = poly(pad_shape(pad, view), cls)
        if interactive:
            data = f' data-pin="{esc(f"{part.ref}.{pad.number}")}" data-net="{esc(pad.net)}"'
            shape = shape.replace("/>", f"{data}/>")
        out.append(shape)
    return "".join(out)


# --- one part, enlarged ------------------------------------------------------------


@dataclass(frozen=True)
class PinMap:
    ref: str
    svg: str  # in its own frame: 0, 0 is the top left corner
    width: float
    height: float


def needs_map(part: Part) -> bool:
    """Parts with three or more pins; two-pin parts have their nets in the step's checklist."""
    return len({p.number for p in part.pads if p.number}) >= 3 and any(p.net for p in part.pads)


def map_side(part: Part) -> str:
    """The side a part is soldered from: through-hole parts on the side opposite the body."""
    return part.side if not part.tht else "top" if part.side == "bottom" else "bottom"


def _sides(pads: Sequence[Pad], boxes: dict[int, Box]) -> dict[str, list[int]]:
    """``left / right / top / bottom / inside`` -> indices into ``pads``: the edge of the pad field each lies on (a
    corner pad belongs to the edge with more pads)."""
    x0, y0 = min(b[0] for b in boxes.values()), min(b[1] for b in boxes.values())
    x1, y1 = max(b[2] for b in boxes.values()), max(b[3] for b in boxes.values())
    near = 0.4
    on: dict[str, set[int]] = {"left": set(), "right": set(), "top": set(), "bottom": set()}
    for i, b in boxes.items():
        for side, distance in (("left", b[0] - x0), ("right", x1 - b[2]), ("top", b[1] - y0), ("bottom", y1 - b[3])):
            if distance <= near:
                on[side].add(i)
    out: dict[str, list[int]] = {side: [] for side in (*on, "inside")}
    for i in range(len(pads)):
        if i in boxes:
            candidates = [side for side in on if i in on[side]]
            out[max(candidates, key=lambda s: len(on[s])) if candidates else "inside"].append(i)
    return out


def _spread(wanted: list[float], gap: float) -> list[float]:
    """Ascending positions close to ``wanted`` (ascending), at least ``gap`` apart: clusters centred on their pads."""
    clusters: list[list[float]] = []  # sum of (wanted - offset), count
    for i, w in enumerate(wanted):
        clusters.append([w - i * gap, 1])
        while len(clusters) > 1 and clusters[-2][0] / clusters[-2][1] > clusters[-1][0] / clusters[-1][1]:
            total, count = clusters.pop()
            clusters[-1][0] += total
            clusters[-1][1] += count
    out: list[float] = []
    for total, count in clusters:
        out += [total / count + (len(out) + k) * gap for k in range(int(count))]
    return out


def pin_label(assembly: Assembly, part: Part, pad: Pad) -> tuple[str, str]:
    """``(number + pin name, net)``; the pin name is left out when it is the net's name."""
    net = net_text(assembly, pad.net, part.ref)
    name = pad.name if pad.name.lower() != net.lower() else ""
    return f"{pad.number} {name}".strip(), net


def pin_map(assembly: Assembly, part: Part, *, interactive: bool = False) -> PinMap:
    """The part enlarged as seen from the side it is soldered on (bottom: mirrored, as in the drawings)."""
    side = map_side(part)
    unit = View(side, 1.0, assembly.outline, 0.0, 0.0)
    boxes = {i: unit.box(p.corners) for i, p in enumerate(part.pads) if p.number}
    sides = _sides(part.pads, boxes)
    extent = unit.box([*part.outline, *(c for p in part.pads for c in p.corners)])
    longest = max(extent[2] - extent[0], extent[3] - extent[1])
    pitches = [math.inf]
    for name in ("left", "right", "top", "bottom"):
        k = 1 if name in ("left", "right") else 0
        at = sorted((boxes[i][k] + boxes[i][k + 2]) / 2 for i in sides[name])
        pitches += [b - a for a, b in itertools.pairwise(at) if b - a > 0.05]
    scale = min(max(LINE / min(pitches), MAP_MIN / longest), MAP_MAX / longest)
    view = View(side, scale, assembly.outline, 0.0, 0.0)
    x0, y0, x1, y1 = view.box([*part.outline, *(c for p in part.pads for c in p.corners)])
    out = [poly((view.page(x, y) for x, y in part.outline), "mapbody"),
           pads_svg(assembly, part, view, interactive=interactive)]  # fmt: skip
    for a, b in asm.bridges(part):
        (ax, ay), (bx, by) = view.page(a.x, a.y), view.page(b.x, b.y)
        out.append(f'<line class="tie" x1="{num(ax)}" y1="{num(ay)}" x2="{num(bx)}" y2="{num(by)}"/>')
    if part.mark is not None and (first := part.pad(part.mark.pad)) is not None:
        px, py = view.page(first.x, first.y)
        out.append(f'<circle class="markdot" cx="{num(px)}" cy="{num(py)}" r="0.8"/>')
    covered = [(x0, y0, x1, y1)]
    for name in ("left", "right", "top", "bottom"):
        upright = name in ("left", "right")
        k = 1 if upright else 0
        members = sorted(sides[name], key=lambda i: view.page(part.pads[i].x, part.pads[i].y)[k])
        spots = _spread([view.page(part.pads[i].x, part.pads[i].y)[k] for i in members], LINE)
        for i, spot in zip(members, spots, strict=True):
            svg, box = _pin_text(assembly, part, part.pads[i], view, name, spot, (x0, y0, x1, y1))
            out.append(svg)
            covered.append(box)
    left, top = min(b[0] for b in covered), min(b[1] for b in covered)
    right, bottom = max(b[2] for b in covered), max(b[3] for b in covered)
    width = max(right - left, 34.0)
    title = part.ref
    sub = part.value if part.value != part.ref else ""
    if part.tht:
        sub += f" - seen from the solder side ({side})"
    inside: dict[str, list[str]] = {}
    for i in sides["inside"]:
        label, net = pin_label(assembly, part, part.pads[i])
        inside.setdefault(net, []).append(label)
    notes = [f"inside: {number_ranges(labels)} = {net}" for net, labels in inside.items()]
    sub_lines = wrap(sub, TEXT, width) if sub else []
    note_lines = [line for n in notes for line in wrap(n, TEXT, width)]
    head = 4.6 + len(sub_lines) * TEXT * 1.3
    dx, dy = -left + (width - (right - left)) / 2, head + 1.0 - top
    body_h = head + 1.0 + bottom - top
    svg = (
        f'<text class="head" x="0" y="3.2" font-size="3.4">{esc(title)}</text>'
        f"{text_lines(0, 6.4, sub_lines, TEXT, 'muted')}"
        f'<g transform="translate({num(dx)} {num(dy)})">{"".join(out)}</g>'
        f"{text_lines(0, body_h + TEXT * 1.3, note_lines, TEXT)}"
    )
    return PinMap(part.ref, svg, width, body_h + len(note_lines) * TEXT * 1.3 + 1.0)


def _pin_text(
    assembly: Assembly, part: Part, pad: Pad, view: View, side: str, spot: float, body: Box
) -> tuple[str, Box]:
    """A pin's label beside the body at ``spot`` along the edge, its line to the pad, and the label's box."""
    label, net = pin_label(assembly, part, pad)
    width = text_width(f"{label} ", TEXT) + text_width(net, TEXT, bold=True)
    kind = assembly.net_kind(pad.net)
    px, py = view.page(pad.x, pad.y)
    x0, y0, x1, y1 = body
    out, base = 3.0, TEXT * 0.36
    if side in ("left", "right"):
        edge, sign = (x0, -1) if side == "left" else (x1, 1)
        end = (edge + sign * out, spot)
        bend = (edge + sign * 0.6, py)
        tx, ty, anchor, turn = end[0] + sign * 0.5, spot + base, "end" if sign < 0 else "start", ""
        box = (min(tx, tx + sign * width), spot - LINE / 2, max(tx, tx + sign * width), spot + LINE / 2)
    else:
        edge, sign = (y0, -1) if side == "top" else (y1, 1)
        end = (spot, edge + sign * out)
        bend = (px, edge + sign * 0.6)
        tx, ty = spot + base, end[1] + sign * 0.5
        anchor, turn = "start" if sign < 0 else "end", f' transform="rotate(-90 {num(tx)} {num(ty)})"'
        box = (spot - LINE / 2, min(ty, ty + sign * width), spot + LINE / 2, max(ty, ty + sign * width))
    svg = (
        f'<path class="pinline" d="M{num(px)} {num(py)}L{num(bend[0])} {num(bend[1])}L{num(end[0])} {num(end[1])}"/>'
        f'<text x="{num(tx)}" y="{num(ty)}" font-size="{num(TEXT)}" text-anchor="{anchor}"{turn}>{esc(label)} '
        f'<tspan class="net {kind}">{esc(net)}</tspan></text>'
    )
    return svg, box


def number_ranges(labels: list[str]) -> str:
    """``42, 43, 44, EP`` -> ``42-44, EP``."""
    out: list[str] = []
    run: list[int] = []

    def flush() -> None:
        if run:
            out.append(str(run[0]) if len(run) == 1 else f"{run[0]}-{run[-1]}")
            run.clear()

    for label in labels:
        if label.isdigit() and (not run or int(label) == run[-1] + 1):
            run.append(int(label))
            continue
        flush()
        if label.isdigit():
            run.append(int(label))
        else:
            out.append(label)
    flush()
    return ", ".join(dict.fromkeys(out))


# --- PDF pages ---------------------------------------------------------------------


def net_legend(x: float, y: float, *, ties: bool = False) -> str:
    """The pad colours, one row (page mm)."""
    s, out = 2.4, []
    for kind, text in (("gnd", "GND pad"), ("supply", "supply pad"), ("signal", "signal pad"), ("nc", "not connected")):
        out.append(f'<rect class="np {kind}" x="{num(x)}" y="{num(y - 1.9)}" width="3" height="2.2"/>')
        out.append(f'<text x="{num(x + 3.8)}" y="{num(y)}" font-size="{s}">{text}</text>')
        x += 3.8 + text_width(text, s) + 4
    if ties:
        text = "same net: solder bridge is no short"
        out.append(f'<line class="tie" x1="{num(x)}" y1="{num(y - 0.8)}" x2="{num(x + 4)}" y2="{num(y - 0.8)}"/>')
        out.append(f'<text x="{num(x + 5)}" y="{num(y)}" font-size="{s}">{text}</text>')
    return "".join(out)


def mapped_parts(assembly: Assembly) -> list[Part]:
    """The parts with a pin map, in assembly order."""
    by_ref = assembly.by_ref
    return [by_ref[ref] for step in assembly.steps for ref in step.refs if needs_map(by_ref[ref])]


def pack(maps: Sequence[PinMap], area: Box, scale: float = 1.0) -> str | None:
    """The maps in rows inside ``area`` (page mm), None when they don't fit."""
    x0, y0, x1, y1 = area
    x, y, row, out = x0, y0, 0.0, []
    for m in maps:
        w, h = m.width * scale, m.height * scale
        if x > x0 and x + w > x1:
            x, y, row = x0, y + row + GAP * scale, 0.0
        if x + w > x1 or y + h > y1:
            return None
        out.append(f'<g transform="translate({num(x)} {num(y)}) scale({num(scale)})">{m.svg}</g>')
        x, row = x + w + GAP * scale, max(row, h)
    return "".join(out)


def pin_map_pages(
    assembly: Assembly, skip: frozenset[str] = frozenset()
) -> tuple[list[tuple[str, str]], dict[str, int]]:
    """Pages of pin maps (rows filled left to right, in assembly order) and ``ref -> index of its page``.
    ``skip``: the parts whose map is on their step's panel."""
    top, bottom, right = MARGIN + 13.0, PAGE_H - MARGIN - FOOTER_H, PAGE_W - MARGIN
    head = (f'<text class="head" x="{MARGIN}" y="{MARGIN + 3}" font-size="4">Pins and nets</text>'
            f'<text class="muted" x="{MARGIN + 34}" y="{MARGIN + 3}" font-size="2.5">parts with 3 or more pins whose '
            "map does not fit beside their step; turned as on the drawings (bottom side seen from below); pad number, "
            f"pin name, net in bold</text>{net_legend(MARGIN, MARGIN + 8, ties=True)}")  # fmt: skip
    pages: list[list[str]] = []
    page_of: dict[str, int] = {}
    x, y, row = MARGIN, top, 0.0
    for part in mapped_parts(assembly):
        if part.ref in skip:
            continue
        m = pin_map(assembly, part)
        fit = min(1.0, (bottom - top) / m.height, (right - MARGIN) / m.width)
        w, h = m.width * fit, m.height * fit
        if x > MARGIN and x + w > right:
            x, y, row = MARGIN, y + row + GAP, 0.0
        if not pages or y + h > bottom:
            pages.append([head])
            x, y, row = MARGIN, top, 0.0
        shrink = f" scale({num(fit)})" if fit < 1 else ""
        pages[-1].append(f'<g transform="translate({num(x)} {num(y)}){shrink}">{m.svg}</g>')
        page_of[part.ref] = len(pages) - 1
        x, row = x + w + GAP, max(row, h)
    return [("".join(p), "pins and nets") for p in pages], page_of


def pad_list(pads: Sequence[tuple[str, str]]) -> str:
    """``C1.2, U5.1/2/42-65``."""
    by_ref: dict[str, list[str]] = {}
    for ref, number in pads:
        by_ref.setdefault(ref, []).append(number)
    return ", ".join(
        f"{ref}.{number_ranges(numbers).replace(', ', '/')}"
        for ref, numbers in sorted(by_ref.items(), key=lambda it: asm.natural_key(it[0]))
    )


def beeps_to(assembly: Assembly) -> dict[str, list[tuple[str, str]]]:
    """``net -> (other net, parts on the way)`` for every net reached through low-ohm parts only."""
    graph: dict[str, list[tuple[str, str]]] = {}
    for a, b, ref in assembly.low_ohm_links():
        graph.setdefault(a, []).append((b, ref))
        graph.setdefault(b, []).append((a, ref))
    out: dict[str, list[tuple[str, str]]] = {}
    for start in graph:
        way = {start: ""}
        queue = [start]
        for net in queue:
            for other, ref in graph[net]:
                if other not in way:
                    way[other] = f"{way[net]}+{ref}".strip("+")
                    queue.append(other)
        out[start] = [(net, refs) for net, refs in way.items() if net != start]
    return out


NET_COLS = (
    ("Net", 44.0),
    ("Kind", 16.0),
    ("Pads", 10.0),
    ("Connected pads (part.pad)", 151.0),
    ("Beeps too: no short", 60.0),
)
NET_INTRO = (
    "Measuring for shorts (board unpowered): a beep between two pads of the same net is correct. A beep between two "
    "different nets is a short, unless the last column names the other net: those are joined by a low-ohm part "
    "(inductor, shunt, fuse) once it is soldered.",
    "Before the first power-up: no steady beep between a supply net and GND (a short chirp is the capacitors "
    "charging).",
)  # fmt: skip


def net_pages(assembly: Assembly) -> list[tuple[str, str]]:
    """The net list: every net with its pads and what else beeps; grounds and supplies first."""
    size, bottom = 2.2, PAGE_H - MARGIN - FOOTER_H
    beeps = beeps_to(assembly)
    pages: list[tuple[str, str]] = []
    body: list[str] = []
    y = 0.0

    def start() -> float:
        body.clear()
        more = " (cont.)" if pages else ""
        body.append(f'<text class="head" x="{MARGIN}" y="{MARGIN + 3}" font-size="4">Nets{more}</text>')
        at = MARGIN + 8.0
        if not pages:
            for paragraph in NET_INTRO:
                lines = wrap(paragraph, 2.6, PAGE_W - 2 * MARGIN)
                body.append(text_lines(MARGIN, at, lines, 2.6))
                at += len(lines) * 2.6 * 1.35
        body.append(f'<rect x="{MARGIN}" y="{num(at - 1)}" width="{num(PAGE_W - 2 * MARGIN)}" height="{num(size * 1.9)}" '
                    'fill="#e8e8e8"/>')  # fmt: skip
        x = MARGIN
        for name, w in NET_COLS:
            body.append(
                f'<text class="head" x="{num(x + 0.8)}" y="{num(at - 1 + size * 1.35)}" font-size="{size}">{name}</text>'
            )
            x += w
        return at - 1 + size * 1.9

    for net, pads in assembly.nets.items():
        kind = assembly.net_kind(net)
        also = ", ".join(f"{other} (via {refs})" for other, refs in beeps.get(net, []))
        shown = re.sub(r"^Net-\((.*)\)$", r"unnamed (\1)", net)
        cells = [shown, KIND_TEXT[kind], str(len(pads)), pad_list(pads), also]
        lines = [wrap(c, size, w - 1.6, bold=i == 0) for i, (c, (_, w)) in enumerate(zip(cells, NET_COLS, strict=True))]
        height = max(len(c) for c in lines) * size * 1.25 + 1.2
        if not body or y + height > bottom:
            if body:
                pages.append(("".join(body), "nets"))
            y = start()
        x = MARGIN
        for i, (cell, (_, w)) in enumerate(zip(lines, NET_COLS, strict=True)):
            body.append(text_lines(x + 0.8, y + size * 1.1, cell, size, f"net {kind}" if i == 0 else "", lead=1.25))
            x += w
        y += height
        body.append(f'<line class="rule" x1="{MARGIN}" y1="{num(y)}" x2="{num(PAGE_W - MARGIN)}" y2="{num(y)}"/>')
    if body:
        pages.append(("".join(body), "nets"))
    return pages


# --- step checklist ----------------------------------------------------------------


def two_pin_nets(assembly: Assembly, part: Part, view: View) -> str:
    """The nets of a two-pin part: polarised ``K VIN, A GND``, else in reading order on the drawing: ``VBUS | GND``
    (left | right) or ``VBUS / GND`` (upper / lower)."""
    pads = list({p.number: p for p in part.pads if p.number}.values())
    if len(pads) != 2 or not any(p.net for p in pads):
        return ""
    text = {p.number: net_text(assembly, p.net, part.ref) for p in pads}
    if part.mark is not None and part.mark.kind in ("cathode", "plus"):
        first, second = ("K", "A") if part.mark.kind == "cathode" else ("+", "-")
        pads.sort(key=lambda p: p.number != part.mark.pad if part.mark else False)
        return f"{first} {text[pads[0].number]}, {second} {text[pads[1].number]}"
    (ax, ay), (bx, by) = (view.page(p.x, p.y) for p in pads)
    sideways = abs(ax - bx) >= abs(ay - by)
    pads.sort(key=lambda p: view.page(p.x, p.y)[0 if sideways else 1])
    return (" | " if sideways else " / ").join(text[p.number] for p in pads)
