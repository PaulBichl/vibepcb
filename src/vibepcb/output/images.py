"""Board renders / photos for assembly kits: pixel size, the board's box in the picture, data URIs. Stdlib only.

:func:`board_box` finds the board in a render on a plain background (KiCad / Altium / EasyEDA renders, a photo on
a sheet of paper): the extent of the pixels that differ from the background colour (sampled at the corners;
transparent pixels are background). PNG only (decoded here); JPEG needs the box given by hand (``board_px``).
"""

from __future__ import annotations

import base64
import struct
import zlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

type PixelBox = tuple[int, int, int, int]  # x0, y0, x1, y1 (pixels, x1 / y1 exclusive)

MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}


class ImageError(ValueError):
    """An image could not be read."""


def mime(path: Path) -> str:
    try:
        return MIME[path.suffix.lower()]
    except KeyError:
        msg = f"{path.name}: unsupported image type (png, jpg, webp)"
        raise ImageError(msg) from None


def data_uri(path: Path) -> str:
    return f"data:{mime(path)};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}"


def size(path: Path) -> tuple[int, int]:
    """Width and height in pixels (PNG, JPEG, WebP headers)."""
    data = path.read_bytes()
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", data[16:24])
        return int(w), int(h)
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            length = struct.unpack(">H", data[i + 2 : i + 4])[0]
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                h, w = struct.unpack(">HH", data[i + 5 : i + 9])
                return int(w), int(h)
            i += 2 + length
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X":
            return 1 + int.from_bytes(data[24:27], "little"), 1 + int.from_bytes(data[27:30], "little")
        if chunk == b"VP8L":
            bits = int.from_bytes(data[21:25], "little")
            return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        if chunk == b"VP8 ":
            w, h = struct.unpack("<HH", data[26:30])
            return int(w) & 0x3FFF, int(h) & 0x3FFF
    msg = f"{path.name}: cannot read the image size"
    raise ImageError(msg)


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def decode_png(path: Path) -> tuple[int, int, list[list[tuple[int, int, int, int]]]]:
    """``width, height, rows`` of RGBA tuples (8-bit, non-interlaced PNGs: grey, RGB, palette, + alpha)."""
    data = path.read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        msg = f"{path.name}: not a PNG"
        raise ImageError(msg)
    i, idat, palette, trns = 8, b"", b"", b""
    width = height = depth = color = interlace = 0
    while i < len(data):
        length = struct.unpack(">I", data[i : i + 4])[0]
        chunk, body = data[i + 4 : i + 8], data[i + 8 : i + 8 + length]
        if chunk == b"IHDR":
            width, height, depth, color, _, _, interlace = struct.unpack(">IIBBBBB", body)
        elif chunk == b"PLTE":
            palette = body
        elif chunk == b"tRNS":
            trns = body
        elif chunk == b"IDAT":
            idat += body
        elif chunk == b"IEND":
            break
        i += 12 + length
    if depth != 8 or interlace:
        msg = f"{path.name}: only 8-bit non-interlaced PNGs are decoded (give board_px instead)"
        raise ImageError(msg)
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color]
    stride = width * channels
    raw = zlib.decompress(idat)
    prev = bytearray(stride)
    rows: list[list[tuple[int, int, int, int]]] = []
    pos = 0
    for _ in range(height):
        kind = raw[pos]  # the row's filter
        line = bytearray(raw[pos + 1 : pos + 1 + stride])
        pos += 1 + stride
        if kind == 1:
            for x in range(channels, stride):
                line[x] = (line[x] + line[x - channels]) & 0xFF
        elif kind == 2:
            line = bytearray((a + b) & 0xFF for a, b in zip(line, prev, strict=True))
        elif kind == 3:
            for x in range(stride):
                left = line[x - channels] if x >= channels else 0
                line[x] = (line[x] + ((left + prev[x]) >> 1)) & 0xFF
        elif kind == 4:
            for x in range(stride):
                left = line[x - channels] if x >= channels else 0
                up_left = prev[x - channels] if x >= channels else 0
                line[x] = (line[x] + _paeth(left, prev[x], up_left)) & 0xFF
        prev = line
        if color == 6:
            rows.append([(line[x], line[x + 1], line[x + 2], line[x + 3]) for x in range(0, stride, 4)])
        elif color == 2:
            rows.append([(line[x], line[x + 1], line[x + 2], 255) for x in range(0, stride, 3)])
        elif color == 0:
            rows.append([(v, v, v, 255) for v in line])
        elif color == 4:
            rows.append([(line[x], line[x], line[x], line[x + 1]) for x in range(0, stride, 2)])
        else:
            rows.append([(*palette[3 * v : 3 * v + 3], trns[v] if v < len(trns) else 255) for v in line])
    return width, height, rows


def board_box(path: Path, *, threshold: int = 40, min_fraction: float = 0.02) -> PixelBox:
    """The board's pixel box in a render on a plain (or transparent) background.

    A pixel is board when it is opaque and differs by more than ``threshold`` (sum of channel differences) from the
    edge pixels of its row and column; a row / column belongs to the board when at least
    ``min_fraction`` of its pixels are board (shadows, anti-aliasing and specks stay out).
    """
    if path.suffix.lower() != ".png":
        w, h = size(path)
        return 0, 0, w, h
    width, height, rows = decode_png(path)
    top, bottom = rows[0], rows[-1]

    def near(p: tuple[int, int, int, int], q: tuple[int, int, int, int]) -> bool:
        if q[3] < 128:  # transparent background: only transparent pixels are background
            return p[3] < 128
        return abs(p[0] - q[0]) + abs(p[1] - q[1]) + abs(p[2] - q[2]) <= threshold

    def board(p: tuple[int, int, int, int], x: int, row: list[tuple[int, int, int, int]]) -> bool:
        """Background = like an edge pixel of its row or column (handles gradient backgrounds)."""
        if p[3] < 128:
            return False
        return not (near(p, row[0]) or near(p, row[-1]) or near(p, top[x]) or near(p, bottom[x]))

    col_count = [0] * width
    row_ok: list[int] = []
    for y, row in enumerate(rows):
        n = 0
        for x, p in enumerate(row):
            if board(p, x, row):
                n += 1
                col_count[x] += 1
        if n >= min_fraction * width:
            row_ok.append(y)
    cols = [x for x, n in enumerate(col_count) if n >= min_fraction * height]
    if not row_ok or not cols:
        return 0, 0, width, height
    return cols[0], row_ok[0], cols[-1] + 1, row_ok[-1] + 1
