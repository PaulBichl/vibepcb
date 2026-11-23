from __future__ import annotations

import shutil
import struct
import zlib
from typing import TYPE_CHECKING

import pytest

from vibepcb.output import assembly_kit, images, packages

if TYPE_CHECKING:
    from pathlib import Path


def write_png(path: Path, width: int, height: int, box: tuple[int, int, int, int], *, gradient: bool = False) -> None:
    """RGB PNG: a green board in ``box`` on a white (or vertically graded) background; filters 0 / 1 / 2 / 4 mixed."""
    rows: list[tuple[int, bytearray, bytearray]] = []
    for y in range(height):
        bg = (255 - y * 60 // height,) * 3 if gradient else (255, 255, 255)
        line = bytearray()
        for x in range(width):
            inside = box[0] <= x < box[2] and box[1] <= y < box[3]
            line += bytes((20, 90, 40) if inside else bg)
        kind = y % 3 if y % 4 != 3 else 4
        prev = rows[-1][1] if rows else bytearray(len(line))
        enc = bytearray(line)
        if kind == 1:
            enc = bytearray((line[i] - (line[i - 3] if i >= 3 else 0)) & 0xFF for i in range(len(line)))
        elif kind == 2:
            enc = bytearray((a - b) & 0xFF for a, b in zip(line, prev, strict=True))
        elif kind == 4:
            out = bytearray()
            for i in range(len(line)):
                a = line[i - 3] if i >= 3 else 0
                c = prev[i - 3] if i >= 3 else 0
                out.append((line[i] - images._paeth(a, prev[i], c)) & 0xFF)
            enc = out
        rows.append((kind, line, enc))
    raw = b"".join(bytes([k]) + bytes(e) for k, _, e in rows)

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
    )


@pytest.mark.parametrize(
    ("name", "family", "pins", "pitch"),
    [
        ("R_0603_1608Metric", "two", 2, 1.65),
        ("C_0805_2012Metric", "two", 2, 1.9),
        ("resistor_res0402", "two", 2, 1.0),
        ("D_SOD-123", "two", 2, 3.3),
        ("SMA(DO-214AC)", "two", 2, 4.0),
        ("SOT-23", "sot23", 3, 0.95),
        ("SOT-25-5", "dual", 5, 0.95),
        ("SOIC-8_3.9x4.9mm_P1.27mm", "dual", 8, 1.27),
        ("ESOP-8", "dual", 8, 1.27),
        ("TSSOP-20_L6.5-W4.4-P0.65", "dual", 20, 0.65),
        ("LQFP-48_7x7x05P", "quad", 48, 0.5),
        ("QFN-32-1EP_5x5mm_P0.5mm_EP3.1x3.1mm", "quad", 32, 0.5),
        ("DIP-8_W7.62mm", "dual", 8, 2.54),
        ("PinHeader_2x05_P2.54mm_Vertical", "row", 10, 2.54),
        ("pin_header_pinrow2_p2_54", "row", 2, 2.54),
        ("JST_XH_B4B-XH-A_1x04_P2.50mm_Vertical", "row", 4, 2.5),
        ("CP_Radial_D5.0mm_P2.00mm", "radial", 2, 2.0),
        ("SMD,D6.3xL7.7mm", "two", 2, 5.355),
        ("DFN1610-2", "two", 2, 1.12),
        ("SMD,16.6x13.2mm", "box", 0, 0.0),  # LCSC size-only name (a module): body, no guessed pads
        ("SMD-4P,5.1x5.1mm", "box", 4, 0.0),
    ],
)
def test_recognise(name: str, family: str, pins: int, pitch: float) -> None:
    pkg = packages.recognise(name)
    assert pkg is not None
    assert (pkg.family, pkg.pins) == (family, pins)
    assert pkg.pitch == pytest.approx(pitch, abs=0.01)


def test_unknown_package() -> None:
    assert packages.recognise("TYPE-C_16PIN_2MD_073") is None
    assert packages.recognise("ESP32-C3-MINI-1-N4") is None


def test_pad_numbering_follows_ipc() -> None:
    sot5 = {p.number: (p.x, p.y) for p in packages.pads(packages.Package("dual", 5, 0.95, 2.4, (1.1, 0.6)))}
    assert sot5["1"][0] < 0
    assert sot5["1"][1] < 0
    assert sot5["4"][0] > 0
    assert sot5["4"][1] > 0
    assert sot5["5"][1] < 0
    assert len(sot5) == 5
    quad = packages.pads(packages.recognise("QFN-16") or packages.Package("box"))
    assert [p.number for p in quad][:5] == ["1", "2", "3", "4", "5"]
    assert quad[4].y > quad[0].y
    assert quad[4].x > quad[0].x
    assert quad[-1].number == "17"
    assert (quad[-1].x, quad[-1].y) == (0, 0)


def test_read_tables(tmp_path: Path) -> None:
    jlc = tmp_path / "bom.csv"
    jlc.write_text('Comment,Designator,Footprint,LCSC Part #\n10k,"R1, R2",0603,C25804\n100n,C1-C3,0402,C1525\n')
    lines = assembly_kit.read_bom(jlc)
    assert [line.refs for line in lines] == [("R1", "R2"), ("C1", "C2", "C3")]
    assert lines[0].lcsc == "C25804"
    altium = tmp_path / "pick.csv"
    altium.write_text("Altium Pick and Place\nUnits: mil\n\nDesignator;Layer;Center-X(mil);Center-Y(mil);Rotation\n"
                      "U1;BottomLayer;1000;500mil;90\n")  # fmt: skip
    cpl = assembly_kit.read_cpl(altium, "mil")
    assert (cpl["U1"].x, cpl["U1"].y, cpl["U1"].side, cpl["U1"].rotation) == pytest.approx((25.4, 12.7, "bottom", 90))
    pos = tmp_path / "board.pos"
    pos.write_text("### Footprint positions\n## Unit = mm\n# Ref Val Package PosX PosY Rot Side\n"
                   "D1 LED LED_0603 10.5 -20.25 180.0 top\n## End\n")  # fmt: skip
    assert assembly_kit.read_cpl(pos)["D1"].y == -20.25
    dnp = tmp_path / "dnp.csv"
    dnp.write_text("Designator,Value,Fitted\nR9,1k,Not Fitted\nR10,1k,Fitted\n")
    assert [line.dnp for line in assembly_kit.read_bom(dnp)] == [True, False]


def test_gerber_outline(tmp_path: Path) -> None:
    gerber = tmp_path / "board-Edge_Cuts.gbr"
    gerber.write_text("%FSLAX46Y46*%\n%MOMM*%\nX100000000Y-50000000D02*\nX130000000Y-50000000D01*\n"
                      "X130000000Y-30000000D01*\nX100000000Y-30000000D01*\nX100000000Y-50000000D01*\nM02*\n")  # fmt: skip
    assert assembly_kit.gerber_outline(tmp_path) == pytest.approx((100, -50, 130, -30))


@pytest.mark.parametrize("gradient", [False, True])
def test_board_box(tmp_path: Path, gradient: bool) -> None:
    png = tmp_path / "top.png"
    write_png(png, 60, 40, (10, 5, 50, 35), gradient=gradient)
    assert images.size(png) == (60, 40)
    assert images.board_box(png) == (10, 5, 50, 35)


def make_kit(root: Path, part_tables: str = "", sources: str = "") -> Path:
    (root / "bom.csv").write_text(
        "Designator,Value,Footprint\nR1,10k,0603\nD1,red,LED_0603\nU1,LM358,SOIC-8\nC1,100u,CP_Radial_D5.0mm\n"
        "J1,conn,MyConn\n"
    )
    (root / "cpl.csv").write_text(
        "Designator,Mid X,Mid Y,Layer,Rotation\nR1,5,5,Top,0\nD1,10,5,Top,0\nU1,20,10,Bottom,0\nC1,30,10,Top,0\n"
    )
    write_png(root / "top.png", 80, 40, (0, 0, 80, 40))
    (root / "assembly.toml").write_text(
        f'[board]\nname = "demo"\nrevision = "A"\nsize = [40, 20]\n\n[sources]\nbom = "bom.csv"\ncpl = "cpl.csv"\n'
        f'{sources}\n[images.top]\nfile = "top.png"\n\n{part_tables}'
    )
    return root


def test_load_kit(tmp_path: Path) -> None:
    make_kit(tmp_path, '[part.J1]\npx = [76, 4]\npackage = "PinHeader_1x02_P2.54mm"\n[part.D1]\ncathode = "2"\n'
                       'verified = true\nsource = "schematic p.1"\n')  # fmt: skip
    kit = assembly_kit.load(tmp_path)
    a = kit.assembly
    assert kit.problems == []
    assert (a.name, a.revision, a.outline) == ("demo", "A", (0, -20, 40, 0))
    parts = a.by_ref
    assert (parts["R1"].x, parts["R1"].y) == (5, -5)  # CPL y up -> board y down
    assert (parts["J1"].x, parts["J1"].y) == pytest.approx((38, -18))  # pixel (76, 4) of an 80 x 40 px board
    assert parts["D1"].mark is not None
    assert (parts["D1"].mark.kind, parts["D1"].mark.pad) == ("cathode", "2")
    assert parts["D1"].mark.source == "schematic p.1"
    assert parts["C1"].mark is not None
    assert parts["C1"].mark.kind == "plus"
    u1 = parts["U1"]
    assert u1.side == "bottom"
    assert u1.mark is not None
    assert u1.mark.pad == "1"
    pin1 = u1.pad("1")
    assert pin1 is not None
    assert pin1.x > u1.x
    warnings = "\n".join(a.warnings)
    assert "D1" not in warnings  # verified
    assert "U1: pin1 mark" in warnings
    assert "C1: plus mark" in warnings
    assert [s.refs for s in a.steps][-1] == ("J1",)  # through-hole last
    assert kit.packages["J1"] == "header 1x2"


def test_ungrouped_bom_lines_merge(tmp_path: Path) -> None:
    make_kit(tmp_path)
    (tmp_path / "bom.csv").write_text("Designator,Value,Footprint\nR1,10k,0603\nD1,10k,0603\n")
    steps = assembly_kit.load(tmp_path).assembly.steps
    assert [s.refs for s in steps] == [("D1", "R1")]


def test_kit_problems(tmp_path: Path) -> None:
    make_kit(tmp_path, '[part.R1]\ncolour = "red"\n[part.D1]\ncathode = "3"\n')
    problems = "\n".join(assembly_kit.load(tmp_path).problems)
    assert "J1: no position" in problems
    assert "unknown keys colour" in problems
    assert "D1: the cathode mark is on pad 3" in problems


def test_easyeda_zero_orientation(tmp_path: Path) -> None:
    make_kit(tmp_path)
    ipc = assembly_kit.load(tmp_path).assembly.by_ref["U1"]
    (tmp_path / "assembly.toml").unlink()
    make_kit(tmp_path, sources='footprints = "easyeda"\n')
    easy = assembly_kit.load(tmp_path).assembly.by_ref["U1"]
    a, b = ipc.pad("1"), easy.pad("1")
    assert a is not None
    assert b is not None
    assert (round(b.x - easy.x, 3), round(b.y - easy.y, 3)) != (round(a.x - ipc.x, 3), round(a.y - ipc.y, 3))


def test_init_writes_todos(tmp_path: Path) -> None:
    make_kit(tmp_path)
    (tmp_path / "assembly.toml").unlink()
    files = assembly_kit.discover(tmp_path)
    assert {"bom", "cpl", "top"} <= set(files)
    spec, notes = assembly_kit.init(tmp_path, files, lookup=lambda lcsc: "")
    text = spec.read_text()
    assert "[part.J1]" in text
    assert "not in the pick-and-place file" in text
    assert "# cathode" in text  # polarity TODOs are comments: the drawn mark stays the inferred one
    assert any("no gerbers" in n for n in notes)
    assert assembly_kit.load(tmp_path).problems  # the TODOs (J1 position, size) still need filling in
    with pytest.raises(assembly_kit.KitError):
        assembly_kit.init(tmp_path, files)


@pytest.mark.skipif(shutil.which("rsvg-convert") is None, reason="needs rsvg-convert")
def test_write_guide(tmp_path: Path) -> None:
    make_kit(tmp_path, '[part.J1]\nat = [38, 18]\npackage = "PinHeader_1x02_P2.54mm"\n')
    kit = assembly_kit.load(tmp_path)
    written = assembly_kit.write(kit) + assembly_kit.check_images(kit)
    names = {p.name for p in written}
    assert {"demo-assembly.pdf", "demo-assembly.html", "check.txt", "side-top.png", "side-bottom.png"} <= names
    assert "data:image/png;base64," in (tmp_path / "guide" / "demo-assembly.html").read_text()
    assert assembly_kit.grid_image(kit, "top").exists()
