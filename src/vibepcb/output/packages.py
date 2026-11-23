"""Approximate land patterns from a package / footprint name, for assembly drawings without a board file.

An assembly kit (:mod:`vibepcb.output.assembly_kit`) only knows a part's footprint *name* (from the BOM or the
pick-and-place file: ``0603``, ``R_0603_1608Metric``, ``SOIC-8_3.9x4.9mm_P1.27mm``, ``LQFP-48_7x7x05P``,
``QFN-32_L5.0-W5.0-P0.50``, ``PinHeader_1x04_P2.54mm``). :func:`recognise` turns it into a :class:`Package`
(family + a few dimensions), :func:`pads` into pads in the part's own frame, in the IPC-7351 zero orientation
that KiCad footprints use: two-terminal parts horizontal with pad 1 left, pin 1 at the top left, pins numbered
counter-clockwise; through-hole rows start at pin 1 top left. The numbers are typical, not a datasheet's: good
enough to draw an outline, find pin 1 and order the assembly steps, never for a footprint.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, replace

type Point = tuple[float, float]
type Size = tuple[float, float]

FAMILIES = ("two", "dual", "quad", "sot23", "tab", "row", "radial", "axial", "bga", "box")
COURTYARD = 0.25  # mm around pads and body


@dataclass(frozen=True)
class Package:
    """``family``: two (2-terminal SMD) | dual (pins on the left + right sides) | quad (four sides) | sot23 |
    tab (a pin column on the left, a tab pad on the right: SOT-223, DPAK) | row (THT pin grid, ``rows`` x n) |
    radial (2 THT pins, round body) | axial (2 THT pins, long body) | bga | box (just a body, no pads)."""

    family: str
    pins: int = 2
    pitch: float = 0.0  # pin-to-pin (two / radial / axial: pad centre to pad centre)
    span: float = 0.0  # pad centre across the body (dual, quad, tab)
    pad: Size = (0.0, 0.0)  # (along the pin, across it); THT: (diameter, diameter)
    body: Size = (0.0, 0.0)  # (x, y) in the zero orientation
    ep: Size | None = None  # exposed pad
    tht: bool = False
    rows: int = 1
    offset: Size = (0.0, 0.0)  # pad field centre from the part origin (side-entry connectors, odd footprints)
    name: str = ""  # what it was recognised as

    @property
    def label(self) -> str:
        return self.name or self.family


# imperial chip code -> body (L, W), pad (along, across), pad centre distance
CHIPS: dict[str, tuple[Size, Size, float]] = {
    "01005": ((0.4, 0.2), (0.25, 0.25), 0.4),
    "0201": ((0.6, 0.3), (0.4, 0.4), 0.64),
    "0402": ((1.0, 0.5), (0.6, 0.6), 1.0),
    "0603": ((1.6, 0.8), (0.8, 0.95), 1.65),
    "0805": ((2.0, 1.25), (1.0, 1.45), 1.9),
    "1206": ((3.2, 1.6), (1.15, 1.8), 3.0),
    "1210": ((3.2, 2.5), (1.15, 2.7), 3.0),
    "1812": ((4.5, 3.2), (1.3, 3.4), 4.3),
    "2010": ((5.0, 2.5), (1.25, 2.6), 4.9),
    "2512": ((6.4, 3.2), (1.5, 3.35), 6.2),
}
METRIC = {"1005": "0402", "1608": "0603", "2012": "0805", "3216": "1206", "3225": "1210", "4532": "1812",
          "5025": "2010", "6332": "2512", "0603M": "0201"}  # fmt: skip
TWO_TERMINAL: dict[str, tuple[Size, Size, float]] = {  # diode / tantalum packages
    "SOD-923": ((0.8, 0.6), (0.4, 0.4), 0.8),
    "SOD-523": ((1.2, 0.8), (0.6, 0.7), 1.4),
    "SOD-323": ((1.7, 1.25), (0.6, 0.45), 2.1),
    "SOD-123": ((2.7, 1.6), (0.9, 1.2), 3.3),
    "SOD-128": ((3.8, 2.5), (1.4, 2.0), 4.4),
    "SMA": ((4.3, 2.6), (2.5, 1.7), 4.0),
    "SMB": ((4.3, 3.6), (2.5, 2.3), 4.3),
    "SMC": ((6.9, 5.9), (3.5, 3.3), 6.8),
    "MINIMELF": ((3.5, 1.5), (1.25, 1.6), 3.5),
    "MELF": ((5.0, 2.5), (1.5, 2.6), 5.0),
    "EIA-3216": ((3.2, 1.6), (1.4, 1.35), 2.9),  # tantalum case A
    "EIA-3528": ((3.5, 2.8), (1.4, 2.35), 3.1),  # B
    "EIA-6032": ((6.0, 3.2), (2.3, 2.35), 5.4),  # C
    "EIA-7343": ((7.3, 4.3), (2.4, 2.55), 6.4),  # D
}
ALIASES = {"DO-214AC": "SMA", "DO-214AA": "SMB", "DO-214AB": "SMC", "SOD-80": "MINIMELF", "LL-34": "MINIMELF",
           "DO-213AA": "MINIMELF", "LL-41": "MELF", "DO-213AB": "MELF", "SOD-123F": "SOD-123", "SOD-123FL": "SOD-123",
           "SOT-25": "SOT-23-5", "SOT-26": "SOT-23-6", "SOT23-5": "SOT-23-5", "SOT23-6": "SOT-23-6",
           "ESOP": "SOIC-EP", "SOIC-EP-": "SOIC-EP", "HSOP": "SOIC-EP",
           "CASE-A": "EIA-3216", "CASE-B": "EIA-3528", "CASE-C": "EIA-6032", "CASE-D": "EIA-7343"}  # fmt: skip
LQFP_BODY = {32: (7.0, 0.8), 44: (10.0, 0.8), 48: (7.0, 0.5), 52: (10.0, 0.65), 64: (10.0, 0.5), 80: (12.0, 0.5),
             100: (14.0, 0.5), 128: (14.0, 0.4), 144: (20.0, 0.5), 176: (24.0, 0.5), 208: (28.0, 0.5)}  # fmt: skip
QFN_BODY = {8: (2.0, 0.5), 12: (3.0, 0.5), 16: (3.0, 0.5), 20: (4.0, 0.5), 24: (4.0, 0.5), 28: (5.0, 0.5),
            32: (5.0, 0.5), 36: (6.0, 0.5), 40: (6.0, 0.5), 44: (7.0, 0.5), 48: (7.0, 0.5), 56: (8.0, 0.5),
            64: (9.0, 0.5), 68: (8.0, 0.4), 72: (10.0, 0.5)}  # fmt: skip
_W = r"(?<![A-Z])"  # word edges that treat "_" as a separator (KiCad names: JST_XH_B4B-XH-A_1x04)
_E = r"(?![A-Z])"
CONNECTOR_PITCH = (
    (re.compile(rf"{_W}JST[ _-]?SH{_E}|SM\d\dB-SRSS", re.I), 1.0),
    (re.compile(rf"{_W}JST[ _-]?GH{_E}|SM\d\dB-GHS", re.I), 1.25),
    (re.compile(rf"{_W}JST[ _-]?(ZH|ZR){_E}|[BS]\dB-ZR", re.I), 1.5),
    (re.compile(rf"{_W}JST[ _-]?PH{_E}|[BS]\dB-PH", re.I), 2.0),
    (re.compile(rf"{_W}JST[ _-]?XH{_E}|[BS]\dB-XH", re.I), 2.5),
    (re.compile(rf"{_W}JST[ _-]?VH{_E}|[BS]\dP-VH", re.I), 3.96),
    (re.compile(rf"{_W}KK[ _-]?254{_E}|Molex[ _-]?KK", re.I), 2.54),
    (re.compile(r"TerminalBlock|Screw[ _]?Terminal|KF301|DG301", re.I), 5.08),
)


def _dims(text: str) -> tuple[float | None, float | None, float | None]:
    """Body x, y and pitch written into a footprint name: ``7x7mm`` / ``_P0.5mm`` / ``L5.0-W5.0-P0.50`` /
    ``7x7x05P`` (JLC: pitch in tenths)."""
    bx = by = pitch = None
    if m := re.search(r"(?<![\d.])(\d+(?:\.\d+)?)\s*[xX]\s*(\d+(?:\.\d+)?)(?:\s*[xX]\s*(\d+)P)?", text):
        bx, by = float(m[1]), float(m[2])
        if m[3]:  # JLC: 05P = 0.5 mm, 065P = 0.65 mm, 8P = 0.8 mm
            pitch = float("0." + m[3][1:]) if m[3].startswith("0") else float(m[3]) / 10
    if m := re.search(r"L(\d+(?:\.\d+)?)-W(\d+(?:\.\d+)?)", text):
        bx, by = float(m[2]), float(m[1])
    if m := re.search(r"(?:_|-|\b)P(\d+(?:\.\d+)?)(?![\d.])", text):
        pitch = float(m[1])
    return bx, by, pitch


def _pins(text: str) -> int | None:
    m = re.search(r"[-_ ]?(\d{1,3})(?:-\d?EP|EP)?(?=[_\-( ]|$|[A-Za-z]{0,2}[_\-( ]|[A-Za-z]{0,2}$)", text)
    return int(m[1]) if m else None


def recognise(name: str) -> Package | None:
    """The package of a footprint / package name, None when unknown."""
    text = name.rsplit(":", maxsplit=1)[-1].strip()
    up = text.upper().replace("_", "-")
    bx, by, pitch = _dims(text)
    for alias, target in ALIASES.items():
        if alias in up:
            up = up.replace(alias, target)
    # two-terminal named packages (diodes, tantalum)
    for key in sorted(TWO_TERMINAL, key=len, reverse=True):
        if re.search(rf"(?<![A-Z0-9]){re.escape(key)}(?![0-9])", up):
            body2, pad2, centres = TWO_TERMINAL[key]
            return Package("two", 2, centres, 0.0, pad2, body2, name=key)
    # SOT family
    if m := re.search(r"SOT-?23(?:-(\d))?(?!\d)|SC-?59|SOT-?346", up):
        n = int(m[1]) if m[1] else 3
        if n == 3:
            return Package("sot23", 3, 0.95, 2.3, (1.0, 0.6), (1.4, 2.9), name="SOT-23")
        return Package("dual", n, 0.95, 2.4, (1.1, 0.6), (1.6, 2.9), name=f"SOT-23-{n}")
    if m := re.search(r"SOT-?(323|363|353)|SC-?70(?:-(\d))?|SC-?88", up):
        n = 6 if m[1] == "363" or "88" in m[0] else 5 if m[1] == "353" else int(m[2] or 3)
        if n == 3:
            return Package("sot23", 3, 0.65, 1.9, (0.8, 0.45), (1.25, 2.0), name="SOT-323")
        return Package("dual", n, 0.65, 1.9, (0.8, 0.4), (1.25, 2.0), name=f"SC-70-{n}")
    if "SOT-563" in up or "SOT-666" in up:
        return Package("dual", 6, 0.5, 1.5, (0.6, 0.3), (1.2, 1.6), name="SOT-563")
    if "SOT-223" in up:
        return Package("tab", 4, 2.3, 6.3, (2.0, 0.95), (3.5, 6.5), name="SOT-223")
    if "SOT-89" in up:
        return Package("tab", 4, 1.5, 3.8, (1.2, 0.7), (2.5, 4.5), name="SOT-89")
    if re.search(r"TO-?252|DPAK(?!.*D2)", up) and "D2PAK" not in up:
        return Package("tab", 3, 4.57, 9.0, (2.0, 1.2), (6.6, 6.1), name="DPAK")
    if re.search(r"TO-?263|D2PAK", up):
        return Package("tab", 3, 5.08, 14.0, (3.5, 1.1), (10.0, 9.2), name="D2PAK")
    if re.search(r"TO-?220", up):
        return Package("row", 3, 2.54, 0, (1.9, 1.9), (10.2, 4.6), tht=True, rows=3, name="TO-220")
    if re.search(r"TO-?92", up):
        return Package("row", 3, 1.27, 0, (1.05, 1.05), (4.8, 3.8), tht=True, rows=3, name="TO-92")
    # quad: LQFP / TQFP / QFP / QFN / VQFN / DFN-square
    if m := re.search(r"(?<![A-Z])(L|T|V|H)?QFP-?(\d+)", up):
        n = int(m[2])
        b, p = LQFP_BODY.get(n, (max(5.0, n / 4 * 0.5 + 1.0), 0.5))
        b, p = bx or b, pitch or p
        return Package("quad", n, p, b + 1.5, (1.5, p * 0.55), (b, b), name=f"QFP-{n}")
    if m := re.search(r"(?:[VWU]?QFN|MLF|MLP|LFCSP)-?(\d+)", up):
        n = int(m[1])
        b, p = QFN_BODY.get(n, (max(3.0, n / 4 * 0.5 + 1.0), 0.5))
        b, p = bx or b, pitch or p
        return Package("quad", n, p, b - 0.1, (0.8, p * 0.5), (b, by or b), ep=(b * 0.6, b * 0.6), name=f"QFN-{n}")
    if m := re.search(r"DFN(\d)(\d)(\d)(\d)-(\d+)", up):  # DFN1610-2: 1.6 x 1.0 mm, 2 pins
        body_x, body_y, n = float(f"{m[1]}.{m[2]}"), float(f"{m[3]}.{m[4]}"), int(m[5])
        if n == 2:
            return Package("two", 2, body_x * 0.7, 0.0, (body_x * 0.3, body_y * 0.8), (body_x, body_y), name=m[0])
        return Package("dual", n, 0.5, body_x - 0.1, (0.5, 0.25), (body_x, body_y), name=m[0])
    if m := re.search(r"SMD,\s*D(\d+(?:\.\d+)?)\s*[xX]\s*L", up):  # LCSC SMD electrolytic: SMD,D6.3xL7.7mm
        d = float(m[1])
        return Package("two", 2, d * 0.85, 0.0, (d * 0.42, 1.6), (d, d), name=f"SMD elec D{d:g}")
    # LCSC "SMD,5.4x5.2mm" / "SMD-4P,5.1x5.1mm" (inductors, modules, switches): only the body is known
    if m := re.fullmatch(r"SMD(?:-(\d+)P)?,\s*(\d+(?:\.\d+)?)\s*[xX]\s*(\d+(?:\.\d+)?)\s*MM", up.strip()):
        w, h = float(m[2]), float(m[3])
        return Package("box", int(m[1] or 0), body=(w, h), name=f"SMD {w:g}x{h:g} body")
    if m := re.search(r"(?:[VWUX]?DFN|[VWU]?SON|TDFN)-?(\d{1,2})(?!\d)", up):
        n = int(m[1])
        body_x, body_y = bx or 3.0, by or 3.0
        p = pitch or (0.65 if n <= 8 and body_y >= 3 else 0.5)
        return Package("dual", n, p, body_x - 0.1, (0.8, p * 0.5), (body_x, body_y), ep=(body_x * 0.5, body_y * 0.7),
                       name=f"DFN-{n}")  # fmt: skip
    if m := re.search(r"BGA-?(\d+)", up):
        n = int(m[1])
        p = pitch or 0.8
        side = math.isqrt(n) if math.isqrt(n) ** 2 == n else math.ceil(math.sqrt(n))
        b = bx or side * p + 1.0
        return Package("bga", n, p, 0, (p * 0.5, p * 0.5), (b, by or b), name=f"BGA-{n}")
    # dual SMD: SOIC / SOP / TSSOP / MSOP / SSOP / QSOP
    if m := re.search(r"(?<![A-Z])(T?SSOP|MSOP|VSSOP|QSOP|HTSSOP|SOIC|SOP|SO)-?(?:EP-?)?(\d+)", up):
        kind, n = m[1], int(m[2])
        wide = bool(re.search(r"300MIL|WIDE|7\.5X|-W(?![\d.])|SOIC-\d+W", up))
        params = {
            "SOIC": (1.27, 9.3 if wide else 5.4, 1.55, 7.5 if wide else 3.9),
            "SO": (1.27, 9.3 if wide else 5.4, 1.55, 7.5 if wide else 3.9),
            "SOP": (1.27, 9.3 if wide else 5.4, 1.55, 7.5 if wide else 3.9),
            "TSSOP": (0.65, 5.8, 1.5, 4.4),
            "HTSSOP": (0.65, 5.8, 1.5, 4.4),
            "MSOP": (0.5 if n >= 10 else 0.65, 4.4, 1.45, 3.0),
            "VSSOP": (0.5 if n >= 10 else 0.65, 4.4, 1.45, 3.0),
            "SSOP": (0.65, 7.0, 1.6, 5.3),
            "QSOP": (0.635, 5.4, 1.5, 3.9),
        }[kind]
        p, span, pad_len, body_w = params
        p = pitch or p
        body_l = n / 2 * p + 0.6
        if bx and by:
            body_w, body_l = min(bx, by), max(bx, by)
        ep = (body_w * 0.6, body_l * 0.6) if "EP" in up or kind == "HTSSOP" else None
        return Package("dual", n, p, span, (pad_len, p * 0.55), (body_w, body_l), ep=ep, name=f"{kind}-{n}")
    if m := re.search(r"(?<![A-Z])P?DIP-?(\d+)", up):
        n = int(m[1])
        span = 15.24 if re.search(r"W15\.24|600MIL|WIDE", up) else 7.62
        return Package("dual", n, 2.54, span, (1.6, 1.6), (span - 1.3, n / 2 * 2.54 + 0.5), tht=True, name=f"DIP-{n}")
    # through-hole two-pin
    if re.search(r"RADIAL|CAP-TH|CP-ELEC|ELEC-?TH", up):
        d = float(m[1]) if (m := re.search(r"D(\d+(?:\.\d+)?)", up)) else 5.0
        p = pitch or (2.0 if d < 6 else 2.5 if d < 8 else 3.5 if d < 10 else 5.0)
        return Package("radial", 2, p, 0, (1.6, 1.6), (d, d), tht=True, name=f"radial D{d:g}")
    if m := re.search(r"AXIAL|DO-?41|DO-?35|DO-?201", up):
        p = pitch or (5.08 if "DO-35" in up else 10.16 if "DIN0207" in up or "DO-41" in up else 15.24)
        length = 6.3 if "0207" in up else 4.0 if "DO-35" in up else 5.2 if "DO-41" in up else 6.3
        return Package("axial", 2, p, 0, (1.8, 1.8), (length, 2.6), tht=True, name="axial")
    # pin headers / sockets / connectors (THT rows)
    if m := re.search(r"(?:PIN ?HEADER|PIN ?SOCKET|HEADER|HDR|CONN|PINHDR|IDC)[-_ ]?(\d+)[X-](\d+)", up.replace(
            "_", "-")):  # fmt: skip
        rows, n = int(m[1]), int(m[2])
        if rows > n and rows > 2:
            rows, n = n, rows
        p = pitch or 2.54
        d = 1.7 * p / 2.54
        return Package("row", rows * n, p, 0, (d, d), (rows * p, n * p), tht=True, rows=rows, name=f"header {rows}x{n}")
    if m := re.search(r"PINROW-?(\d+)", up):  # tscircuit: pin_header_pinrow2_p2_54
        n = int(m[1])
        p = float(f"{mp[1]}.{mp[2]}") if (mp := re.search(r"-P(\d+)-(\d+)", up)) else 2.54
        d = 1.7 * p / 2.54
        return Package("row", n, p, 0, (d, d), (n * p, p), tht=True, rows=n, name=f"header 1x{n}")  # horizontal
    for pattern, p in CONNECTOR_PITCH:
        if pattern.search(text):
            n = _pins(re.sub(r".*?(\d+)\s*[Pp](?:in)?\b.*", r"-\1-", text)) or _pins(text) or 2
            n = int(m[1]) if (m := re.search(r"[_-]1x(\d+)", text)) else n
            if m := re.search(r"[BS](\d\d?)B-", text):
                n = int(m[1])
            return Package("row", n, p, 0, (p * 0.6, p * 0.6), (p + 3.0, n * p + 2.0), tht=True, name=f"connector {n}P")
    # chips last: the 4-digit code can hide in other names
    if m := re.search(r"(?<![\d.])(01005|0201|0402|0603|0805|1206|1210|1812|2010|2512)(?![\d.])", up):
        body, pad, centres = CHIPS[m[1]]
        return Package("two", 2, centres, 0.0, pad, body, name=m[1])
    if m := re.search(r"(?<![\d.])(1005|1608|2012|3216|3225|4532|5025|6332)(?:METRIC)?(?![\d.])", up):
        body, pad, centres = CHIPS[METRIC[m[1]]]
        return Package("two", 2, centres, 0.0, pad, body, name=METRIC[m[1]])
    return None


def from_table(table: dict[str, object], base: Package | None = None) -> Package:
    """A package from a TOML table (``family``, ``pins``, ``pitch``, ``span``, ``pad``, ``body``, ``ep``, ``tht``,
    ``rows``), on top of ``base`` (a recognised package to correct) when given."""
    fields: dict[str, object] = {}
    for key in (
        "family",
        "pins",
        "pitch",
        "span",
        "pad",
        "body",
        "ep",
        "tht",
        "rows",
        "offset",
    ):  # (+ the kit's "zero")
        if key in table:
            value = table[key]
            fields[key] = tuple(float(v) for v in value) if isinstance(value, list) else value
    if base is None:
        base = Package(str(fields.get("family", "box")))
    pkg = replace(base, **fields)  # type: ignore[arg-type]
    if pkg.family not in FAMILIES:
        msg = f"unknown package family {pkg.family!r} (one of {', '.join(FAMILIES)})"
        raise ValueError(msg)
    return replace(pkg, name=str(table.get("name", pkg.name or pkg.family)))


@dataclass(frozen=True)
class LocalPad:
    number: str
    x: float
    y: float
    size: Size  # (x, y) extent in the part frame
    round: bool = False
    tht: bool = False


def pads(pkg: Package) -> list[LocalPad]:
    """The pads of a package in its zero orientation, centred on the part origin."""
    f = pkg.family
    along, across = pkg.pad
    out: list[LocalPad] = []
    if f in ("two", "radial", "axial"):
        size = (along, across) if f == "two" else (along, along)
        for i, sx in ((1, -1), (2, 1)):
            out.append(LocalPad(str(i), sx * pkg.pitch / 2, 0.0, size, round=f != "two", tht=pkg.tht))
    elif f == "sot23":
        e = pkg.span / 2
        out += [LocalPad("1", -e, -pkg.pitch, (along, across)), LocalPad("2", -e, pkg.pitch, (along, across)),
                LocalPad("3", e, 0.0, (along, across))]  # fmt: skip
    elif f == "dual":
        n = pkg.pins
        per = positions = (n + 1) // 2  # SOT-23-5: 3 + 2, the middle right one missing
        y0 = -(positions - 1) * pkg.pitch / 2
        e = pkg.span / 2
        size = (along, across) if not pkg.tht else (along, along)
        for i in range(per):
            out.append(LocalPad(str(i + 1), -e, y0 + i * pkg.pitch, size, round=pkg.tht, tht=pkg.tht))
        right = list(range(positions))  # bottom to top
        if n % 2:
            right.remove(positions // 2)
        for j, slot in enumerate(right):
            y = y0 + (positions - 1 - slot) * pkg.pitch
            out.append(LocalPad(str(per + j + 1), e, y, size, round=pkg.tht, tht=pkg.tht))
    elif f == "quad":
        per = pkg.pins // 4
        e = pkg.span / 2
        start = -(per - 1) * pkg.pitch / 2
        number = 1
        for side in range(4):  # left (down), bottom (right), right (up), top (left)
            for i in range(per):
                t = start + i * pkg.pitch
                x, y, size = {
                    0: (-e, t, (along, across)),
                    1: (t, e, (across, along)),
                    2: (e, -t, (along, across)),
                    3: (-t, -e, (across, along)),
                }[side]
                out.append(LocalPad(str(number), x, y, size))
                number += 1
    elif f == "tab":
        n = pkg.pins - 1
        e = pkg.span / 2
        y0 = -(n - 1) * pkg.pitch / 2
        out += [LocalPad(str(i + 1), -e, y0 + i * pkg.pitch, (along, across)) for i in range(n)]
        out.append(LocalPad(str(pkg.pins), e, 0.0, (along * 1.2, pkg.body[1] * 0.55)))  # the tab
    elif f == "row":
        rows = max(1, pkg.rows)
        cols = max(1, pkg.pins // rows)
        x0, y0 = -(rows - 1) * pkg.pitch / 2, -(cols - 1) * pkg.pitch / 2
        for i in range(pkg.pins):
            col, r = divmod(i, rows)
            out.append(LocalPad(str(i + 1), x0 + r * pkg.pitch, y0 + col * pkg.pitch, (along, along), round=i > 0,
                                tht=pkg.tht))  # fmt: skip
    elif f == "bga":
        side = math.ceil(math.sqrt(pkg.pins))
        start = -(side - 1) * pkg.pitch / 2
        letters = "ABCDEFGHJKLMNPRTUVWY"
        count = 0
        for r in range(side):
            for c in range(side):
                if count >= pkg.pins:
                    break
                name = (letters[r] if r < len(letters) else f"A{letters[r - len(letters)]}") + str(c + 1)
                out.append(LocalPad(name, start + c * pkg.pitch, start + r * pkg.pitch, (along, along), round=True))
                count += 1
    if pkg.ep is not None:
        out.append(LocalPad(str(pkg.pins + 1), 0.0, 0.0, pkg.ep))
    dx, dy = pkg.offset
    return [replace(p, x=p.x + dx, y=p.y + dy) for p in out] if (dx or dy) else out


def courtyard(pkg: Package, local: list[LocalPad]) -> tuple[float, float, float, float]:
    """The courtyard box (part frame): body and pads, plus :data:`COURTYARD`."""
    bw, bh = pkg.body
    dx, dy = pkg.offset
    x0, y0, x1, y1 = dx - bw / 2, dy - bh / 2, dx + bw / 2, dy + bh / 2
    if pkg.family == "row" and pkg.body == (0.0, 0.0):
        x0 = y0 = x1 = y1 = 0.0
    for p in local:
        x0, x1 = min(x0, p.x - p.size[0] / 2), max(x1, p.x + p.size[0] / 2)
        y0, y1 = min(y0, p.y - p.size[1] / 2), max(y1, p.y + p.size[1] / 2)
    return x0 - COURTYARD, y0 - COURTYARD, x1 + COURTYARD, y1 + COURTYARD
