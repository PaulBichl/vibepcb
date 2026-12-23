"""Assembly guides without a KiCad board: from a BOM, a pick-and-place file, board renders and the schematic.

A *kit* is a folder with whatever the board's maker handed over (any EDA tool: Altium, KiCad, EasyEDA, Eagle) and
an ``assembly.toml`` that ties it together::

    [board]
    name = "widget"            # title (default: the folder name)
    revision = "B"
    size = [50, 40]            # mm; not needed with gerbers (the Edge.Cuts / outline layer gives it)
    origin = [0, 0]            # pick-and-place coordinates of the board's lower-left corner (without gerbers)

    [sources]                  # paths relative to the kit folder
    bom = "widget-bom.csv"     # CSV (comma / semicolon / tab), any EDA's column names
    cpl = "widget-cpl.csv"     # pick-and-place: CSV or KiCad .pos; x / y in mm or mil, y up
    gerbers = "widget-gerbers.zip"  # optional: board outline in the pick-and-place frame
    schematic = "widget.kicad_sch"  # optional: KiCad schematic -> pin names (diode K / A, capacitor +)
    bottom_rotation = "as-is"  # how the CPL states bottom-side rotations: as-is | negate | 180-minus
    footprints = "ipc"         # zero orientation of the source's footprints: ipc (KiCad, Altium IPC) | easyeda

    [images.top]               # renders / photos, used as the drawing base
    file = "top.png"
    board_px = [207, 189, 1361, 988]  # the board's box in the picture (PNG: detected when left out)
    [images.bottom]
    file = "bottom.png"
    mirrored = true            # the picture shows the bottom as seen from below (the default)

    [part.D1]                  # per part: corrections and what the files don't say
    cathode = "2"              # polarity: cathode / plus / pin1 = the pad number of the mark
    source = "schematic p.1: D1 pin 2 = K"
    verified = true            # the mark was compared with the render / silkscreen
    # at = [12.5, 30.0]        # position (pick-and-place frame, mm) when the CPL lacks the part
    # px = [640, 410]          # ... or in pixels of this side's picture
    # side = "top"  rotation = 90  package = "SOD-123"  anchor = "pin1"  dnp = true  note = "..."
    # zero = 90                # this footprint's zero orientation against IPC (pin 1 on the wrong corner)

    [package."MyConn_8P"]      # footprints that :mod:`vibepcb.output.packages` does not recognise
    family = "row"  pins = 8  pitch = 2.0  rows = 1  tht = true  body = [4, 18]
    offset = [0, -2]           # pad field centre from the part origin (IPC frame, before the rotation)

:func:`load` turns it into an :class:`~vibepcb.output.assembly.Assembly` (synthetic pads from the package, so the
hand-soldering order and the polarity rules are the same as for a KiCad board) and a drawing base made of the
pictures. :func:`check_images` renders what the agent (and a person) must look at before trusting the guide:
the parts drawn over each picture, and one tile per polarity mark.
"""

from __future__ import annotations

import csv
import fnmatch
import html
import io
import math
import os
import re
import shutil
import tomllib
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from vibepcb.core import proc, sexpr
from vibepcb.output import assembly as asm
from vibepcb.output import assembly_draw as draw
from vibepcb.output import assembly_svg as prim
from vibepcb.output import images, packages

if TYPE_CHECKING:
    from collections.abc import Callable

    from vibepcb.output.assembly import Assembly, Box, Part

SPEC = "assembly.toml"
OUT = "guide"  # output folder inside the kit
UNKNOWN_SIZE = (2.0, 2.0)
POLARITY_KEYS = ("cathode", "plus", "pin1")
PART_KEYS = {"at", "px", "side", "rotation", "zero", "package", "anchor", "dnp", "note", "value", "verified", "source",
             "mpn", "lcsc", *POLARITY_KEYS}  # fmt: skip
CAP_POLARISED = re.compile(r"(?<![A-Z])(CP|ELEC|TANT|RADIAL|EIA-?\d{4}|CASE-?[A-E]|SMD,\s*D\d)(?![a-z])", re.IGNORECASE)

# column names of the EDA tools' BOM / pick-and-place exports (lower case, spaces and punctuation removed)
COLUMNS = {
    "ref": ("designator", "designators", "reference", "references", "ref", "refs", "refdes", "part", "parts",
            "partdesignator", "component", "name"),
    "value": ("comment", "value", "val", "partvalue", "description"),
    "footprint": ("footprint", "package", "pattern", "case", "casepackage", "footprintname", "packagereference",
                  "pcbfootprint"),
    "mpn": ("mpn", "manufacturerpartnumber", "mfrpartnumber", "mfrpart", "manufacturerpart", "partnumber",
            "manufacturerpartnumber1", "mfrpn", "mfgpn"),
    "lcsc": ("lcsc", "lcscpart", "lcscpartnumber", "jlcpcbpart", "jlcpcbpartnumber", "supplierpart",
             "supplierpartnumber", "lcscpartno"),
    "dnp": ("dnp", "donotpopulate", "donotplace", "fitted", "populate", "dnf", "exclude"),
    "x": ("midx", "centerx", "centrex", "posx", "x", "refx", "centerxmm", "midxmm", "xmm", "locationx"),
    "y": ("midy", "centery", "centrey", "posy", "y", "refy", "centerymm", "midymm", "ymm", "locationy"),
    "rotation": ("rotation", "rot", "angle", "orientation"),
    "side": ("layer", "side", "tb", "placement", "mirror"),
}  # fmt: skip


class KitError(ValueError):
    """The kit is incomplete or a file could not be read."""


@dataclass(frozen=True)
class BomLine:
    refs: tuple[str, ...]
    value: str
    footprint: str
    mpn: str = ""
    lcsc: str = ""
    dnp: bool = False


@dataclass(frozen=True)
class Placement:
    ref: str
    x: float  # pick-and-place frame, mm, y up
    y: float
    rotation: float
    side: str
    value: str = ""
    footprint: str = ""


@dataclass(frozen=True)
class KitImage:
    file: Path
    board_px: tuple[float, float, float, float]
    pixels: tuple[int, int]
    mirrored: bool  # bottom picture seen from below


@dataclass
class Kit:
    root: Path
    assembly: Assembly
    base: draw.Base
    images: dict[str, KitImage]
    problems: list[str] = field(default_factory=list)  # errors: no guide until they are fixed
    packages: dict[str, str] = field(default_factory=dict)  # ref -> what the package was recognised as

    @property
    def out(self) -> Path:
        return self.root / OUT


# --- tables ------------------------------------------------------------------------


def _key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _decode(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-16", "cp1252"):
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        if "\x00" not in text:
            return text
    return raw.decode("latin-1")


def read_table(path: Path) -> list[dict[str, str]]:
    """Rows of a BOM / pick-and-place file as ``{column kind: value}`` (kinds: :data:`COLUMNS`).

    CSV with any delimiter, title lines before the header (Altium) skipped, KiCad ``.pos`` (``# Ref Val ...``
    header, whitespace columns)."""
    text = _decode(path)
    lines = text.splitlines()
    if any(line.startswith("# Ref") for line in lines):  # KiCad .pos (ASCII)
        header = next(line for line in lines if line.startswith("# Ref"))[1:].split()
        rows = [line.split() for line in lines if line.strip() and not line.startswith("#")]
        return [_map(header, row) for row in rows if len(row) >= len(header)]
    refs = {_key(c) for c in COLUMNS["ref"]}
    for delimiter in (",", ";", "\t"):  # the delimiter whose header row names a designator column
        table = list(csv.reader(io.StringIO(text), delimiter=delimiter))
        for i, row in enumerate(table[:40]):
            if len(row) >= 2 and any(_key(cell) in refs for cell in row):
                return [_map(row, r) for r in table[i + 1 :] if any(c.strip() for c in r)]
    msg = f"{path.name}: no designator / reference column found"
    raise KitError(msg)


def _map(header: list[str], row: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    keys = [re.sub(r"(mm|mil|inch)$", "", _key(h)) or _key(h) for h in header]  # Center-X(mil) -> centerx
    for kind, names in COLUMNS.items():
        for name in names:  # the first matching name wins (designator before part)
            if name in keys:
                i = keys.index(name)
                if i < len(row):
                    out[kind] = row[i].strip()
                    if kind == "dnp":
                        out["dnp_column"] = name
                break
    return out


def _refs(text: str) -> list[str]:
    """``R1, R2`` / ``R1 R2`` / ``R1-R4`` (a range of the same prefix)."""
    out: list[str] = []
    for token in re.split(r"[,;\s]+", text):
        if m := re.fullmatch(r"([A-Za-z_]+)(\d+)-(?:\1)?(\d+)", token):
            out += [f"{m[1]}{i}" for i in range(int(m[2]), int(m[3]) + 1)]
        elif token:
            out.append(token)
    return out


def _truthy_dnp(kind: str, value: str) -> bool:
    v = value.strip().lower()
    if kind in ("fitted", "populate"):
        return v in ("no", "n", "false", "0", "not fitted", "dnp")
    return v not in ("", "no", "n", "false", "0", "fitted")


def read_bom(path: Path) -> list[BomLine]:
    lines = []
    for row in read_table(path):
        refs = _refs(row.get("ref", ""))
        if not refs:
            continue
        dnp = _truthy_dnp(row["dnp_column"], row["dnp"]) if "dnp" in row else False
        lines.append(BomLine(tuple(refs), row.get("value", ""), row.get("footprint", ""), row.get("mpn", ""),
                             row.get("lcsc", ""), dnp))  # fmt: skip
    return lines


def _length(text: str, default_unit: str) -> float:
    m = re.fullmatch(r"\s*([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)\s*(mm|mil|in|inch)?\s*", text)
    if not m:
        msg = f"not a length: {text!r}"
        raise KitError(msg)
    unit = m[2] or default_unit
    return float(m[1]) * {"mm": 1.0, "mil": 0.0254, "in": 25.4, "inch": 25.4}[unit]


def _side(text: str) -> str:
    v = text.strip().lower()
    return "bottom" if v in ("b", "bot", "bottom", "back", "b.cu", "bottomlayer", "bottom layer", "yes") else "top"


def read_cpl(path: Path, units: str = "mm") -> dict[str, Placement]:
    out = {}
    for row in read_table(path):
        ref = row.get("ref", "")
        if not ref or "x" not in row or "y" not in row:
            continue
        rot = row.get("rotation", "0") or "0"
        out[ref] = Placement(ref, _length(row["x"], units), _length(row["y"], units),
                             float(re.sub(r"[^\d.+-]", "", rot) or 0), _side(row.get("side", "top")),
                             row.get("value", ""), row.get("footprint", ""))  # fmt: skip
    return out


# --- gerber outline --------------------------------------------------------------------

OUTLINE_FILE = re.compile(r"(edge[._-]?cuts|outline|\.gm\d*$|\.gko$|boardoutline|\.gml$|mechanical ?1|\.gm1$)", re.I)


def _gerber_files(path: Path) -> list[tuple[str, str]]:
    if path.is_dir():
        return [(f.name, _decode(f)) for f in sorted(path.iterdir()) if f.is_file()]
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            return [(n, z.read(n).decode("utf-8", "replace")) for n in z.namelist() if not n.endswith("/")]
    return [(path.name, _decode(path))]


def gerber_outline(path: Path) -> tuple[float, float, float, float]:
    """Extent (x0, y0, x1, y1; mm, y up) of the board outline gerber in a gerber zip / folder / file."""
    files = _gerber_files(path)
    picks = [f for f in files if OUTLINE_FILE.search(f[0])] or [f for f in files if "%TF.FileFunction,Profile" in f[1]]
    if not picks:
        msg = f"{path.name}: no board outline gerber (Edge_Cuts / .gko / .gm1 / Profile)"
        raise KitError(msg)
    text = picks[0][1]
    scale = 25.4 if "%MOIN" in text else 1.0
    m = re.search(r"%FS[LT]?A?X(\d)(\d)Y(\d)(\d)", text)
    decimals = int(m[2]) if m else 6
    xs: list[float] = []
    ys: list[float] = []
    x = y = 0.0
    for cx, cy, ci, cj, op in re.findall(r"(?:X(-?\d+))?(?:Y(-?\d+))?(?:I(-?\d+))?(?:J(-?\d+))?D0?([123])\*", text):
        nx = int(cx) / 10**decimals * scale if cx else x
        ny = int(cy) / 10**decimals * scale if cy else y
        if op == "1":
            xs += [x, nx]
            ys += [y, ny]
            if ci or cj:  # arc: its centre +- radius is a safe (slightly large) extent only for full circles
                i, j = int(ci or 0) / 10**decimals * scale, int(cj or 0) / 10**decimals * scale
                if abs(nx - x) < 1e-6 and abs(ny - y) < 1e-6:
                    r = math.hypot(i, j)
                    xs += [x + i - r, x + i + r]
                    ys += [y + j - r, y + j + r]
        x, y = nx, ny
    if not xs:
        msg = f"{picks[0][0]}: no drawn outline"
        raise KitError(msg)
    return min(xs), min(ys), max(xs), max(ys)


# --- spec -> assembly ---------------------------------------------------------------------


def find_spec(path: Path) -> Path:
    spec = path / SPEC if path.is_dir() else path
    if not spec.exists():
        msg = f"{spec} not found - run `pcb guide init {path}` first"
        raise KitError(msg)
    return spec


def _load_toml(spec: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(spec.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        msg = f"{spec}: {exc}"
        raise KitError(msg) from exc


def _rotation(rotation: float, side: str, convention: str) -> float:
    if side != "bottom" or convention == "as-is":
        return rotation
    if convention == "negate":
        return -rotation
    if convention == "180-minus":
        return 180 - rotation
    msg = f"bottom_rotation {convention!r}: as-is | negate | 180-minus"
    raise KitError(msg)


def _package(name: str, override: dict[str, Any] | str | None, tables: dict[str, Any]) -> packages.Package | None:
    if isinstance(override, str):
        name = override
        override = None
    table = tables.get(name)
    if table is None:
        table = next((t for pattern, t in tables.items() if fnmatch.fnmatch(name, pattern)), None)
    pkg = packages.recognise(name) if name else None
    if isinstance(override, dict):
        table = {**(table or {}), **override}
    if table is not None:
        try:
            return packages.from_table(table, pkg)
        except (ValueError, TypeError) as exc:
            msg = f"package {name!r}: {exc}"
            raise KitError(msg) from exc
    return pkg


# Zero orientation of the source's footprint library against the IPC-7351 one :func:`packages.pads` draws, as
# a rotation in the part frame (degrees, counter-clockwise). "easyeda" (EasyEDA / LCEDA / JLCPCB libraries and
# parts imported from them): measured on bench-psu (KiCad board with EasyEDA-derived footprints, 57 parts).
ZERO: dict[str, dict[str, float]] = {
    "ipc": {},
    # not every part: ESOP-8 and SMB were 0; tab (SOT-223, AMS1117) measured on air-quality
    "easyeda": {"dual": 90.0, "quad": 90.0, "sot23": 180.0, "tab": 180.0, "SMA": 180.0},
}


def zero_rotation(pkg: packages.Package | None, library: str, table: dict[str, Any] | None = None) -> float:
    """The part-frame rotation of a package from ``library``'s zero orientation (a ``zero`` in its
    ``[package]`` table wins)."""
    if table is not None and "zero" in table:
        return float(table["zero"])
    if pkg is None:
        return 0.0
    offsets = ZERO.get(library, {})
    return offsets.get(pkg.name, offsets.get(pkg.family, 0.0))


def _place(
    ref: str,
    pkg: packages.Package | None,
    at: tuple[float, float],
    rotation: float,
    side: str,
    *,
    anchor_pin1: bool,
    zero: float = 0.0,
) -> tuple[list[asm.Pad], list[tuple[float, float]]]:
    """Pads and courtyard of a part in board coordinates (mm, y down; ``at`` already converted)."""
    local = packages.pads(pkg) if pkg is not None else []
    if pkg is not None:
        x0, y0, x1, y1 = packages.courtyard(pkg, local)
    else:
        w, h = UNKNOWN_SIZE
        x0, y0, x1, y1 = -w / 2, -h / 2, w / 2, h / 2
    dx = dy = 0.0
    if anchor_pin1 and local:  # the footprint origin is pin 1 (KiCad THT footprints)
        dx, dy = -local[0].x, -local[0].y
    mirror = -1.0 if side == "bottom" else 1.0

    def board(u: float, v: float) -> tuple[float, float]:
        lx, ly = asm._rotate(u + dx, v + dy, zero)  # the source library's zero orientation
        bx, by = asm._rotate(mirror * lx, ly, rotation)
        return round(at[0] + bx, 4), round(at[1] + by, 4)

    pads = []
    for p in local:
        hw, hh = p.size[0] / 2, p.size[1] / 2
        corners = tuple(board(p.x + u, p.y + v) for u, v in ((-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)))
        cx, cy = board(p.x, p.y)
        pads.append(asm.Pad(p.number, cx, cy, corners, round=p.round, tht=p.tht))
    outline = [board(u, v) for u, v in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
    return pads, outline


def _image(root: Path, side: str, table: dict[str, Any]) -> KitImage:
    file = root / str(table["file"])
    if not file.exists():
        msg = f"[images.{side}] {file} not found"
        raise KitError(msg)
    pixels = images.size(file)
    box = table.get("board_px")
    board_px = tuple(float(v) for v in box) if box else tuple(float(v) for v in images.board_box(file))
    if len(board_px) != 4:
        msg = f"[images.{side}] board_px: [x0, y0, x1, y1]"
        raise KitError(msg)
    x0, y0, x1, y1 = board_px
    return KitImage(file, (x0, y0, x1, y1), pixels, bool(table.get("mirrored", side == "bottom")))


def _image_svg(image: KitImage, outline: Box) -> str:
    """The picture in board coordinates, cropped to the board (a nested SVG viewport)."""
    bx0, by0, bx1, by1 = outline
    px0, py0, px1, py1 = image.board_px
    w, h = image.pixels
    inner = (f'<svg x="{bx0}" y="{by0}" width="{bx1 - bx0}" height="{by1 - by0}" '
             f'viewBox="{px0} {py0} {px1 - px0} {py1 - py0}" preserveAspectRatio="none" overflow="hidden">'
             f'<image x="0" y="0" width="{w}" height="{h}" href="{images.data_uri(image.file)}" '
             'style="opacity:0.62"/></svg>')  # fmt: skip
    if image.mirrored:
        return f'<g transform="translate({bx0 + bx1} 0) scale(-1 1)">{inner}</g>'
    return inner


def _px_to_board(image: KitImage, outline: Box, px: float, py: float) -> tuple[float, float]:
    bx0, by0, bx1, by1 = outline
    x0, y0, x1, y1 = image.board_px
    x = bx0 + (px - x0) / (x1 - x0) * (bx1 - bx0)
    y = by0 + (py - y0) / (y1 - y0) * (by1 - by0)
    return (bx0 + bx1 - x, y) if image.mirrored else (x, y)


def _inferred_mark(
    ref: str,
    footprint: str,
    pkg: packages.Package | None,
    o: dict[str, Any],
    pads: list[asm.Pad],
    pins: dict[str, str],
) -> tuple[asm.Mark | None, str]:
    """The mark without a statement in the spec: schematic pin names, else the package conventions (KiCad / IPC:
    diode pad 1 = cathode, polarised capacitor pad 1 = +, pin 1)."""
    mark, note = asm._mark(ref, footprint, pads, pins, {})
    names = f"{footprint} {o.get('package') if isinstance(o.get('package'), str) else ''} {pkg.name if pkg else ''}"
    if mark is None and asm.CAPACITOR.match(ref) and CAP_POLARISED.search(names) and len(pads) == 2:
        return asm.Mark("plus", "1", "package convention: pad 1 = +"), "polarised: + to the + mark"
    if mark is not None and "NOT found" in note and asm.DIODE.match(ref):
        what = "LED" if (asm.LED.match(ref) or "led" in footprint.lower()) else "diode"
        return asm.Mark("cathode", "1", "package convention: pad 1 = cathode"), asm._cathode_note(what)
    return mark, note


def _polarity(part: dict[str, Any]) -> tuple[str, str] | None:
    given = [(k, str(part[k])) for k in POLARITY_KEYS if k in part]
    if len(given) > 1:
        msg = f"only one of {', '.join(POLARITY_KEYS)} per part"
        raise KitError(msg)
    return given[0] if given else None


def load(path: Path) -> Kit:
    """The kit at ``path`` (folder or ``assembly.toml``) as an assembly + drawing base."""
    spec = find_spec(path)
    root = spec.parent
    data = _load_toml(spec)
    board = data.get("board", {})
    sources = data.get("sources", {})
    overrides: dict[str, dict[str, Any]] = data.get("part", {})
    tables: dict[str, Any] = data.get("package", {})
    problems: list[str] = []
    warnings: list[str] = []
    for ref, table in overrides.items():
        unknown = set(table) - PART_KEYS
        if unknown:
            problems.append(f"[part.{ref}]: unknown keys {', '.join(sorted(unknown))} (allowed: "
                            f"{', '.join(sorted(PART_KEYS))})")  # fmt: skip

    def source(key: str) -> Path | None:
        if key not in sources:
            return None
        p = root / str(sources[key])
        if not p.exists():
            problems.append(f"[sources] {key} = {sources[key]!r}: not found")
            return None
        return p

    bom_path, cpl_path, gerbers, sch_path = source("bom"), source("cpl"), source("gerbers"), source("schematic")
    bom = read_bom(bom_path) if bom_path else []
    cpl = read_cpl(cpl_path, str(sources.get("units", "mm"))) if cpl_path else {}
    if not bom and not cpl:
        problems.append("no parts: [sources] needs a bom and/or a cpl (pick-and-place)")
    # board outline (board frame: x as in the CPL, y down = -y_cpl)
    if gerbers is not None:
        gx0, gy0, gx1, gy1 = gerber_outline(gerbers)
    elif "size" in board:
        ox, oy = (float(v) for v in board.get("origin", [0, 0]))
        gx0, gy0, gx1, gy1 = ox, oy, ox + float(board["size"][0]), oy + float(board["size"][1])
    else:
        problems.append("[board] size = [w, h] (mm) or [sources] gerbers is needed for the board outline")
        gx0, gy0, gx1, gy1 = 0.0, 0.0, 100.0, 100.0
    if gx1 - gx0 <= 0 or gy1 - gy0 <= 0:
        problems.append(f"board outline {gx1 - gx0:g} x {gy1 - gy0:g} mm: set [board] size = [w, h]")
        gx1, gy1 = gx0 + 100.0, gy0 + 100.0
    outline: Box = (gx0, -gy1, gx1, -gy0)
    kit_images = {side: _image(root, side, t) for side, t in data.get("images", {}).items() if side in asm.SIDES}
    for side, image in kit_images.items():
        x0, y0, x1, y1 = image.board_px
        ratio = ((x1 - x0) / (y1 - y0)) / ((outline[2] - outline[0]) / (outline[3] - outline[1]))
        if abs(ratio - 1) > 0.015:  # parts overhanging the edge (antennas, connectors) widen the detected box
            warnings.append(f"[images.{side}] board_px {[round(v) for v in image.board_px]} has another aspect ratio "
                            f"than the {outline[2] - outline[0]:.1f} x {outline[3] - outline[1]:.1f} mm board "
                            f"({ratio:.2f}): set board_px by hand")  # fmt: skip
    unknown_sides = set(data.get("images", {})) - set(asm.SIDES)
    if unknown_sides:
        problems.append(f"[images.{', '.join(sorted(unknown_sides))}]: only top / bottom")

    pin_names = asm.schematic_pin_names(sexpr.load(sch_path)) if sch_path and sch_path.suffix == ".kicad_sch" else {}
    bom_of = {ref: line for line in bom for ref in line.refs}
    refs = sorted(set(bom_of) | set(cpl) | set(overrides), key=asm.natural_key)
    convention = str(sources.get("bottom_rotation", "as-is"))
    library = str(sources.get("footprints", "ipc"))
    if library not in ZERO:
        problems.append(f"[sources] footprints = {library!r}: one of {', '.join(ZERO)}")
        library = "ipc"
    parts: list[Part] = []
    recognised: dict[str, str] = {}
    for ref in refs:
        o = overrides.get(ref, {})
        line, place = bom_of.get(ref), cpl.get(ref)
        side = str(o.get("side", place.side if place else "top"))
        if side not in asm.SIDES:
            problems.append(f"{ref}: side {side!r} (top | bottom)")
            continue
        if "at" in o:
            at = (float(o["at"][0]), -float(o["at"][1]))
        elif "px" in o:
            if side not in kit_images:
                problems.append(f"{ref}: px given but no [images.{side}]")
                continue
            at = _px_to_board(kit_images[side], outline, float(o["px"][0]), float(o["px"][1]))
        elif place is not None:
            at = (place.x, -place.y)
        else:
            if not (line and line.dnp) and not o.get("dnp"):
                problems.append(f"{ref}: no position (not in the pick-and-place file): set [part.{ref}] at = [x, y] "
                                "(mm, pick-and-place frame) or px = [x, y] (pixels in its side's picture)")  # fmt: skip
            continue
        rotation = float(o["rotation"]) if "rotation" in o else _rotation(place.rotation if place else 0.0, side,
                                                                           convention)  # fmt: skip
        footprint = (line.footprint if line else "") or (place.footprint if place else "")
        try:
            pkg = _package(footprint, o.get("package"), tables)
        except KitError as exc:
            problems.append(f"{ref}: {exc}")
            continue
        if pkg is None:
            warnings.append(f"{ref}: package {footprint or '(none)'!r} unknown - drawn as a {UNKNOWN_SIZE[0]:g} mm "
                            f'box without pads; add [package."{footprint}"] or [part.{ref}] package')  # fmt: skip
        recognised[ref] = pkg.label if pkg else "?"
        pads, courtyard = _place(ref, pkg, at, rotation, side, anchor_pin1=o.get("anchor") == "pin1",
                                 zero=float(o["zero"]) if "zero" in o else zero_rotation(pkg, library, tables.get(footprint)))  # fmt: skip
        value = str(o.get("value") or (line.value if line else "") or (place.value if place else "") or ref)
        polarity = None
        try:
            polarity = _polarity(o)
        except KitError as exc:
            problems.append(f"{ref}: {exc}")
        mark, note = _inferred_mark(ref, footprint, pkg, o, pads, pin_names.get(ref, {}))
        if polarity is not None:  # stated in the spec: drawn as stated, even when the pad does not exist
            kind, pad = polarity
            what = "LED" if (asm.LED.match(ref) or "led" in footprint.lower()) else "diode"
            mark = asm.Mark(kind, pad, "")
            note = {"cathode": asm._cathode_note(what), "plus": "polarised: + to the + mark (the stripe on the can is -)",
                    "pin1": "pin 1 (dot / notch / bevel on the part) to the red dot"}[kind]  # fmt: skip
        if mark is not None:
            origin = (str(o["source"]) if "source" in o else f"assembly.toml [part.{ref}]" if polarity
                      else "schematic pin names" if ref in pin_names else mark.source or "pad 1")  # fmt: skip
            mark = asm.Mark(mark.kind, mark.pad, origin)
            if mark.pad not in {p.number for p in pads}:
                problems.append(f"{ref}: the {mark.kind} mark is on pad {mark.pad}, which the package "
                                f"{recognised[ref]} does not have")  # fmt: skip
            elif not o.get("verified"):
                warnings.append(f"{ref}: {mark.kind} mark (pad {mark.pad}, from {origin}) not verified against the "
                                "board picture / silkscreen")  # fmt: skip
        if o.get("note"):
            note = "; ".join(n for n in (note, str(o["note"])) if n)
        dnp = bool(o.get("dnp", line.dnp if line else False))
        parts.append(asm.Part(
            ref=ref, value=value, footprint=footprint or recognised[ref], side=side, x=at[0], y=at[1],
            rotation=rotation, pads=tuple(pads), outline=tuple(courtyard),
            mpn=str(o.get("mpn") or (line.mpn if line else "")), lcsc=str(o.get("lcsc") or (line.lcsc if line else "")),
            in_bom=line is not None or not bom, dnp=dnp, mark=mark, note=note,
        ))  # fmt: skip
    missing = [ref for ref in cpl if ref not in bom_of] if bom else []
    if missing:
        warnings.append(f"in the pick-and-place file but not in the BOM (drawn as not fitted): {', '.join(missing)}")
    for p in parts:
        cx, cy = (p.box[0] + p.box[2]) / 2, (p.box[1] + p.box[3]) / 2
        if not (outline[0] - 1 <= cx <= outline[2] + 1 and outline[1] - 1 <= cy <= outline[3] + 1):
            problems.append(f"{p.ref}: at ({p.x:.2f}, {-p.y:.2f}) is outside the board outline - wrong [board] "
                            "origin / units, or gerbers from another origin")  # fmt: skip
    fitted = [p for p in parts if p.in_bom and not p.dnp and not p.testpoint]
    groups = _groups(fitted, bom)
    assembly = asm.Assembly(
        name=str(board.get("name") or root.name),
        revision=str(board.get("revision", "")),
        date=str(board.get("date", "")),
        outline=outline,
        copper_layers=int(board.get("layers", 2)),
        thickness=float(board.get("thickness", 1.6)),
        parts=parts,
        holes=[asm.Hole(float(h["x"]), -float(h["y"]), float(h["diameter"])) for h in data.get("hole", [])],
        warnings=warnings,
    )
    assembly.steps = asm.assembly_order(fitted, groups)
    base = draw.Base(
        pads={
            side: _image_svg(kit_images[side], outline) if side in kit_images else draw._fallback_pads(parts, side)
            for side in asm.SIDES
        },
        edge=(f'<rect x="{outline[0]}" y="{outline[1]}" width="{outline[2] - outline[0]}" '
              f'height="{outline[3] - outline[1]}" style="fill:none;stroke:__INK__;stroke-width:__EDGEW__"/>'),
    )  # fmt: skip
    return Kit(root, assembly, base, kit_images, problems, recognised)


def _groups(fitted: list[Part], bom: list[BomLine]) -> list[tuple[str, str, str, str, list[str]]]:
    """BOM lines as assembly steps; lines with the same value, footprint, MPN and LCSC number are one step (an
    ungrouped BOM, one line per reference, would otherwise make a step per part)."""
    by_ref = {p.ref: p for p in fitted}
    merged: dict[tuple[str, str, str, str], list[str]] = {}
    seen: set[str] = set()
    for line in bom:
        refs = [r for r in line.refs if r in by_ref]
        if refs:
            first = by_ref[refs[0]]
            merged.setdefault((first.value, first.footprint, first.mpn, first.lcsc), []).extend(refs)
            seen.update(refs)
    groups = [(*key, refs) for key, refs in merged.items()]
    rest: dict[tuple[str, str, str, str], list[str]] = {}
    for p in fitted:
        if p.ref not in seen:
            rest.setdefault((p.value, p.footprint, p.mpn, p.lcsc), []).append(p.ref)
    return groups + [(*key, refs) for key, refs in rest.items()]


# --- init -----------------------------------------------------------------------------

DISCOVER = {
    "bom": ("*bom*.csv", "*BOM*.csv", "*bill*.csv"),
    "cpl": ("*cpl*.csv", "*pos*.csv", "*.pos", "*pick*", "*place*.csv", "*centroid*", "*xy*.csv", "*CPL*.csv"),
    "gerbers": ("*gerber*.zip", "*Gerber*.zip", "*gerber*", "*.gko", "*Edge_Cuts.gbr", "*Edge.Cuts.gbr"),
    "schematic": ("*.kicad_sch", "*schematic*.pdf", "*sch*.pdf", "*.pdf"),
    "top": ("*top*.png", "*top*.jpg", "*top*.jpeg", "*front*.png", "*front*.jpg", "*F_Cu*.png"),
    "bottom": ("*bottom*.png", "*bottom*.jpg", "*bot*.png", "*back*.png", "*back*.jpg", "*B_Cu*.png"),
}


def discover(root: Path) -> dict[str, Path]:
    """Guess the kit's files by name."""
    found: dict[str, Path] = {}
    files = sorted(p for p in root.iterdir() if p.is_file() or p.name.lower().startswith("gerber"))
    for key, patterns in DISCOVER.items():
        for pattern in patterns:
            hits = [f for f in files if fnmatch.fnmatch(f.name.lower(), pattern.lower()) and f not in found.values()]
            if key == "schematic":
                hits = [f for f in hits if "assembly" not in f.name.lower()]
            if hits:
                found[key] = hits[0]
                break
    return found


def init(
    root: Path, files: dict[str, Path], *, name: str | None = None, lookup: Callable[[str], str] | None = None
) -> tuple[Path, list[str]]:
    """Write ``assembly.toml`` for the files (paths relative to ``root``); returns it and the notes to act on.

    ``lookup``: LCSC number -> package name (:func:`vibepcb.output.cost.package`), asked for footprints that
    :func:`packages.recognise` does not know; its answer is written as the part's ``package``."""
    spec = root / SPEC
    if spec.exists():
        msg = f"{spec} exists - edit it (or delete it to start over)"
        raise KitError(msg)
    rel = {k: Path(os.path.relpath(v, root)).as_posix() for k, v in files.items()}
    notes: list[str] = []
    lines = ["# Assembly guide kit: `pcb guide build <folder>` -> guide/ (format: src/vibepcb/output/assembly_kit.py)",
             "", "[board]", f'name = "{name or root.name}"', 'revision = ""', "layers = 2", "thickness = 1.6"]  # fmt: skip
    if "gerbers" not in files:
        lines += ["size = [0, 0]  # TODO board width, height in mm", "origin = [0, 0]  # CPL coordinates of the "
                  "board's lower-left corner"]  # fmt: skip
        notes.append("no gerbers: set [board] size (and origin when the CPL is not relative to the board corner)")
    lines += ["", "[sources]"]
    for key in ("bom", "cpl", "gerbers", "schematic"):
        if key in rel:
            lines.append(f'{key} = "{rel[key]}"')
        elif key in ("bom", "cpl"):
            lines.append(f'# {key} = ""  # TODO')
            notes.append(f"no {key} found")
    lines += ['units = "mm"  # CPL units without a suffix: mm | mil', 'bottom_rotation = "as-is"  # as-is | negate | '
              "180-minus", 'footprints = "ipc"  # zero orientation of the footprints: ipc (KiCad, Altium) | easyeda '
              "(EasyEDA / JLC libraries)"]  # fmt: skip
    for side in asm.SIDES:
        if side in rel:
            lines += ["", f"[images.{side}]", f'file = "{rel[side]}"', "# board_px = [x0, y0, x1, y1]  # detected "
                      "for PNG; set it for JPEG or when the detection is off"]  # fmt: skip
            if side == "bottom":
                lines.append("mirrored = true  # the picture shows the bottom as seen from below")
            if files[side].suffix.lower() != ".png":
                notes.append(f"{side} picture is not a PNG: set board_px")
        else:
            notes.append(f"no {side} picture: that side is drawn from the synthetic pads only")
    # what the agent must fill in: one [part] per polarised / unknown part
    bom = read_bom(files["bom"]) if "bom" in files else []
    cpl = read_cpl(files["cpl"]) if "cpl" in files else {}
    bom_of = {ref: line for line in bom for ref in line.refs}
    todo = []
    for ref in sorted(set(bom_of) | set(cpl), key=asm.natural_key):
        line, place = bom_of.get(ref), cpl.get(ref)
        footprint = (line.footprint if line else "") or (place.footprint if place else "")
        pkg = packages.recognise(footprint) if footprint else None
        entry = []
        lcsc, found = (line.lcsc if line else ""), ""
        if pkg is None and lookup is not None and lcsc:
            found = lookup(lcsc)
            if found and packages.recognise(found) is not None:
                entry.append(f'package = "{found}"  # LCSC {lcsc} (footprint {footprint!r}): check the outline')
                pkg = packages.recognise(found)
        if place is None and not (line and line.dnp):
            entry.append("at = [0, 0]  # TODO not in the pick-and-place file: position (mm) or px = [x, y]")
        if pkg is None:
            hint = f" (LCSC {lcsc}: {found!r})" if lookup is not None and lcsc and found else ""
            entry.append(f'package = ""  # TODO{hint} {footprint!r} not recognised: a known name or a table')
        if asm.DIODE.match(ref):
            entry.append(
                '# cathode = "?"  # TODO check the drawn mark (schematic / datasheet / silkscreen), then verified = true'
            )
        elif asm.CAPACITOR.match(ref) and CAP_POLARISED.search(f"{footprint} {found}"):
            entry.append('# plus = "?"  # TODO check the drawn mark, then verified = true')
        elif pkg is not None and pkg.pins >= 3 and pkg.family != "row" and not asm.TESTPOINT.match(ref):
            entry.append('# pin1 = "?"  # TODO check the drawn mark against the picture, then verified = true')
        if entry:
            todo += ["", f"[part.{ref}]", *entry]
    lines += todo
    spec.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if todo:
        notes.append(f"{sum(1 for t in todo if t.startswith('[part.'))} parts need attention ([part.*] TODOs)")
    return spec, notes


# --- outputs -----------------------------------------------------------------------------


def _png(svg: str, target: Path, width: int) -> Path:
    rsvg = shutil.which("rsvg-convert")
    if rsvg is None:
        msg = "rsvg-convert not found (librsvg)"
        raise KitError(msg)
    source = target.with_suffix(".svg")
    source.write_text(svg, encoding="utf-8")
    result = proc.run([rsvg, "-w", str(width), "-o", str(target), str(source)])
    if result.returncode != 0:
        msg = f"rsvg-convert failed: {result.stderr.strip()}"
        raise KitError(msg)
    source.unlink()
    return target


def _svg(w: float, h: float, body: str) -> str:
    return (f'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="{w}mm" '
            f'height="{h}mm" viewBox="0 0 {w} {h}"><style>{draw.PRINT_CSS}</style>'
            f'<rect width="{w}" height="{h}" fill="#fff"/>{body}</svg>')  # fmt: skip


TILE = 60.0  # mm per tile (two per part: picture alone, picture + mark)
TILE_SPAN = 9.0  # mm of board around the part


def _tile(kit: Kit, part: Part, x: float, y: float, *, overlay: bool) -> str:
    a = kit.assembly
    cx, cy = (part.box[0] + part.box[2]) / 2, (part.box[1] + part.box[3]) / 2
    span = max(TILE_SPAN, part.box[2] - part.box[0] + 3, part.box[3] - part.box[1] + 3)
    scale = (TILE - 8) / span
    probe = prim.View(part.side, scale, a.outline, 0.0, 0.0)
    px, py = probe.page(cx, cy)
    view = prim.View(part.side, scale, a.outline, TILE / 2 - px, (TILE - 8) / 2 - py)
    body = [draw._base_svg(kit.base, a, view, paper="#fff")]
    if overlay:
        mark, _ = draw._mark_svg(part, view, size=3.0)
        body.append(f'<g class="part hl">{prim.poly((view.page(u, v) for u, v in part.outline), "body")}{mark}</g>')
    caption = f"{part.ref} {part.side}" + (f" - {part.mark.kind} pad {part.mark.pad}" if overlay and part.mark else "")
    sub = part.mark.source if overlay and part.mark else "picture only"
    return (f'<svg x="{x}" y="{y}" width="{TILE}" height="{TILE}" viewBox="0 0 {TILE} {TILE}" overflow="hidden">'
            f'<rect width="{TILE}" height="{TILE - 8}" fill="#fff"/>{"".join(body)}'
            f'<rect x="0" y="{TILE - 8}" width="{TILE}" height="8" fill="#fff"/>'
            f'<rect class="frame" x="0" y="0" width="{TILE}" height="{TILE - 8}"/>'
            f'<text x="1" y="{TILE - 4.6}" font-size="3" class="head">{html.escape(caption)}</text>'
            f'<text x="1" y="{TILE - 1.2}" font-size="2.2" class="muted">{html.escape(sub[:48])}</text></svg>')  # fmt: skip


def check_images(kit: Kit, refs: list[str] | None = None) -> list[Path]:
    """``guide/check/``: each side with every part over the picture (``side-<side>.png``, all labelled) and
    ``marks-<n>.png``: per polarity mark the picture around the part, alone and with the mark drawn."""
    out = kit.out / "check"
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    written = []
    a = kit.assembly
    for side in asm.SIDES:
        if not a.side_parts(side):
            continue
        svg, _ = draw.overview_page(a, side, kit.base)
        written.append(_png(_svg(prim.PAGE_W, prim.PAGE_H, svg), out / f"side-{side}.png", 2400))
    marked = [p for p in a.parts if p.mark is not None and (refs is None or p.ref in refs)]
    per_sheet = 8  # 4 rows x 2 tiles
    for n in range(0, len(marked), per_sheet):
        chunk = marked[n : n + per_sheet]
        cols = 4  # two parts per row: plain + overlay each
        rows = math.ceil(len(chunk) / 2)
        body = []
        for i, part in enumerate(chunk):
            r, c = divmod(i, 2)
            body.append(_tile(kit, part, c * 2 * TILE, r * TILE, overlay=False))
            body.append(_tile(kit, part, (c * 2 + 1) * TILE, r * TILE, overlay=True))
        svg = _svg(cols * TILE, rows * TILE, "".join(body))
        written.append(_png(svg, out / f"marks-{n // per_sheet + 1}.png", 2000))
    return written


def grid_image(kit: Kit, side: str, area: tuple[float, float, float, float] | None = None, *, step: float = 1.0
               ) -> Path:  # fmt: skip
    """``guide/check/grid-<side>.png``: the picture with a mm grid in the pick-and-place frame (x right, y up),
    labelled every 5 mm, to read off part positions (``[part.X] at``) where the pick-and-place file has none.
    ``area`` (x0, y0, x1, y1 in that frame) zooms in."""
    a = kit.assembly
    if side not in kit.images:
        msg = f"no [images.{side}] picture"
        raise KitError(msg)
    ox0, oy0, ox1, oy1 = a.outline  # board frame (y down)
    if area is not None:
        x0, y0, x1, y1 = area
        box: Box = (min(x0, x1), -max(y0, y1), max(x0, x1), -min(y0, y1))
    else:
        box = (ox0, oy0, ox1, oy1)
    w = 270.0
    scale = w / (box[2] - box[0])
    h = (box[3] - box[1]) * scale
    view = prim.View(side, scale, a.outline, 0, 0)
    vx, vy = view.page(box[2] if view.mirrored else box[0], box[1])
    view = prim.View(side, scale, a.outline, -vx + 15, -vy + 10)
    body = [draw._base_svg(kit.base, a, view, paper="#fff")]
    labels = []
    major = 5 * step
    gx = math.floor(box[0] / step) * step
    while gx <= box[2] + 1e-9:
        px, _ = view.page(gx, 0)
        strong = abs(gx / major - round(gx / major)) < 1e-6
        body.append(f'<line x1="{px:.3f}" y1="10" x2="{px:.3f}" y2="{10 + h:.3f}" stroke="{"#d0021b" if strong else "#00a0ff"}" '
                    f'stroke-width="{0.25 if strong else 0.08}" stroke-opacity="0.8"/>')  # fmt: skip
        if strong:
            labels.append(f'<text x="{px:.3f}" y="8" font-size="2.6" text-anchor="middle">{gx:g}</text>')
        gx += step
    gy = math.floor(box[1] / step) * step
    while gy <= box[3] + 1e-9:
        _, py = view.page(0, gy)
        strong = abs(gy / major - round(gy / major)) < 1e-6
        body.append(f'<line x1="15" y1="{py:.3f}" x2="{15 + w:.3f}" y2="{py:.3f}" stroke="{"#d0021b" if strong else "#00a0ff"}" '
                    f'stroke-width="{0.25 if strong else 0.08}" stroke-opacity="0.8"/>')  # fmt: skip
        if strong:
            labels.append(f'<text x="13" y="{py + 0.9:.3f}" font-size="2.6" text-anchor="end">{-gy:g}</text>')
        gy += step
    clip = f'<svg x="15" y="10" width="{w}" height="{h:.3f}" viewBox="15 10 {w} {h:.3f}" overflow="hidden">'
    svg = _svg(w + 20, h + 14, clip + "".join(body) + "</svg>" + "".join(labels))
    out = kit.out / "check"
    out.mkdir(parents=True, exist_ok=True)
    return _png(svg, out / f"grid-{side}.png", 2400)


def write(kit: Kit) -> list[Path]:
    """``guide/<name>-assembly.pdf`` / ``.html`` and ``guide/check.txt``."""
    a = kit.assembly
    out = kit.out
    out.mkdir(parents=True, exist_ok=True)
    pdf = draw.write_pdf(a, kit.base, out / f"{a.name}-assembly.pdf", out / ".pages")
    compact_pdf(pdf)
    page = out / f"{a.name}-assembly.html"
    page.write_text(draw.render_html(a, kit.base), encoding="utf-8")
    shutil.rmtree(out / ".pages", ignore_errors=True)
    report = out / "check.txt"
    report.write_text(summary(kit), encoding="utf-8")
    return [pdf, page, report]


def compact_pdf(pdf: Path) -> bool:
    """Every page embeds the board picture again (cairo does not share images between pages): Ghostscript's
    duplicate-image detection stores it once, lossless (bench-psu, 34 pages: 10.5 -> 1.4 MB). Skipped without
    ``gs``; the original stays when it fails."""
    gs = shutil.which("gs")
    if gs is None:
        return False
    target = pdf.with_suffix(".gs.pdf")
    result = proc.run([gs, "-q", "-sDEVICE=pdfwrite", "-dDetectDuplicateImages=true", "-dAutoFilterColorImages=false",
                       "-dColorImageFilter=/FlateEncode", "-dDownsampleColorImages=false", "-o", str(target), str(pdf)])  # fmt: skip
    if result.returncode != 0 or not target.exists() or target.stat().st_size >= pdf.stat().st_size:
        target.unlink(missing_ok=True)
        return False
    target.replace(pdf)
    return True


def summary(kit: Kit) -> str:
    a = kit.assembly
    lines = [f"{a.name}: {len(a.parts)} parts ({sum(1 for p in a.parts if p.side == 'bottom')} bottom), "
             f"{len(a.steps)} steps, board {a.width:.1f} x {a.height:.1f} mm",
             f"errors: {len(kit.problems)}", *[f"  ERROR {p}" for p in kit.problems],
             f"warnings: {len(a.warnings)}", *[f"  WARN  {w}" for w in a.warnings], "", "packages:"]  # fmt: skip
    by_pkg: dict[str, list[str]] = {}
    for ref, label in kit.packages.items():
        by_pkg.setdefault(label, []).append(ref)
    lines += [f"  {label:18} {', '.join(refs)}" for label, refs in sorted(by_pkg.items())]
    return "\n".join(lines) + "\n"
