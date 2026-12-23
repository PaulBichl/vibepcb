"""``vibepcb`` command line - the build/fix/check loop for LLM-designed boards.

vibepcb new <board>     scaffold boards/<board>/index.circuit.tsx
vibepcb build <board>   [--fast] [--quiet] tscircuit -> out/<board>/raw (KiCad zip, netlist, SVG/PNG previews)
vibepcb fix <board>     raw -> out/<board>/kicad, apply post-processing fixes
vibepcb route <board>   [--only NET] [--dry-run] routes.toml -> tracks on the KiCad board (seconds, no rebuild)
vibepcb inspect <board> [--area x0 y0 x1 y1] [--net PAT] [--layer L] [--scale PX/MM] [--source unrouted]  PNG of the board
vibepcb hotspots <board> the DRC errors of the last check grouped into spots: nets, parts nearby, inspect area
vibepcb ratsnest <board> [--source unrouted]  unrouted links (longest first), crossings, worst 10 mm cells
vibepcb place-score <board>..  total ratsnest length and crossings per board (compare `clone` variants)
vibepcb place-check <board>  placement rules on the unrouted circuit JSON: decoupling / crystal / regulator parts
                        near their pins, side-entry connectors at the edge; each with a free spot to move to
vibepcb place-suggest <board> [--all]  TSX pcbX / pcbY / pcbRotation edits for the passives that serve one chip
                        pin (next to it, courtyard-clear), with the ratsnest change; writes nothing
vibepcb check <board>   KiCad DRC + ERC -> out/<board>/reports (after refill: drop tracks the GND pour provides)
vibepcb all <board>     [--fast] [--quiet] build + fix + check
vibepcb fab <board>     part availability check, gerbers/drill zip, BOM, pick-and-place, schematic PDF, 3D renders,
                        bring-up sheet + firmware pin header, assembly drawings (PDF + HTML)
vibepcb bringup <board> out/<board>/fab/<board>-bringup.md (rails, test points, power-on checklist) + <board>-pins.h
vibepcb assembly <board> out/<board>/fab/<board>-assembly.pdf + .html: assembly drawings for hand soldering (order,
                        per-side drawings, bottom mirrored, pin 1 / cathode / + marks, one panel per BOM line)
vibepcb guide init|build|grid <folder>  assembly guide WITHOUT a KiCad board: BOM + pick-and-place + renders
                        (+ gerbers, schematic) in a folder -> assembly.toml -> <folder>/guide/ (PDF, HTML, check PNGs)
vibepcb review <board>  [--run | --merge] reviewer-agent package in out/<board>/.work/review/; --run starts a fresh
                        reviewer ($VIBEPCB_REVIEWER, default `claude -p --agent pcb-reviewer`) and merges its answers
vibepcb cost <board>    [--qty N] batch cost, hand-assembled: parts priced at LCSC + bare boards -> out/<board>/cost.txt
vibepcb publish <board> boards/<board>/hardware/: schematic + layout PDF/PNG, renders, BOM, KiCad project (no fab files)
vibepcb padtable <board> REF..  boards/<board>/pads.ts: pad positions from the placement build (pin plans)
vibepcb rules <board>   the merged design / manufacturing rule profiles ([rules] in vibepcb.toml), each value with its source
vibepcb clone <board> <new>  copy a board and its build (variants to compare, no rebuild)
vibepcb list            list the boards under boards/
vibepcb docs            download tscircuit's LLM docs to docs/tscircuit-llms.txt
vibepcb part fetch <MPN> [--manufacturer M] [--datasheet URL|FILE]  DigiKey / Mouser lookup, datasheet download,
                        spec skeleton parts/<MPN>.toml (fill it in from the datasheet)
vibepcb part build|check|all <MPN> [--standard NAME]  spec + component standard -> symbol, footprint, STEP,
                        previews, check.txt in out/parts/<MPN>/
vibepcb part export <MPN> --altium DIR  the import set for Altium (KiCad 9 files, import steps, sidecar JSON)
vibepcb doctor          check the setup (node, bun, tsci + patches, KiCad, symbol library, rsvg, network); exit 1 on FAIL
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import importlib
import json
import math
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING

from vibepcb.build import padtable, tscircuit
from vibepcb.check import findings, history, hotspots, inspect, placement, review, suggest, verify
from vibepcb.core import doctor, paths, proc, progress, sexpr
from vibepcb.kicad import fixes, schgen, testpoints
from vibepcb.kicad import project as kicad
from vibepcb.output import assembly_draw, assembly_kit, bringup, cost
from vibepcb.parts import altium as part_altium
from vibepcb.parts import build as part_build
from vibepcb.parts import check as part_check
from vibepcb.parts import fetch, spec, standard
from vibepcb.routing import board as board_model
from vibepcb.routing import fanout, ratsnest, routes
from vibepcb.settings import config, intent, rules

if TYPE_CHECKING:
    from collections.abc import Iterator

SCHEMATIC_PNG_WIDTH = 4000  # px: an A0 sheet stays readable when zoomed into a crop
TSCIRCUIT_LLM_DOCS = "https://docs.tscircuit.com/llms.txt"

TEMPLATE = """\
// Scaffold: 5 V header -> current-limiting resistor -> LED, GND poured on both layers.
// Every rail and GND gets a test point with a silkscreen label (`check` warns about a rail without one).
export default () => (
  <board width="26mm" height="18mm">
    {/* ===== supply ===== */}
    <pinheader name="J1" pinCount={2} pitch="2.54mm" pinLabels={["VCC", "GND"]} showSilkscreenPinLabels
      pcbX={-9} pcbY={0} />

    {/* ===== indicator ===== */}
    <resistor name="R1" resistance="330" footprint="0603" pcbX={0} pcbY={2.5} />
    <led name="D1" color="red" footprint="0603" pcbX={0} pcbY={-2.5} />
    <silkscreentext text="PWR" pcbX={4} pcbY={-2.5} fontSize="0.8mm" />

    {/* ===== test points (one per rail; add one for every key debug signal) ===== */}
    <testpoint name="TP1" footprintVariant="pad" padShape="circle" padDiameter="1mm" pcbX={9} pcbY={6} />
    <silkscreentext text="VCC" pcbX={9} pcbY={4.2} fontSize="0.8mm" />
    <testpoint name="TP2" footprintVariant="pad" padShape="circle" padDiameter="1mm" pcbX={9} pcbY={-6} />
    <silkscreentext text="GND" pcbX={9} pcbY={-4.2} fontSize="0.8mm" />

    <silkscreentext text="LED demo rev A" pcbX={0} pcbY={7.6} fontSize="0.9mm" />

    <trace name="J1_VCC" from=".J1 > .pin1" to="net.VCC" />
    <trace name="J1_GND" from=".J1 > .pin2" to="net.GND" />
    <trace name="R1_VCC" from="net.VCC" to=".R1 > .pin1" />
    <trace name="LED_A" from=".R1 > .pin2" to=".D1 > .anode" />
    <trace name="LED_K" from=".D1 > .cathode" to="net.GND" />
    <trace name="TP_VCC" from=".TP1 > .pin1" to="net.VCC" />
    <trace name="TP_GND" from=".TP2 > .pin1" to="net.GND" />
    <copperpour connectsTo="net.GND" layer="top" clearance="0.2mm" />
    <copperpour connectsTo="net.GND" layer="bottom" clearance="0.2mm" />
  </board>
)
"""

# exported from the circuit JSON (no re-evaluation / re-routing); the footprint library is rebuilt from the board
JSON_FORMATS = {
    "kicad_zip": ".kicad.zip",
    "readable-netlist": ".netlist.txt",
    "pcb-svg": ".pcb.svg",
}


def cmd_new(board: str) -> int:
    source = paths.board_source(board)
    if source.exists():
        print(f"{source} already exists", file=sys.stderr)
        return 1
    source.parent.mkdir(parents=True)
    source.write_text(TEMPLATE, encoding="utf-8")
    intent.intent_path(board).write_text(intent.TEMPLATE, encoding="utf-8")
    print(f"created {source.relative_to(paths.ROOT)}")
    return 0


def cmd_build(board: str, *, fast: bool = False) -> int:
    source = paths.board_source(board)
    if not source.exists():
        print(f"no such board: {source} (boards: {', '.join(paths.list_boards())})", file=sys.stderr)
        return 1
    if fast:  # quick experiments: router effort 2x; final runs go without --fast
        print(f"--fast: autorouterEffortLevel forced to {tscircuit.FAST_EFFORT} (not for final runs)")
    # evaluated as a copy without tscircuit's schematic (`fix` generates it from the circuit JSON)
    board_tsx = source
    # [keepout.*] areas reach the router as <keepout> elements (part keepouts once the placement is known)
    keepout_cfg = config.load(board).get("keepout", {})
    keepouts = tscircuit.router_keepouts(keepout_cfg)
    source = tscircuit.prepared_source(
        source, paths.work_dir(board) / "src", effort=tscircuit.FAST_EFFORT if fast else None, keepouts=keepouts
    )
    for line in tscircuit.router_skipped(keepout_cfg):
        print(f"  {line}")
    raw = paths.raw_dir(board)
    circuit = raw / f"{board}.circuit.json"
    # placement gate: a placement-only evaluation takes about a minute and fails before the routing pass
    with _phase("placement gate (routing disabled)"):
        unrouted_json = tscircuit.evaluate_unrouted(source, raw / f"{board}.unrouted.circuit.json")
    errors, report = tscircuit.circuit_errors(unrouted_json, tscircuit.PLACEMENT_ERRORS)
    if errors:
        print(report)
        print(f"placement errors - fix {board_tsx.relative_to(paths.ROOT)} first", file=sys.stderr)
        return 1
    placed = json.loads(unrouted_json.read_text(encoding="utf-8"))
    parts = [k for k in tscircuit.router_keepouts(keepout_cfg, placed) if k.ref is not None]
    tscircuit.add_keepouts(source, parts)
    tscircuit.save_keepouts([*keepouts, *parts], raw / f"{board}.keepouts.json")
    for k in [*keepouts, *parts]:
        print(f"  keepout {k.name}: tscircuit routes around ({', '.join(f'{v:g}' for v in k.box)})")
    if escape := config.load(board).get("escape"):  # BGA escapes by VibePCB: tscircuit routes to their ends
        unrouted = raw / f"{board}.unrouted.circuit.json"
        planes = frozenset(config.load(board).get("planes", {}).get("nets", []))
        plans = fanout.plan_board(unrouted, escape, planes)
        if problems := [v for p in plans for v in fanout.violations(p)]:
            print("\n".join(f"  {v}" for v in problems))
            print(f"escape plan has {len(problems)} problem(s) - see [escape] in vibepcb.toml", file=sys.stderr)
            return 1
        fanout.prepare_source(source, unrouted, plans)
        fanout.save(plans, fanout_path := raw / f"{board}.escapes.json")
        for p in plans:
            vias = sum(len(e.vias) for e in p.escapes)
            print(f"  {p.ref}: {len(p.escapes)} balls escaped ({vias} via dogbones), tscircuit routes to their ends")
        print(f"  escape plan: {fanout_path.relative_to(paths.ROOT)}")
    if config.load(board).get("routing", {}).get("mode") == "manual":  # routes.toml routes, tscircuit only places
        with _phase("tscircuit placement (routing: routes.toml)"):
            tscircuit.evaluate_unrouted(source, circuit)
        with _phase("conversions from the circuit JSON"):
            tscircuit.build(circuit, raw, board, JSON_FORMATS)
            _png(raw / f"{board}.pcb.svg", paths.preview_dir(board) / "routed.png", 1200)
        print(
            f"  tscircuit output: {raw.relative_to(paths.ROOT)}/ (internal; `fix` makes the KiCad project and routes it)"
        )
        return 0
    # tscircuit evaluates (places + routes) the board on every call: do it once, export the rest from the JSON
    # [planes] nets get a via per pad in `fix` (fixes.plane_pad_vias): the router leaves them out
    with _phase("tscircuit placement + routing (the long step)"):
        tscircuit.export(
            source,
            "circuit-json",
            circuit,
            unrouted_nets=sorted(_plane_nets(board)),
            trace_clearance=tscircuit.board_clearance(unrouted_json),
        )
    for change in tscircuit.repair_trace_nets(circuit):
        print(f"  re-linked route {change}")
    errors, report = tscircuit.routed_errors(circuit)
    print(report)
    if errors:
        print(f"tscircuit found {errors} error(s) - fix {board_tsx.relative_to(paths.ROOT)} first", file=sys.stderr)
        return 1
    with _phase("conversions from the circuit JSON"):
        tscircuit.build(circuit, raw, board, JSON_FORMATS)
        # the routed board as tscircuit left it, for an agent to look at
        _png(raw / f"{board}.pcb.svg", paths.preview_dir(board) / "routed.png", 1200)
    print(f"  tscircuit output: {raw.relative_to(paths.ROOT)}/ (internal; `fix` makes the KiCad project)")
    _written(raw)
    return 0


_PNG_WARNED = False


def _png(svg: Path, png: Path, width: int) -> bool:
    """SVG -> PNG with ``rsvg-convert``, else ``cairosvg`` (pip); False (and one loud warning) if neither works."""
    global _PNG_WARNED  # noqa: PLW0603
    png.parent.mkdir(parents=True, exist_ok=True)
    if rsvg := shutil.which("rsvg-convert"):
        result = proc.run([rsvg, "-w", str(width), "-b", "white", "-o", str(png), str(svg)])
        if result.returncode == 0:
            return True
        print(f"warning: rsvg-convert failed on {svg.name}: {result.stderr.strip()}", file=sys.stderr)
    else:
        try:
            cairosvg = importlib.import_module("cairosvg")  # optional fallback, not a dependency
            cairosvg.svg2png(url=str(svg), write_to=str(png), output_width=width, background_color="white")
        except (ImportError, OSError):
            pass
        else:
            return True
    if not _PNG_WARNED:  # agents read the PNG previews; say once that they are missing
        _PNG_WARNED = True
        print(
            "warning: no PNG previews (.work/preview/*.png): install librsvg (`rsvg-convert`: pacman -S librsvg /"
            " apt install librsvg2-bin / brew install librsvg) or `pip install cairosvg`; the SVGs are still written",
            file=sys.stderr,
        )
    return False


_STAGES = progress.Stages()
_OUTPUTS: list[str] = []  # for the closing summary


def _written(path: Path) -> None:
    _OUTPUTS.append(str(path.relative_to(paths.ROOT)))


def _set_verbose(*, quiet: bool) -> None:
    """Verbose is the default: stage starts with elapsed time, tsci's output live, a summary at the end."""
    global _STAGES  # noqa: PLW0603
    _STAGES = progress.Stages(None if quiet else print)
    tscircuit.set_line_handler(None if quiet else lambda line: print(f"      | {line}", flush=True))


def _summary() -> None:
    """The stage durations of this command (verbose runs only); the next command starts a fresh log."""
    if _STAGES.emit is not None and (lines := _STAGES.summary()):
        print("stages:")
        print("\n".join(lines))
        if _OUTPUTS:
            print("written:")
            print("\n".join(f"  {o}" for o in _OUTPUTS))


@contextlib.contextmanager
def _phase(label: str) -> Iterator[None]:
    """Announce a pipeline step and print how long it took (the agent sees where a run spends its minutes)."""
    started = time.monotonic()
    with _STAGES.stage(label):
        yield
    print(f"  time: {label} {time.monotonic() - started:.0f} s")


def cmd_fix(board: str) -> int:
    os.environ.setdefault("VIBEPCB_VERBOSE", "1")  # routing progress (routes.toml) on stderr
    raw, target = paths.raw_dir(board), paths.kicad_dir(board)
    kicad.assemble_project(raw / f"{board}.kicad.zip", target, board)
    sch, circuit = target / f"{board}.kicad_sch", raw / f"{board}.circuit.json"
    if circuit.exists():  # builds skip tscircuit's schematic (does not scale); generate it from the JSON
        with _phase("schematic"):
            for note in schgen.write(circuit, sch, board, paths.board_source(board)):
                print(f"  schematic: {note}")
        print(f"  schematic generated from {circuit.relative_to(paths.ROOT)}")
    project = fixes.KicadProject.load(target, board)
    project.config = config.load(board)
    project.routes = routes.load(paths.board_source(board).parent / routes.ROUTES_NAME)
    with _phase("fixes"):
        report = fixes.apply_all(project)
    for name, changes in report.items():
        for change in changes:
            print(f"  fix {name}: {change}")
    # safety net: nets KiCad finds broken after the track fixes go back to their routed state
    report_path = paths.reports_dir(board) / "fix-drc.json"
    if kicad.find_kicad_cli():
        with _phase("KiCad connectivity check"):
            lost = kicad.unconnected_nets(project.pcb_path, report_path)
    else:
        lost = set()
        print(
            "warning: kicad-cli not found - SAFETY NET SKIPPED: nets the track clean-up disconnected are NOT rolled"
            " back; install KiCad 9/10 (or set $KICAD_CLI) and re-run `fix`, `check` will report them",
            file=sys.stderr,
        )
    # [planes] nets have no routed state (the router leaves them out): check's post-fill stitches their pads
    restored = fixes.restore_nets(project, lost - _plane_nets(board))
    for change in restored:
        print(f"  fix restore_nets: {change}")
    project.save()
    if restored:  # the routed geometry of a restored net can clash with its cleaned-up neighbours
        before = copy.deepcopy(project.pcb)
        repairs = fixes.relocate_vias(project) + fixes.push_tracks_clear(project) + fixes.corner_touch_up(project)
        if repairs:
            project.save()
            if broken := kicad.unconnected_nets(project.pcb_path, report_path) - lost:  # broke something: undo
                project.pcb[:] = before
                project.save()
                print(f"  fix after restore: undone, it disconnected {', '.join(sorted(broken))}")
            else:
                for change in repairs:
                    print(f"  fix after restore: {change}")
    if kicad.find_kicad_cli():  # preview to look at: SVG for people, PNG for an agent
        with _phase("schematic preview"):
            svg = kicad.export_schematic_svg(sch, paths.work_dir(board))
        svg = svg.replace(paths.board_out(board) / "schematic.svg")
        _png(svg, paths.preview_dir(board) / "schematic.png", SCHEMATIC_PNG_WIDTH)
        print(f"  schematic: {svg.relative_to(paths.ROOT)}")
    print(f"KiCad project: {(target / f'{board}.kicad_pro').relative_to(paths.ROOT)}")
    _written(target / f"{board}.kicad_pro")
    _write_index(board)
    return 0


def cmd_route(board: str, *, only: str | None = None, dry_run: bool = False, drc: bool = False) -> int:
    """Quick loop: ``routes.toml`` onto the KiCad board as ``fix`` had it before routing, without the clean-up fixes."""
    spec = routes.load(paths.board_source(board).parent / routes.ROUTES_NAME)
    if not spec:
        print(f"no {routes.ROUTES_NAME} for {board}", file=sys.stderr)
        return 1
    target = paths.kicad_dir(board)
    pcb = target / f"{board}.kicad_pcb"
    snapshot = paths.work_dir(board) / fixes.UNROUTED_NAME  # written by `fix` (manual mode) before it routes
    if not snapshot.exists():
        print(f"{snapshot.relative_to(paths.ROOT)} missing - run `pcb fix {board}` first ([routing] mode = \"manual\")",
              file=sys.stderr)  # fmt: skip
        return 1
    project = fixes.KicadProject.load(target, board)
    project.pcb = sexpr.load(snapshot)
    project.config = config.load(board)
    report = routes.apply(project, spec, only=only)
    for r in report.results:
        print(f"  {'routed' if r.ok else 'FAILED'} {r.entry}: {r.detail}")
    print(f"{len(report.results) - len(report.failed)} routed, {len(report.failed)} failed")
    if not dry_run:
        sexpr.dump(project.pcb, pcb)
        print(f"saved {pcb.relative_to(paths.ROOT)}")
    if drc:  # a quick verdict without fix + check: KiCad's DRC on a copy (no clean-up fixes, so a rough count)
        with tempfile.TemporaryDirectory() as tmp, _phase("KiCad DRC"):
            for f in target.glob(f"{board}.kicad_*"):
                shutil.copy(f, tmp)
            sexpr.dump(project.pcb, Path(tmp) / f"{board}.kicad_pcb")
            result = kicad.run_drc(Path(tmp) / f"{board}.kicad_pcb", Path(tmp) / "drc.json")
        counts = Counter(str(v.get("type")) for v in result.violations if v.get("severity") == "error")
        print(f"DRC errors (before the clean-up fixes): {sum(counts.values())}")
        for kind, n in counts.most_common():
            print(f"  {n} x {kind}")
    return 1 if report.failed else 0


def cmd_clone(board: str, new: str) -> int:
    """A copy of a board (source and, if there is one, its build) to try a variant: e.g. other routes.toml
    settings, run in parallel with `pcb fix <new>` + `pcb check <new>`, no rebuild."""
    source, target = paths.board_source(board).parent, paths.board_source(new).parent
    if target.exists():
        print(f"{target.relative_to(paths.ROOT)} exists already", file=sys.stderr)
        return 1
    shutil.copytree(source, target)
    raw = paths.raw_dir(board)
    if raw.is_dir():
        new_raw = paths.raw_dir(new)
        new_raw.mkdir(parents=True, exist_ok=True)
        for f in raw.iterdir():
            if f.is_file():
                name = new + f.name.removeprefix(board) if f.name.startswith(board + ".") else f.name
                shutil.copy(f, new_raw / name)
        print(f"cloned {board} -> {new} (source and build: `pcb fix {new}` next)")
    else:
        print(f"cloned {board} -> {new} (source only: `pcb build {new}` next)")
    return 0


def cmd_padtable(board: str, refs: list[str]) -> int:
    """``boards/<board>/pads.ts``: board positions of the parts' pads from the last placement build (pin plans)."""
    circuit = paths.raw_dir(board) / f"{board}.unrouted.circuit.json"
    if not circuit.exists():
        print(f"{circuit.relative_to(paths.ROOT)} missing - run `pcb build {board}` first", file=sys.stderr)
        return 1
    pads, centres = padtable.pad_positions(circuit, refs)
    target = paths.board_source(board).parent / "pads.ts"
    target.write_text(padtable.to_typescript(pads, centres), encoding="utf-8")
    print(f"wrote {target.relative_to(paths.ROOT)}: " + ", ".join(f"{r} ({len(pads[r])} pads)" for r in refs))
    return 0


def cmd_inspect(
    board: str, area: list[float] | None, net: str | None, layers: list[str] | None, scale: float, source: str
) -> int:
    """PNG of the board (or an area) with a mm grid and pad labels into ``.work/preview/inspect.png``."""
    target = paths.kicad_dir(board)
    project = fixes.KicadProject.load(target, board)
    if source == "unrouted":
        project.pcb = sexpr.load(paths.work_dir(board) / fixes.UNROUTED_NAME)
    project.config = config.load(board)
    model = board_model.Board.from_project(project)
    if area is None:
        xs = [p for e in model.edges for p in (e.points[0][0], e.points[-1][0])]
        ys = [p for e in model.edges for p in (e.points[0][1], e.points[-1][1])]
        area = [min(xs) - 1, min(ys) - 1, max(xs) + 1, max(ys) + 1]
    box = (area[0], area[1], area[2], area[3])
    svg = paths.preview_dir(board) / "inspect.svg"
    svg.parent.mkdir(parents=True, exist_ok=True)
    svg.write_text(inspect.render(project, model, box, px_per_mm=scale, layers=layers, net=net), encoding="utf-8")
    png = svg.with_suffix(".png")
    shown = png if _png(svg, png, round((box[2] - box[0]) * scale)) else svg
    print(f"{shown.relative_to(paths.ROOT)}  ({box[0]:g},{box[1]:g})-({box[2]:g},{box[3]:g}) mm, {scale:g} px/mm")
    for line in inspect.summary(project, box, net)[:80]:
        print(f"  {line}")
    return 0


def _load_project(board: str, source: str = "current") -> fixes.KicadProject:
    """The board's KiCad project with its config; ``source="unrouted"``: the board before ``routes.toml``."""
    project = fixes.KicadProject.load(paths.kicad_dir(board), board)
    if source == "unrouted":
        project.pcb = sexpr.load(paths.work_dir(board) / fixes.UNROUTED_NAME)
    project.config = config.load(board)
    return project


RATSNEST_TOP = 40


def _plane_nets(board: str) -> set[str]:
    """The board's ``[planes] nets``: left out of tscircuit's routing, a via per pad from ``fix``."""
    return set(config.load(board).get("planes", {}).get("nets", []))


def cmd_hotspots(board: str, radius: float) -> int:
    """The last check's DRC errors grouped into spots (clusters), most errors first, with nets and parts nearby."""
    report = paths.reports_dir(board) / "drc.json"
    if not report.exists():
        print(f"{report.relative_to(paths.ROOT)} missing - run `pcb check {board}` first", file=sys.stderr)
        return 1
    project = _load_project(board)
    errors = hotspots.drc_errors(json.loads(report.read_text(encoding="utf-8")))
    errors += [hotspots.Error("sharp_corner", pos, (net,)) for net, pos, _ in fixes.sharp_corners(project)]
    model = board_model.Board.from_project(project)
    xs = [p for e in model.edges for p in (e.points[0][0], e.points[-1][0])]
    ys = [p for e in model.edges for p in (e.points[0][1], e.points[-1][1])]
    origin = ((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2) if xs else None
    pads = routes.board_pads(project)
    spots = hotspots.group(errors, radius)
    for spot in spots:
        for line in hotspots.describe(spot, pads, origin):
            print(line)
    print(f"{len(errors)} error(s) in {len(spots)} spot(s)")
    return 0


def cmd_ratsnest(board: str, source: str) -> int:
    """The unrouted links, longest first, with totals and the cells where links cross most."""
    links = ratsnest.unrouted(_load_project(board, source))
    for k in sorted(links, key=lambda k: (-k.length, k.net, k.a, k.b))[:RATSNEST_TOP]:
        print(f"  {k.length:7.2f} mm  {k.net}: {k.a} -> {k.b}")
    if len(links) > RATSNEST_TOP:
        print(f"  ... {len(links) - RATSNEST_TOP} more")
    cells = ratsnest.cell_crossings(links)
    total = sum(k.length for k in links)
    print(f"{len(links)} unrouted link(s), {total:.1f} mm, {sum(cells.values())} crossing(s)")
    size = ratsnest.CELL_MM
    for (cx, cy), n in cells.most_common(5):
        print(f"  cell ({cx * size:g},{cy * size:g})-({(cx + 1) * size:g},{(cy + 1) * size:g}) mm: {n} crossing(s)")
    return 0


def cmd_place_score(boards: list[str], source: str) -> int:
    """One line per board: ratsnest length and crossings (placement variants side by side)."""
    for board in boards:
        s = ratsnest.score(_load_project(board, source))
        print(f"{board}: {s['links']} link(s), {s['length']:.1f} mm, {s['crossings']} crossing(s)")
    return 0


def _placement_json(board: str) -> Path | None:
    """The circuit JSON of the placement gate (else of the routed build); ``None`` (and a message) without one."""
    raw = paths.raw_dir(board)
    found = next(
        (p for p in (raw / f"{board}.unrouted.circuit.json", raw / f"{board}.circuit.json") if p.exists()), None
    )
    if found is None:
        print(f"no circuit JSON in {raw.relative_to(paths.ROOT)} - run `pcb build {board}` first", file=sys.stderr)
    return found


def cmd_place_suggest(board: str, everything: bool) -> int:
    """Positions + turns for the passives that serve one chip pin, as TSX edits, with the ratsnest change
    (``check.suggest``); writes nothing."""
    if (path := _placement_json(board)) is None:
        return 1
    circuit = json.loads(path.read_text(encoding="utf-8"))
    planes = config.load(board).get("planes", {}).get("nets", [])
    result = suggest.suggest(circuit, placement.load_limits(board), planes, everything=everything)
    result = suggest.with_sources(result, paths.board_source(board).parent, circuit)
    for s in result.suggestions:
        k = s.link
        named = k.target_name not in {k.target_pin, f"pin{k.target_pin}"}
        target = f"{k.target}.{k.target_name}" + (f" (pin {k.target_pin})" if named else "")
        print(
            f"{k.ref} -> {target} on {k.net} [{k.rule}, limit {k.limit:g} mm]: pad {s.before:.1f} -> {s.after:.1f} mm,"
            f" ratsnest {s.ratsnest:+.1f} mm"
        )
        if s.source.file:
            print(f"    {s.source.file}:{s.source.line}  now   {suggest.current(s)}")
        if s.source.note:  # TSX coordinates are not board coordinates: say so, give the board place and the delta
            print(f"    {s.source.note}")
            print(f"    board place: {suggest.edit(s)}  ({suggest.move(s)})")
        else:
            print(f"    {' ' * len(f'{s.source.file}:{s.source.line}')}  edit  {suggest.edit(s)}  ({suggest.move(s)})")
    for link, why in result.stuck:
        print(f"{link.ref} -> {link.target} pin {link.target_pin} [{link.rule}, {link.distance:.1f} mm]: {why}")
    (before, crossed), (after, crossing) = result.before, result.after
    print(
        f"{path.name}: {result.candidates} part(s) to place, {len(result.suggestions)} suggestion(s),"
        f" {len(result.stuck)} without one; ratsnest {before:.1f} -> {after:.1f} mm ({after - before:+.1f}),"
        f" crossings {crossed} -> {crossing} (all suggestions applied)"
    )
    return 0


def cmd_place_check(board: str) -> int:
    """Placement findings from the circuit JSON of the placement gate (else of the routed build); writes nothing,
    ``check`` records them in findings.toml. Accepted ones (findings.toml) are listed as such."""
    if (circuit := _placement_json(board)) is None:
        return 1
    analysis, found = placement.run(json.loads(circuit.read_text(encoding="utf-8")), placement.load_limits(board))
    accepted = {f.id for f in findings.load(board) if not f.blocking}
    for f in found:
        print(f"  [{'accepted' if f.id in accepted else 'warning'}] {f.line()}")
    print(
        f"{circuit.name}: {len(analysis.links)} part(s) next to a pin, {len(analysis.edges)} side-entry connector(s);"
        f" {len(found)} placement finding(s), {sum(f.id in accepted for f in found)} accepted"
    )
    return 0


POST_FILL_ATTEMPTS = 4


def _pad_spots(result: kicad.CheckResult) -> set[tuple[str, tuple[float, float]]]:
    """(net, position) of the pads KiCad reports unconnected, rounded so two runs compare."""
    return {(net, (round(x, 3), round(y, 3))) for net, (x, y) in result.unconnected_pads()}


def _stitch_pour_gaps(
    project: Path, board: str, pcb: Path, reports: Path, drc: kicad.CheckResult, *, islands: bool = False
) -> tuple[kicad.CheckResult, list[str]]:
    """Stitching vias where the refilled pour no longer reaches: pads first (kept if KiCad then reports fewer
    unconnected items), then cut-off pour pieces (kept unless it reports more, or a pad loses its connection; also
    with nothing unconnected yet if ``islands``). Returns the new DRC result and the changes."""
    out: list[str] = []
    if pads := drc.unconnected_pads():  # pads their pour can't reach: a via to the net's plane
        loaded, stitched = fixes.KicadProject.load(project, board), pcb.read_bytes()
        changes = fixes.stitch_unconnected_pads(loaded, pads)
        if any("stitching via" in c for c in changes):
            loaded.save()
            fewer = kicad.run_drc(pcb, reports / "drc.json")
            if fewer.unconnected < drc.unconnected:
                drc = fewer
            else:
                pcb.write_bytes(stitched)
                drc = kicad.run_drc(pcb, reports / "drc.json")
        out += changes
    if drc.unconnected or islands:  # pour pieces cut off by tracks: a stitching via each into the plane below
        stitched = pcb.read_bytes()
        # refilled with islands kept first: a piece fenced in by tracks is deleted by KiCad, stitching never saw it
        loaded = fixes.KicadProject.load(project, board)
        if fixes.set_island_removal(loaded, fixes.ISLANDS_KEPT):
            loaded.save()
            kicad.run_drc(pcb, reports / "drc.json")  # refills (and saves) with the islands
            loaded = fixes.KicadProject.load(project, board)
        old_vias = {c for _, c, _, _ in fixes.copper_vias(loaded)}
        changes = fixes.stitch_pour_islands(loaded)
        fixes.set_island_removal(loaded, fixes.ISLANDS_REMOVED)
        loaded.save()
        if changes:
            fewer = kicad.run_drc(pcb, reports / "drc.json")
            # stitches into a piece that floats too go (only the new ones: a pad's own via may dangle until stitched)
            if dangling := [q for q in fewer.spots_of("via_dangling") if all(math.dist(q, c) > 1e-3 for c in old_vias)]:
                loaded = fixes.KicadProject.load(project, board)
                if dropped := fixes.drop_vias_at(loaded, dangling):
                    loaded.save()
                    fewer = kicad.run_drc(pcb, reports / "drc.json")
                    changes = [*changes, *dropped]
            # not "fewer": a piece KiCad had deleted (a pocket fenced in by tracks) counted as nothing before; its
            # stitch only shows later, when the pads it reaches lose their tracks to the prune
            if fewer.unconnected <= drc.unconnected and not _pad_spots(fewer) - _pad_spots(drc):
                drc = fewer
                out += changes
            else:
                pcb.write_bytes(stitched)
                drc = kicad.run_drc(pcb, reports / "drc.json")
                out.append(f"{len(changes)} stitching via(s) for pour pieces undone (more unconnected items)")
        else:
            pcb.write_bytes(stitched)
    return drc, out


def cmd_check(board: str, *, strict: bool = False) -> int:
    project, reports = paths.kicad_dir(board), paths.reports_dir(board)
    pcb = project / f"{board}.kicad_pcb"
    with ThreadPoolExecutor(max_workers=2) as pool, _phase("ERC + DRC"):  # independent kicad-cli processes
        erc_job = pool.submit(kicad.run_erc, project / f"{board}.kicad_sch", reports / "erc.json")
        drc_job = pool.submit(kicad.run_drc, pcb, reports / "drc.json")
        erc, drc = erc_job.result(), drc_job.result()
    # fixes that need KiCad's zone fill; refill + DRC again. Where that loses a connection,
    # retry keeping the tracks around the reported spots, then prune only the tracks at acute
    # angles; give up (restore) after a few tries
    post_fill_started = time.monotonic()
    # pour pieces the fill cut off (KiCad deletes a pocket fenced in by tracks): stitched before the prune judges
    drc, stitched = _stitch_pour_gaps(project, board, pcb, reports, drc, islands=True)
    for change in stitched:
        print(f"  post-fill: {change}")
    backup, before = pcb.read_bytes(), drc.unconnected
    before_pads = _pad_spots(drc)
    keep: list[tuple[float, float]] = []
    acute = drc.spots_of("track_angle")  # the fallback prunes only the tracks at acute angles
    for attempt in range(POST_FILL_ATTEMPTS):
        only = acute if attempt >= POST_FILL_ATTEMPTS // 2 else None
        changes = fixes.apply_post_fill(
            fixes.KicadProject.load(project, board),
            keep,
            only,
            progress=_STAGES.say,  # one line per post-fill step (no-op with --quiet)
        )
        if not changes:
            break
        drc = kicad.run_drc(pcb, reports / "drc.json")
        if drc.unconnected > before or _pad_spots(drc) - before_pads:
            # pour pieces / pads the pruned tracks used to reach: stitch them before judging the attempt (judged
            # without, every attempt failed on losses the stitching after the loop would have repaired)
            drc, stitched = _stitch_pour_gaps(project, board, pcb, reports, drc)
            changes += stitched
        if drc.unconnected > before and attempt == POST_FILL_ATTEMPTS - 1:  # last resort: broken nets go back
            loaded = fixes.KicadProject.load(project, board)
            loaded.before_track_fixes = sexpr.loads(backup.decode("utf-8"))
            changes += fixes.restore_nets(loaded, drc.unconnected_nets() - _plane_nets(board))
            loaded.save()
            drc = kicad.run_drc(pcb, reports / "drc.json")
        # kept only if no pad lost its connection: the count alone can hide a new loss behind a fixed item
        lost = _pad_spots(drc) - before_pads
        if drc.unconnected <= before and not lost:
            for change in changes:
                print(f"  post-fill: {change}")
            break
        keep += [pos for _, pos in sorted(lost)] or drc.unconnected_spots()
        pcb.write_bytes(backup)
    else:
        print(f"  post-fill: gave up after {POST_FILL_ATTEMPTS} attempts, board left as filled")
        drc = kicad.run_drc(pcb, reports / "drc.json")
    print(f"  time: post-fill up to here {time.monotonic() - post_fill_started:.0f} s")
    drc, stitched = _stitch_pour_gaps(project, board, pcb, reports, drc)
    for change in stitched:
        print(f"  post-fill: {change}")
    if dangling := drc.spots_of("via_dangling"):  # e.g. a stitch joining two floating pour pieces
        backup = pcb.read_bytes()
        loaded = fixes.KicadProject.load(project, board)
        if dropped := fixes.drop_vias_at(loaded, dangling):
            loaded.save()
            after = kicad.run_drc(pcb, reports / "drc.json")
            if after.unconnected <= drc.unconnected and not _pad_spots(after) - _pad_spots(drc):
                drc = after
                for change in dropped:
                    print(f"  post-fill: {change}")
            else:
                pcb.write_bytes(backup)
                drc = kicad.run_drc(pcb, reports / "drc.json")
                print("  post-fill: dangling vias kept, removing them disconnected something")
    loaded = fixes.KicadProject.load(project, board)
    if fixes.sharp_corners(loaded):  # nets restored as routed skipped the clean-up: touch up their corners, kept
        backup = pcb.read_bytes()  # only if KiCad finds nothing newly unconnected
        if touched := fixes.corner_touch_up(loaded):
            loaded.save()
            after = kicad.run_drc(pcb, reports / "drc.json")
            if after.unconnected <= drc.unconnected and not _pad_spots(after) - _pad_spots(drc):
                drc = after
                for change in touched:
                    print(f"  corner touch-up: {change}")
            else:
                pcb.write_bytes(backup)
                drc = kicad.run_drc(pcb, reports / "drc.json")
                print("  corner touch-up: undone, it disconnected something")
            loaded = fixes.KicadProject.load(project, board)
    folds = fixes.drop_folded_back_tracks  # again after the split: a fold onto a T's foot only shows as one then
    if split := folds(loaded) + fixes.split_at_tees(loaded) + folds(loaded):  # last: KiCad measures a T
        # only at a vertex reliably; a fold left by the clean-up is an acute angle to it
        backup = pcb.read_bytes()
        loaded.save()
        after = kicad.run_drc(pcb, reports / "drc.json")
        if after.unconnected <= drc.unconnected and not _pad_spots(after) - _pad_spots(drc):
            drc = after
            for change in split:
                print(f"  post-fill: {change}")
        else:
            pcb.write_bytes(backup)
            drc = kicad.run_drc(pcb, reports / "drc.json")
        loaded = fixes.KicadProject.load(project, board)
    if drc.errors:  # a last local touch-up of what is left (a T the split exposed, a gap a hair short), kept only
        backup = pcb.read_bytes()  # if KiCad then reports fewer errors and nothing lost its connection
        touched = (
            fixes.tuck_corners_into_pads(loaded)
            + fixes.reroute_tracks(loaded)
            + folds(loaded)
            + fixes.square_tees(loaded)
            + fixes.push_tracks_clear(loaded)
            + fixes.split_at_tees(loaded)
            + folds(loaded)
        )
        if touched:
            loaded.save()
            after = kicad.run_drc(pcb, reports / "drc.json")
            if (
                after.errors < drc.errors
                and after.unconnected <= drc.unconnected
                and not _pad_spots(after) - _pad_spots(drc)
            ):
                drc = after
                for change in touched:
                    print(f"  final touch-up: {change}")
            else:
                pcb.write_bytes(backup)
                drc = kicad.run_drc(pcb, reports / "drc.json")
            loaded = fixes.KicadProject.load(project, board)
    corners = fixes.sharp_corners(loaded)
    unpoured = fixes.unpoured_copper_layers(loaded)
    summary = [str(erc), str(drc), drc.silk_summary(), f"Track bends: {len(corners)} sharper than 135 deg"]
    summary += [
        f"  [error] sharp_corner: {net} bend of {a:.1f} deg @ ({x:.3f}, {y:.3f}) mm" for net, (x, y), a in corners
    ]
    summary += [f"  [warning] unlabelled_connector: {w}" for w in fixes.unlabelled_connectors(loaded)]
    splits = fixes.split_crossings(loaded)
    summary.append(f"Plane splits: {len(splits)} track(s) crossing a region edge")
    summary += [f"  [warning] split_crossing: {w}" for w in splits[:40]]
    summary.append(f"Pours: {len(unpoured)} copper layer(s) without a plane")
    summary += [f"  [error] no_pour: {layer} - add a <copperpour> (GND or a supply net) on it" for layer in unpoured]
    tp_lines, tp_severity = testpoints.findings(
        testpoints.parts(loaded.pcb), loaded.sch, config.load(board).get("testpoints")
    )
    summary.append(f"Test points: {len(tp_lines)} rail / net without one")
    summary += tp_lines
    tp_errors = len(tp_lines) if tp_severity == "error" else 0
    report = verify.run(board, strict=strict)  # simulations, required sims, netlist checks, findings.toml
    summary += report.lines
    errors = erc.errors + drc.errors + len(corners) + len(unpoured) + tp_errors + (report.issues if strict else 0)
    passed = not errors
    _write_check_status(board, pcb, passed, strict_passed=passed and not report.issues)
    verdict = "PASSED" if passed else f"FAILED ({errors} error(s))"
    if passed and report.issues:
        verdict += f" with {report.issues} verification warning(s) (`check --strict` fails on them; `fab` needs it)"
    summary.append(f"check: {verdict}")
    print("\n".join(summary))
    (paths.board_out(board) / "check.txt").write_text("\n".join(summary) + "\n", encoding="utf-8")
    _written(paths.board_out(board) / "check.txt")
    loaded.config = config.load(board)  # [planes] nets are joined by their plane, not ratsnest links
    run = history.snapshot(  # regression table: what got worse since the previous check run
        erc=erc.violations,
        drc=drc.violations,
        unrouted=drc.unconnected,
        sharp_corners=len(corners),
        warnings=sum("[warning]" in line for line in summary),
        board=history.board_metrics(loaded),
        passed=passed,
    )
    print("\n".join(history.record(reports / "history.json", run)))
    svg = kicad.export_board_svg(pcb, paths.board_out(board) / "board.svg")  # the filled, final board
    _png(svg, paths.preview_dir(board) / "board.png", BOARD_PNG_WIDTH)
    _write_index(board)
    return 0 if passed else 1


BOARD_PNG_WIDTH = 2400


def _write_index(board: str) -> None:
    """``out/<board>/README.md``: what to open, the check verdict, the fab files - one place to start."""
    out = paths.board_out(board)
    check = out / "check.txt"
    verdict = check.read_text(encoding="utf-8").splitlines()[-1] if check.exists() else "check: not run yet"
    lines = [
        f"# {board}",
        "",
        f"Generated by VibePCB from `boards/{board}/` - don't edit here; rebuild with `hatch run pcb all {board}`.",
        "",
        f"- **{verdict}** - details: [check.txt](check.txt)",
        f"- **KiCad project**: [kicad/{board}.kicad_pro](kicad/{board}.kicad_pro) (open in KiCad)",
        "- **Previews**: [board.svg](board.svg) (top copper + silkscreen), [schematic.svg](schematic.svg)",
    ]
    fab = out / "fab"
    if fab.is_dir() and any(fab.iterdir()):
        files = ", ".join(f"[{f.name}](fab/{f.name})" for f in sorted(fab.iterdir()))
        lines.append(f"- **Fab** (JLCPCB upload: gerbers zip, BOM, CPL): {files}")
    else:
        lines.append(f"- **Fab**: not made yet - `hatch run pcb fab {board}` (only for a board that passes check)")
    if (out / "cost.txt").exists():
        lines.append("- **Cost** (hand-assembled batch, LCSC parts + bare boards): [cost.txt](cost.txt)")
    lines += ["", "Internals (tscircuit output, JSON reports, PNG previews for the agent) are in `.work/`."]
    (out / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _board_hash(pcb: Path) -> str:
    return hashlib.sha256(pcb.read_bytes()).hexdigest()


def _write_check_status(board: str, pcb: Path, passed: bool, *, strict_passed: bool = False) -> None:
    """``reports/check.json``: the verdict of the last ``check`` (``strict_passed``: no verification issue
    either, what ``fab`` needs) and the board it was for."""
    status = {"passed": passed, "strict_passed": strict_passed, "board_sha256": _board_hash(pcb)}
    (paths.reports_dir(board) / "check.json").write_text(json.dumps(status, indent=2), encoding="utf-8")


def _check_passed(board: str, pcb: Path, *, strict: bool = False) -> bool:
    """Whether the last ``check`` passed (``strict``: in strict mode) on the board as it is now."""
    path = paths.reports_dir(board) / "check.json"
    try:
        status = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool(status.get("strict_passed" if strict else "passed")) and status.get("board_sha256") == _board_hash(pcb)


def cmd_fab(board: str) -> int:
    pcb = paths.kicad_dir(board) / f"{board}.kicad_pcb"
    if not _check_passed(board, pcb, strict=True):
        print(f"error: `pcb check {board} --strict` has not passed on this board - fab files need a strict pass",
              file=sys.stderr)  # fmt: skip
        return 1
    # build/export run with the parts engine off (no network lookups); do the availability check once, here
    source = paths.board_source(board)
    if source.exists():
        with _phase("part availability (tscircuit parts engine)"):
            warnings = tscircuit.availability_warnings(tscircuit.prepared_source(source, paths.work_dir(board) / "src"))
        print("\n".join(f"  {w}" for w in warnings) if warnings else "  all parts available")
    with _phase("fab exports (gerbers, BOM, CPL, PDF, renders)"):
        circuit = paths.raw_dir(board) / f"{board}.circuit.json"
        flipped = tscircuit.anode_first_refs(circuit) if circuit.exists() else set()
        fab_files = kicad.export_fab(
            pcb, paths.board_out(board) / "fab", paths.work_dir(board) / "fab", rotate_180=flipped
        )
    if flipped:
        print(f"  CPL: {', '.join(sorted(flipped))} turned 180 deg (pad 1 = anode; JLCPCB: cathode = pad 1)")
    for f in fab_files:
        print(f"  {f.relative_to(paths.ROOT)}")
        _written(f)
    for f in _write_bringup(board):
        print(f"  {f.relative_to(paths.ROOT)}")
        _written(f)
    with _phase("assembly drawings (PDF + HTML)"):
        written = _write_assembly(board)
    for f in written:
        print(f"  {f.relative_to(paths.ROOT)}")
        _written(f)
    _write_index(board)
    return 0


def _write_assembly(board: str) -> list[Path]:
    """``<board>-assembly.pdf`` / ``.html`` into ``out/<board>/fab/`` from the checked board (+ fab BOM)."""
    pcb = paths.kicad_dir(board) / f"{board}.kicad_pcb"
    fab = paths.board_out(board) / "fab"
    circuit = paths.raw_dir(board) / f"{board}.circuit.json"
    bom = fab / f"{board}-bom.csv"
    rails = intent.load(board).rails
    return assembly_draw.write(pcb, fab, paths.work_dir(board) / "assembly", circuit_json=circuit if circuit.exists()
                               else None, bom_csv=bom if bom.exists() else None, rails=rails)  # fmt: skip


def cmd_guide(args: argparse.Namespace) -> int:
    """Assembly guide from a kit folder (no KiCad board): see :mod:`vibepcb.output.assembly_kit`."""
    root = Path(args.folder).resolve()
    if args.action == "init":
        if not root.is_dir():
            print(f"error: {root} is not a folder", file=sys.stderr)
            return 1
        files = assembly_kit.discover(root)
        for key in ("bom", "cpl", "gerbers", "schematic", "top", "bottom"):
            given = getattr(args, key)
            if given:
                files[key] = Path(given).resolve()
        lookup = None if args.offline else cost.package
        spec, notes = assembly_kit.init(root, files, name=args.name, lookup=lookup)
        for key, path in sorted(files.items()):
            print(f"  {key:10} {path.name}")
        print(f"wrote {spec}")
        for note in notes:
            print(f"  TODO {note}")
        if "schematic" in files and files["schematic"].suffix.lower() == ".pdf" and shutil.which("pdftotext"):
            text = root / assembly_kit.OUT / "schematic.txt"
            text.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["pdftotext", "-layout", str(files["schematic"]), str(text)], check=False)
            print(f"  schematic text for grep: {text}")
        return 0
    kit = assembly_kit.load(root)
    if args.action == "grid":
        print(assembly_kit.grid_image(kit, args.side, tuple(args.area) if args.area else None, step=args.step))
        return 0
    with _phase("assembly guide (PDF + HTML) + check images"):
        written = [] if kit.problems else assembly_kit.write(kit)
        written += assembly_kit.check_images(kit)
    print(assembly_kit.summary(kit), end="")
    for f in written:
        print(f"  {f}")
    return 1 if kit.problems else 0


def cmd_assembly(board: str) -> int:
    pcb = paths.kicad_dir(board) / f"{board}.kicad_pcb"
    if not pcb.exists():
        print(f"error: {pcb.relative_to(paths.ROOT)} not found - run `pcb fix {board}` and `pcb check {board}`",
              file=sys.stderr)  # fmt: skip
        return 1
    if not _check_passed(board, pcb):
        print(f"warning: `pcb check {board}` has not passed on this board - the drawings show it as it is",
              file=sys.stderr)  # fmt: skip
    with _phase("assembly drawings (PDF + HTML)"):
        written = _write_assembly(board)
    for f in written:
        print(f"  {f.relative_to(paths.ROOT)}")
        _written(f)
    _write_index(board)
    return 0


def _write_bringup(board: str) -> list[Path]:
    """The bring-up sheet and the firmware pin header into ``out/<board>/fab/``."""
    project = fixes.KicadProject.load(paths.kicad_dir(board), board)
    circuit = paths.raw_dir(board) / f"{board}.circuit.json"
    data = bringup.collect(project, circuit if circuit.exists() else None)
    fab = paths.board_out(board) / "fab"
    fab.mkdir(parents=True, exist_ok=True)
    sheet, header = fab / f"{board}-bringup.md", fab / f"{board}-pins.h"
    sheet.write_text(bringup.render_sheet(board, data), encoding="utf-8")
    written = [sheet]
    if text := bringup.render_header(board, data):
        header.write_text(text, encoding="utf-8")
        written.append(header)
    elif header.exists():
        header.unlink()
    return written


def cmd_bringup(board: str) -> int:
    with _phase("bring-up sheet + pin header"):
        written = _write_bringup(board)
    for f in written:
        print(f"  {f.relative_to(paths.ROOT)}")
        _written(f)
    _write_index(board)
    return 0


def cmd_review(board: str, *, run: bool = False, merge: bool = False) -> int:
    if not merge:
        with _phase("review package"):
            folder, work_items = review.write_package(board)
        print(f"  {review.display_path(folder)}/: {len(work_items)} checklist item(s) to answer")
        if not run:
            print(
                f"  reviewer (fresh context, e.g. the pcb-reviewer subagent): {review.reviewer_prompt(board)}\n"
                f"  then: pcb review {board} --merge"
            )
            return 0
        cmd = (
            shlex.split(os.environ["VIBEPCB_REVIEWER"])
            if os.environ.get("VIBEPCB_REVIEWER")
            else review.reviewer_command()
        )
        if shutil.which(cmd[0]) is None:
            print(f"error: reviewer command {cmd[0]!r} not found (set $VIBEPCB_REVIEWER)", file=sys.stderr)
            return 1
        with _phase("reviewer agent (a new session; minutes)"):
            result = subprocess.run([*cmd, review.reviewer_prompt(board)], cwd=paths.ROOT, check=False)
        if result.returncode != 0:
            print(f"error: the reviewer exited with {result.returncode}", file=sys.stderr)
            return 1
    lines, _ = review.merge(board)  # open findings are for `check` to judge
    print("\n".join(lines))
    return 0


def cmd_publish(board: str) -> int:
    """Copy what a visitor needs for a first look into ``boards/<board>/hardware/`` (committed):
    schematic PDF, layout PDF + PNGs, 3D renders, BOM and the KiCad project - no fab files."""
    project = paths.kicad_dir(board)
    pcb = project / f"{board}.kicad_pcb"
    if not _check_passed(board, pcb):
        print(f"error: `pcb check {board}` has not passed on this board - run it (and fix the board) first",
              file=sys.stderr)  # fmt: skip
        return 1
    target = paths.board_source(board).parent / "hardware"
    written = kicad.publish_project(project, board, target / "kicad")
    written += kicad.export_docs(pcb, target)
    written += kicad.export_layout(pcb, target)
    for f in written:
        print(f"  {f.relative_to(paths.ROOT)}")
    return 0


def cmd_docs() -> int:
    target = paths.DOCS_DIR / "tscircuit-llms.txt"
    target.parent.mkdir(exist_ok=True)
    with urllib.request.urlopen(TSCIRCUIT_LLM_DOCS, timeout=60) as response:
        target.write_bytes(response.read())
    print(f"saved {target.relative_to(paths.ROOT)} - grep it for component props/examples")
    return 0


def cmd_part_fetch(mpn: str, manufacturer: str | None, datasheet: str | None) -> int:
    if datasheet:
        info = fetch.PartInfo(mpn, manufacturer or "", "", "", datasheet, "unknown", "manual")
        with contextlib.suppress(fetch.FetchError):
            found = fetch.lookup(mpn, manufacturer=manufacturer)
            found.datasheet_url = datasheet
            info = found
    else:
        info = fetch.lookup(mpn, manufacturer=manufacturer)
    for key, value in (
        ("part", info.mpn),
        ("manufacturer", info.manufacturer or "?"),
        ("description", info.description),
        ("package", info.package or "?"),
        ("lifecycle", info.lifecycle),
        ("source", info.source),
    ):
        print(f"{key:13}{value}")
    if info.lifecycle not in ("active", "unknown"):
        print(f"warning: {info.mpn} is {info.lifecycle}", file=sys.stderr)
    try:
        pdf = fetch.download_datasheet(info)
    except fetch.FetchError as e:
        print(f"warning: {e}", file=sys.stderr)
    else:
        info.datasheet = str(pdf)
        print(f"{'datasheet':13}{pdf}" + (" (+ .txt)" if pdf.with_suffix(".txt").is_file() else ""))
    target = part_build.spec_path(info.mpn)
    if target.is_file():
        print(f"spec exists: {target.relative_to(paths.ROOT)} (left as it is)")
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        spec.skeleton(
            mpn=info.mpn,
            manufacturer=info.manufacturer,
            description=info.description,
            datasheet=info.datasheet_url,
            source=info.source,
            lifecycle=info.lifecycle,
            package_hint=info.package,
        ),
        encoding="utf-8",
    )
    print(f"spec skeleton: {target.relative_to(paths.ROOT)} - fill in [package] and [[pin]] from the datasheet")
    _written(target)
    return 0


def cmd_part_build(mpn: str, standard_name: str, *, check: bool) -> int:
    built = part_build.build(mpn, standard_name=standard_name)
    for svg in built.previews:
        _png(svg, svg.with_suffix(".png"), 800)
    for note in built.notes:
        print(f"note: {note}")
    print(f"symbol {built.symbol.name}, footprint {built.footprint.name}: {built.dir.relative_to(paths.ROOT)}/")
    _written(built.dir)
    if not check:
        return 0
    report = part_check.run(built)
    target = built.dir / "check.txt"
    target.write_text(report.text(), encoding="utf-8")
    print(report.text(), end="")
    _written(target)
    return 0 if report.ok else 1


def cmd_part_export(mpn: str, standard_name: str, altium: str) -> int:
    built = part_build.build(mpn, standard_name=standard_name)
    report = part_check.run(built)
    if not report.ok:
        print(report.text(), end="")
        print(f"error: {mpn} fails its check; fix the spec before exporting", file=sys.stderr)
        return 1
    for path in part_altium.export(built, Path(altium)):
        print(f"  {path}")
    return 0


def cmd_part(args: argparse.Namespace) -> int:
    try:
        match args.action:
            case "fetch":
                return cmd_part_fetch(args.mpn, args.manufacturer, args.datasheet)
            case "build" | "check" | "all":
                return cmd_part_build(args.mpn, args.standard, check=args.action != "build")
            case _:
                if not args.altium:
                    print("error: export needs --altium <dir>", file=sys.stderr)
                    return 2
                return cmd_part_export(args.mpn, args.standard, args.altium)
    except (fetch.FetchError, spec.SpecError, standard.StandardError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def cmd_doctor() -> int:
    checks = doctor.collect()
    print(doctor.table(checks))
    return doctor.exit_code(checks)


def cmd_rules(board: str) -> int:
    if not paths.board_source(board).exists():
        print(f"error: no board {board!r} (boards/{board}/index.circuit.tsx)", file=sys.stderr)
        return 1
    ruleset = rules.merge(config.load(board))
    if ruleset is None:
        print(f"{board}: no [rules] in vibepcb.toml (available profiles: {', '.join(rules.available())})")
        return 0
    print("\n".join(rules.table(ruleset)))
    return 0


def cmd_cost(board: str, qty: int | None = None) -> int:
    pcb = paths.kicad_dir(board) / f"{board}.kicad_pcb"
    if not pcb.exists():
        print(f"error: no KiCad project - run `pcb fix {board}` first", file=sys.stderr)
        return 1
    settings = dict(config.load(board).get("cost", {}))
    if qty is not None:
        settings["qty"] = qty
    with _phase("BOM (kicad-cli) + LCSC prices"):
        bom = kicad.export_bom(pcb, paths.work_dir(board) / "cost" / f"{board}-bom.csv")
        text = cost.render(board, cost.estimate(pcb, bom, settings))
    target = paths.board_out(board) / "cost.txt"
    target.write_text(text, encoding="utf-8")
    print(text, end="")
    _written(target)
    _write_index(board)
    return 0


KICAD_COMMANDS = ("fix", "check", "all", "fab", "assembly", "publish", "cost")  # the ones that run kicad-cli


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vibepcb", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in (
        "new", "build", "fix", "route", "inspect", "check", "all", "fab", "bringup", "assembly", "review", "publish"
    ):  # fmt: skip
        command_parser = sub.add_parser(name)
        command_parser.add_argument("board")
        if name in ("check", "all"):
            command_parser.add_argument(
                "--strict", action="store_true", help="failed sims, assumed ranges and open findings fail the check"
            )
        if name in ("build", "fix", "check", "all", "fab"):
            command_parser.add_argument(
                "--quiet", action="store_true", help="no stage log / live tsci output / summary (the old output)"
            )
        if name in ("build", "all"):
            command_parser.add_argument("--fast", action="store_true", help="router effort 2x (quick experiments)")
        if name == "inspect":
            command_parser.add_argument("--area", nargs=4, type=float, metavar=("X0", "Y0", "X1", "Y1"))
            command_parser.add_argument("--net", help="net pattern drawn at full strength, others dimmed")
            command_parser.add_argument("--layer", action="append", help="copper layer to draw (repeatable)")
            command_parser.add_argument("--scale", type=float, default=40.0, help="pixels per mm")
            command_parser.add_argument("--source", choices=["current", "unrouted"], default="current")
        if name == "review":
            mode = command_parser.add_mutually_exclusive_group()
            mode.add_argument("--run", action="store_true", help="start the reviewer agent, then merge its answers")
            mode.add_argument("--merge", action="store_true", help="validate and record the answers already written")
        if name == "route":
            command_parser.add_argument("--only", help="route only nets matching this pattern")
            command_parser.add_argument("--dry-run", action="store_true", help="report, don't save")
            command_parser.add_argument(
                "--drc", action="store_true", help="KiCad DRC on the result (rough: no clean-up)"
            )
    clone_parser = sub.add_parser("clone")
    clone_parser.add_argument("board")
    clone_parser.add_argument("new", help="name of the copy (boards/<new>, out/<new>)")
    padtable_parser = sub.add_parser("padtable")
    padtable_parser.add_argument("board")
    padtable_parser.add_argument("refs", nargs="+", help="parts whose pad positions go into boards/<board>/pads.ts")
    hotspots_parser = sub.add_parser("hotspots")
    hotspots_parser.add_argument("board")
    hotspots_parser.add_argument("--radius", type=float, default=1.5, help="errors closer than this (mm) share a spot")
    ratsnest_parser = sub.add_parser("ratsnest")
    ratsnest_parser.add_argument("board")
    score_parser = sub.add_parser("place-score")
    score_parser.add_argument("boards", nargs="+", help="boards to compare (e.g. `clone` variants)")
    sub.add_parser("place-check").add_argument("board")
    suggest_parser = sub.add_parser("place-suggest")
    suggest_parser.add_argument("board")
    suggest_parser.add_argument(
        "--all", action="store_true", dest="everything", help="also parts within their limit that can get closer"
    )
    for p in (ratsnest_parser, score_parser):
        p.add_argument("--source", choices=["current", "unrouted"], default="current")
    cost_parser = sub.add_parser("cost")
    cost_parser.add_argument("board")
    cost_parser.add_argument("--qty", type=int, help="boards to build (default: [cost] qty, else 5)")
    part_parser = sub.add_parser("part", help="components from a part number (see PART-PLAN.md)")
    part_parser.add_argument("action", choices=["fetch", "build", "check", "all", "export"])
    part_parser.add_argument("mpn")
    part_parser.add_argument("--manufacturer", help="pick the maker when several list the MPN")
    part_parser.add_argument("--datasheet", help="datasheet URL or file, when no distributor answers")
    part_parser.add_argument("--standard", default="altium-students-2022", help="rules/parts/<name>.toml")
    part_parser.add_argument("--altium", help="export: folder for the Altium import set")
    guide_parser = sub.add_parser("guide", help="assembly guide from BOM + pick-and-place + renders (no KiCad board)")
    guide_parser.add_argument("action", choices=["init", "build", "grid"])
    guide_parser.add_argument("folder", help="the kit folder (its assembly.toml)")
    for key in ("bom", "cpl", "gerbers", "schematic", "top", "bottom"):
        guide_parser.add_argument(f"--{key}", help=f"init: the {key} file (default: guessed from the file names)")
    guide_parser.add_argument("--name", help="init: board name (default: the folder name)")
    guide_parser.add_argument("--offline", action="store_true", help="init: no LCSC package lookup")
    guide_parser.add_argument("--side", choices=["top", "bottom"], default="top", help="grid: which picture")
    guide_parser.add_argument("--area", nargs=4, type=float, metavar=("X0", "Y0", "X1", "Y1"),
                              help="grid: zoom (mm, pick-and-place frame)")  # fmt: skip
    guide_parser.add_argument("--step", type=float, default=1.0, help="grid: line spacing in mm (labels every 5)")
    sub.add_parser("rules").add_argument("board")
    sub.add_parser("list")
    sub.add_parser("docs")
    sub.add_parser("doctor")
    args = parser.parse_args(argv)
    _OUTPUTS.clear()
    _set_verbose(quiet=getattr(args, "quiet", False))
    if args.command in KICAD_COMMANDS and (warning := kicad.version_warning()):
        print(warning, file=sys.stderr)

    try:
        match args.command:
            case "list":
                print("\n".join(paths.list_boards()))
                return 0
            case "docs":
                return cmd_docs()
            case "doctor":
                return cmd_doctor()
            case "rules":
                return cmd_rules(args.board)
            case "part":
                return cmd_part(args)
            case "cost":
                return cmd_cost(args.board, args.qty)
            case "guide":
                return cmd_guide(args)
            case "clone":
                return cmd_clone(args.board, args.new)
            case "padtable":
                return cmd_padtable(args.board, args.refs)
            case "hotspots":
                return cmd_hotspots(args.board, args.radius)
            case "ratsnest":
                return cmd_ratsnest(args.board, args.source)
            case "place-score":
                return cmd_place_score(args.boards, args.source)
            case "place-check":
                return cmd_place_check(args.board)
            case "place-suggest":
                return cmd_place_suggest(args.board, args.everything)
            case "all":
                return (
                    cmd_build(args.board, fast=args.fast)
                    or cmd_fix(args.board)
                    or cmd_check(args.board, strict=args.strict)
                )
            case command:
                if command == "build":
                    return cmd_build(args.board, fast=args.fast)
                if command == "inspect":
                    return cmd_inspect(args.board, args.area, args.net, args.layer, args.scale, args.source)
                if command == "route":
                    return cmd_route(args.board, only=args.only, dry_run=args.dry_run, drc=args.drc)
                if command == "check":
                    return cmd_check(args.board, strict=args.strict)
                if command == "review":
                    return cmd_review(args.board, run=args.run, merge=args.merge)
                handler = {
                    "new": cmd_new,
                    "fix": cmd_fix,
                    "fab": cmd_fab,
                    "bringup": cmd_bringup,
                    "assembly": cmd_assembly,
                    "publish": cmd_publish,
                }
                return handler[command](args.board)
    except (
        tscircuit.TscircuitError,
        kicad.KicadCliError,
        assembly_draw.AssemblyError,
        assembly_kit.KitError,
        config.ConfigError,
        routes.RoutesError,
        FileNotFoundError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        _summary()


if __name__ == "__main__":
    sys.exit(main())
