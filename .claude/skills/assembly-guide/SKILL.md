---
name: assembly-guide
description: Make a hand-soldering assembly guide (PDF + interactive HTML, step by step, pin 1 / cathode / + marks) for ANY board, without a KiCad project, from its BOM, pick-and-place file, board renders or photos, gerbers and schematic. Use when someone has a board from another tool (Altium, EasyEDA, Eagle, a bought kit) and wants assembly drawings, an assembly order or a soldering guide. For a VibePCB board use `hatch run pcb assembly <board>` instead.
---

# Assembly guide from files (`pcb guide`)

The tool draws; you decide what the files don't say and you check every polarity mark against the pictures.
A wrong mark on a soldering guide kills parts: **never set `verified = true` on a mark you did not look at.**

Format reference: the docstring of `src/vibepcb/output/assembly_kit.py` (every `assembly.toml` key).
Packages it knows: `src/vibepcb/output/packages.py`.

## 1. Collect the files in one folder

| File | Needed | Notes |
|---|---|---|
| BOM (CSV) | yes | any EDA's columns (Designator / Comment / Footprint / MPN / LCSC); XLSX: save as CSV first |
| pick-and-place (CSV or KiCad `.pos`) | strongly | gives position, rotation, side; without it every part needs `at` / `px` (step 3) |
| gerbers (zip / folder) | recommended | the outline layer gives board size and origin in the pick-and-place frame |
| top / bottom render or photo (PNG best) | recommended | the drawing base; the only way to verify marks |
| schematic (`.kicad_sch` or PDF) | recommended | polarity: diode K / A pins, capacitor + |

Renders: KiCad `kicad-cli pcb render --side top|bottom --background transparent -w 1600 -h 1200 -o top.png board.kicad_pcb`;
Altium / EasyEDA: their 3D view exported straight from above, the board filling the picture. A photo works if it
is square-on (no perspective) and the board is on a plain background. Bottom pictures are expected **as seen from
below** (`mirrored = true`, the default).

## 2. Scaffold

```bash
hatch run pcb guide init <folder>      # guesses the files by name; --bom/--cpl/--gerbers/--top/--bottom/--schematic to set them
```

Writes `<folder>/assembly.toml` with `TODO` lines, looks unknown footprints up at LCSC by the BOM's LCSC number
(`--offline` to skip), and puts `guide/schematic.txt` (`pdftotext -layout`) next to a PDF schematic for grep.

## 3. Fill the TODOs

- **`[sources] footprints`**: `ipc` for KiCad / Altium IPC libraries, `easyeda` for EasyEDA / LCEDA / JLCPCB
  libraries (their ICs sit 90 deg turned against IPC). Unsure: build once and look at the pin-1 dots (step 4).
- **`package = ""` TODOs**: give a name the recogniser knows (`SOT-23-5`, `SOIC-8`, `QFN-32_5x5mm_P0.5mm`,
  `PinHeader_1x04_P2.54mm`, `SMD,D6.3xL7.7mm`, ...) taken from the datasheet / LCSC, or describe it:
  `[package."<footprint name>"]` with `family` (two | dual | quad | sot23 | tab | row | radial | axial | bga | box),
  `pins`, `pitch`, `span` (pad centre to pad centre across), `pad = [along, across]`, `body = [x, y]`, `tht`,
  `rows`, `ep`, all in the IPC zero orientation (pin 1 top left, counter-clockwise; 2-pin parts horizontal, pad 1
  left). Modules and odd connectors: `family = "box"` with `body` is honest; give `pin1` only if you know the pad.
- **No position** (THT parts are often missing from pick-and-place files): `at = [x, y]` in the pick-and-place frame
  (mm, y up), or `px = [x, y]` in pixels of that side's picture. Read them off a grid:
  `hatch run pcb guide grid <folder> --side top [--area x0 y0 x1 y1]` -> `guide/check/grid-top.png`.
- **Polarity**: `cathode = "<pad>"`, `plus = "<pad>"` or `pin1 = "<pad>"` with `source = "<where you read it>"`
  (schematic page + pin, datasheet page). Without a statement the tool infers: KiCad schematic pin names, else
  conventions (diode pad 1 = cathode, CP / tantalum pad 1 = +, pin 1). Conventions are guesses; the check below
  decides.
- No gerbers: `[board] size = [w, h]` and `origin` (pick-and-place coordinates of the lower-left corner).

## 4. Build and look

```bash
hatch run pcb guide build <folder>     # exit 1 while there are errors; writes guide/check.txt
```

Read, in this order:

1. `guide/check/side-top.png` / `side-bottom.png`: every part outline over the picture. Outlines must sit on
   their parts. All shifted: `board_px` (the board's pixel box; PNGs are detected, JPEGs need it), `origin`,
   `units`. Bottom wrong but top right: `mirrored`, `bottom_rotation`. One part off: its `rotation` / `at` /
   `anchor = "pin1"` (KiCad THT footprints have their origin on pin 1).
2. `guide/check/marks-*.png`: per marked part the picture alone (left) and with the mark (right). Compare the red
   dot / bar / + with what the picture shows: silkscreen pin-1 dot, notch or bevel on the IC, the diode's cathode
   band or the silkscreen bar, the can's - stripe. Pin 1 on the wrong corner of every IC of one library: change
   `[sources] footprints`; of one part: `zero = 90|180|270` (or `rotation`) on that part. Then
   `verified = true` on each part whose mark matches.
3. `guide/check.txt`: errors, warnings (unverified marks, unknown packages), what each footprint was recognised as.

If neither the picture nor the schematic settles a polarity (LED with no silkscreen mark, unreadable photo),
leave it unverified and tell the user which parts and why. The guide prints it as `CHECK:`.

Repeat 3-4 until `errors: 0` and the only warnings left are ones you reported to the user.

## 5. Hand over

`guide/<name>-assembly.pdf` (print) and `guide/<name>-assembly.html` (interactive, ticks persist in the browser),
with the remaining warnings listed in your reply.
