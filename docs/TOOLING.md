# VibePCB tooling reference

A reusable description of how this project is built, run, checked and tested. Every
name below was checked against the code in `src/vibepcb/`, `tests/`, `pyproject.toml`,
`package.json` and `.pre-commit-config.yaml`.

Contents: 1. Pipeline - 2. Requirements and setup - 3. CLI commands - 4. Hatch scripts -
5. Fixes framework - 6. S-expression module - 7. Track cleaning - 8. Checks and post-fill -
9. Fab outputs - 10. Testing, style, types - 11. External tools - 12. Gotchas -
13. Porting to another project

---

## 1. Pipeline

```
boards/<name>/index.circuit.tsx        source of truth (tscircuit / React TSX)
    │  vibepcb build <name>   placement gate (tsci build --routing-disabled), one routed evaluation, exports from the JSON
    ▼
out/<name>/.work/raw/                  untouched tscircuit output, regenerated each build
    <name>.kicad.zip, <name>.netlist.txt, .pcb.svg, <name>.circuit.json (+ .work/preview/routed.png)
    (no schematic: builds evaluate a copy with schematicDisabled, in .work/src/)
    │  vibepcb fix <name>     unpack zip, rename to <name>.kicad_*, generate the schematic (schgen),
    │                         run registered fixes, schematic.svg (+ .work/preview/schematic.png)
    ▼
out/<name>/kicad/<name>.kicad_pro      KiCad project; open this one in KiCad
    │  vibepcb check <name>   kicad-cli ERC + DRC, refill zones, post-fill fixes, sharp-corner check
    ▼
out/<name>/check.txt, board.svg        (JSON reports and check.json in .work/reports/)
    │  vibepcb fab <name>     gerbers zip, BOM + CPL (JLCPCB format), schematic PDF, 3D renders
    ▼
out/<name>/fab/
```

`vibepcb all <name>` runs build, fix and check in sequence. `out/` is generated and
git-ignored. `out/<name>/README.md` (written by fix / check / fab) says what to open; internals live in
`.work/`. `.work/raw/` is never edited; all changes happen in `kicad/` through the fixes. PNG previews exist only
in `.work/preview/` (an agent can't read SVG); people get SVGs.

Ownership split: tscircuit produces the netlist and placement; KiCad's own tools
(`kicad-cli`) do ERC, DRC, zone refill and fab exports; this project only adds scripted
corrections for systematic export quirks, plus track cleanup and a few hard rules.

---

## 2. Requirements and setup

| Need | How |
|------|-----|
| Python >= 3.12 | `requires-python = ">=3.12"` (code uses `type` aliases) |
| hatch | the project manager; all commands are `hatch run ...` |
| Node.js + npm | not required on the system: `hatch run setup` installs Node LTS into the hatch env via `nodeenv` |
| tscircuit, bun | npm packages from `package.json` (`tscircuit`, `bun`, `@types/react`) |
| KiCad 9 or 10 (`kicad-cli`) | system install (`sudo pacman -S kicad`, winget, brew), or set `$KICAD_CLI`. Needed for `check`, `fab`, `publish`; `fix` uses it for its connectivity safety net and **skips it with a loud warning** if KiCad is missing. Fixes were tuned on KiCad 10, 9 is supported, any other major version gets a warning at startup (`kicad.version_warning`, from `kicad-cli version`) |
| ngspice | optional, `check` runs `boards/<name>/sim/*.cir` decks with it (`ngspice -b`); without it the decks are reported as not run |
| rsvg-convert (or `pip install cairosvg`) | optional, makes the agent's PNG previews in `out/<name>/.work/preview/` from the SVGs; without either, a warning says the previews are missing (`cli._png`) |

Setup sequence:

```bash
hatch run setup          # nodeenv --python-virtualenv --node=lts (only if no node on PATH), then npm install
sudo pacman -S kicad     # or any KiCad >= 9 install; or export KICAD_CLI=/path/to/kicad-cli
hatch run pcb doctor     # checks all of the above, prints OK / WARN / FAIL with a hint each
hatch run pcb docs       # optional: tscircuit LLM docs -> docs/tscircuit-llms.txt
```

`pcb doctor` (`src/vibepcb/core/doctor.py`) checks: node, bun, tsci (`npx --no-install tsci --version`), the tscircuit
patches (below), `kicad-cli` path + version, the KiCad symbol library, rsvg-convert / cairosvg, ngspice (optional)
and, with a 5 s timeout each, the endpoints the tool uses (docs.tscircuit.com, the tscircuit parts engine,
easyeda.com). Exit 1 if anything is FAIL (node, bun, tsci, kicad-cli missing); WARN is for optional things.

Portability: native Windows is handled (`npx.cmd` via `shutil.which`, POSIX import paths written into the prepared
TSX, `spawn` instead of `fork` for the routing workers, UTF-8 decoding of every subprocess through `vibepcb.core.proc`,
KiCad's symbol library found relative to `kicad-cli`). WSL2 runs as-is.

### tscircuit patches

`node_modules/tscircuit` (0.0.2786) carries local fixes, versioned in `patches/tscircuit.json` and re-applied by
`scripts/patch-tscircuit.mjs` as the npm `postinstall` (`npm install`, `hatch run setup`). They are exact text
replacements in 13 dist files (19 patches) (the same code is bundled several times): the `@tscircuit/core` pour export
(`findFloatingCopper` throws on a degenerate pour edge -> skipped, KiCad refills the pours anyway),
`TraceSimplificationSolver` of `@tscircuit/capacity-autorouter` (duplicate-route endpoints threw -> the endpoint
preservation is dropped for that board) and the autorouter input (`getSimpleRouteJsonFromCircuitJson` in core and
the two webworker bundles: nets named in `$VIBEPCB_UNROUTED_NETS` get no connection; `build` sets it to the
`[planes] nets`, whose pads `fixes.plane_pad_vias` connects with a via each, so routing them only blocked room) and
the autorouter's track-to-track / track-to-via gap (`traceClearance`, a constant 0.1 mm in
`@tscircuit/capacity-autorouter` whatever the board says, `"all": true` patches: every occurrence): `build` sets
`$VIBEPCB_TRACE_CLEARANCE` to the board's `minTraceToPadEdgeClearance`, the clearance KiCad's net class gets. Unpatched,
the routes kept 0.115 mm gaps that KiCad's DRC failed at 0.2 mm (open-theremin: 112 router via/track errors -> 0).
tscircuit replays routes from `.tscircuit/cache/` when the input is unchanged: clear it after changing a patch. They were reconstructed by diffing the patched `node_modules` of
VibePCB-smu (which kept `*.orig` files) against a pristine `npm ci` of the same lockfile; the result applies
byte-identically. `node scripts/patch-tscircuit.mjs --check` reports without writing (exit 1 if one is missing).
patch-package is not used: the bundles are minified, so its line diffs would be megabytes. A tscircuit upgrade needs
the patches re-checked (the script says "does not match"); to add one, edit the file in `node_modules` and add
`{file, old, new}` (the smallest unique span) to the JSON.

`hatch run setup` is one script with two commands. The first runs
`python -c "...shutil.which('node')..." || nodeenv --python-virtualenv --node=lts`, so
it skips the Node install when a `node` is already on PATH.

Hatch env (`[tool.hatch.envs.default]`): `installer = "uv"`, `python = "3.12"`,
`features = ["dev"]`, extra dependency `nodeenv`. The env lives in `.hatch/vibepcb`
(`.hatch/` is git-ignored; the basedpyright config points there).

Runtime dependencies: none (`dependencies = []`, stdlib only). KiCad files are edited by
the project's own `sexpr` module because kiutils and kicad-skip drop KiCad 9 data.

---

## 3. CLI commands

Entry point: `vibepcb = "vibepcb.cli:main"` (`[project.scripts]`). From the project,
`hatch run pcb <args>` runs `vibepcb <args>` inside the hatch env. The module
docstring of `cli.py` doubles as `--help` text.

| Command | Does | Writes | Exit code |
|---------|------|--------|-----------|
| `new <board>` | writes a starter board (26x18 mm: header, R1, LED, GND pours, test points TP1 VCC / TP2 GND with silkscreen labels, title) to `boards/<board>/index.circuit.tsx` plus an empty `intent.toml`; refuses if the file exists | `boards/<board>/` | 1 if it exists |
| `build <board> [--fast] [--quiet]` | placement gate: `tsci build --routing-disabled`, stops on placement/outside-board/overlap/clearance errors (about 1 min on a 238-part board); then ONE routed `tsci export -f circuit-json` (stops on `*_error` elements), and `kicad_zip`, netlist, PCB SVG are converted from that JSON; PNG via `rsvg-convert`. tscircuit always evaluates a copy in `out/<board>/.work/src/` with `schematicDisabled` (`tscircuit.prepared_source`: its schematic layout does not scale, `fix` generates the schematic); `--fast` also sets `autorouterEffortLevel="2x"` in that copy | `out/<board>/.work/raw/` | 1 on errors or unknown board |
| `fix <board>` | removes and re-creates `out/<board>/kicad/` from the raw zip (the footprint library `lib/footprints/tscircuit_builtin.pretty` is written from the footprints embedded in the board, `kicad.write_footprint_library`), renames the files to the board name, replaces the schematic with `schgen.write` (from the circuit JSON + the TSX sections), then runs `fixes.apply_all` and prints one line per change; exports `schematic.svg` (+ `.work/preview/schematic.png`, 4000 px) and refreshes `README.md` | `out/<board>/kicad/` | 0 (exceptions reported as `error:`, exit 1) |
| `check <board> [--strict] [--quiet]` | `kicad-cli sch erc`, `kicad-cli pcb drc` (refills zones, saves the board), post-fill loop, sharp-corner, unlabelled-connector and test-point checks (`testpoints.py`, `[testpoints]` in `vibepcb.toml`), split crossings (warning: a track crossing the edge of a region pour on the layer next to it); prints the summary, writes it to `check.txt`, exports `board.svg`; then circuit verification (section 8.3: sims, required sims, netlist and placement checks, `findings.toml`); `--strict` makes its issues errors | `out/<board>/check.txt`, `board.svg`, `.work/reports/`, modifies the KiCad PCB | 1 if ERC errors, DRC errors or sharp corners (strict: or a verification issue; test points with `severity = "error"`) |
| `bringup <board>` | `bringup.collect` on the finished KiCad project (+ the circuit JSON for pin names): `fab/<board>-bringup.md` and `fab/<board>-pins.h` (section 9a); `fab` calls it too | `out/<board>/fab/` | 0 |
| `assembly <board>` | assembly drawings for hand soldering from the checked board (section 9b): `fab/<board>-assembly.pdf` + `.html`; warns (does not refuse) when the last `check` did not pass on this board; `fab` calls it too | `out/<board>/fab/`, page SVGs in `.work/assembly/` | 1 without a KiCad board |
| `guide init\|build\|grid <folder>` | assembly guide without a KiCad board (section 9c): `init` writes `assembly.toml` from the files it finds (LCSC package lookup for unknown footprints, `--offline` without), `build` -> `guide/<name>-assembly.pdf` + `.html`, `check.txt`, `check/side-*.png` + `marks-*.png`; `grid` -> `check/grid-<side>.png` (mm grid over the picture) | `<folder>/assembly.toml`, `<folder>/guide/` | build: 1 while `assembly.toml` has errors (no PDF / HTML then, check images still) |
| `review <board> [--run \| --merge]` | reviewer-agent package in `out/<board>/.work/review/` (`review.write_package`: parts with pins / nets, BOM fields, netlist, intent, sim decks, `layout.md` (`layoutdoc`: bottom-side chips first, pin sides, serving parts, regulator loops), `board.png`, `PROMPT.md`, answer template `review.toml`, one item per checklist item of `rules/review-checklists.toml`, `[bottom]` items per bottom-side chip); `--run` starts `$VIBEPCB_REVIEWER` (default `claude -p --agent pcb-reviewer`, a new session) and merges; `--merge` validates and records answers written another way (section 8.3) | `out/<board>/.work/review/`; on merge `boards/<board>/review.toml`, `findings.toml` | 1 if the reviewer fails or its answers are invalid |
| `part fetch <MPN> [--manufacturer M] [--datasheet URL\|FILE]` | distributor lookup, datasheet download (+ `datasheet.txt`), spec skeleton (section 14) | `parts/<MPN>.toml`, `~/.cache/vibepcb/parts/` | 1 if not found / ambiguous |
| `part build\|check\|all <MPN> [--standard NAME]` | spec + standard -> symbol, footprint, STEP (CadQuery), previews; `check` / `all` also write `check.txt` | `out/parts/<MPN>/` | 1 on check errors |
| `part export <MPN> --altium DIR` | the Altium import set; refuses a part whose check fails | `DIR` | 1 on check errors |
| `all <board> [--strict] [--fast] [--quiet]` | `build`, then `fix`, then `check`, short-circuiting on a non-zero result | all of the above | first non-zero, else `check`'s result |
| `fab <board>` | refuses unless the last `check --strict` passed on this board (`check.json` `strict_passed` + board hash); part availability check once (parts engine, placement-only evaluation), then `kicad.export_fab` on `out/<board>/kicad/<board>.kicad_pcb`: one file per purpose (gerbers zip, JLCPCB BOM with MPN, CPL, schematic PDF, top/bottom renders), then `bringup` and `assembly`; intermediates in `.work/fab/` | `out/<board>/fab/` | 0 |
| `publish <board>` | only if the last `check` passed on the current board (`.work/reports/check.json`, board hash): KiCad project without 3D models, BOM, schematic PDF, renders (`kicad.export_docs`), layout PDF (a page per copper layer) + front/back SVGs (`kicad.export_layout`) | `boards/<board>/hardware/` (committed) | 0 |
| `route <board> [--only NET] [--dry-run] [--drc]` | manual routing quick loop: `routes.toml` onto `.work/unrouted.kicad_pcb` (written by `fix`), no clean-up; `--drc` runs KiCad's DRC on the result | `out/<board>/kicad/<board>.kicad_pcb` | 1 if a connection failed |
| `inspect <board> [--area x0 y0 x1 y1] [--net PAT] [--layer L] [--scale PX/MM] [--source unrouted]` | PNG of the board with a mm grid (KiCad coordinates), pad labels, one net pattern highlighted; text list of the pads in the area | `.work/preview/inspect.png` | 0 |
| `padtable <board> REF...` | pad positions of the parts from the placement build as `boards/<board>/pads.ts` (pin plans by geometry in the board source) | `boards/<board>/pads.ts` | 1 without a build |
| `clone <board> <new>` | copy of a board and its build (variants, e.g. other `[router]` settings, run in parallel without rebuilding) | `boards/<new>/`, `out/<new>/.work/raw/` | 1 if `<new>` exists |
| `hotspots <board> [--radius MM]` | `hotspots`: the error-severity violations and unconnected items of the last check's `drc.json` plus the sharp bends (`fixes.sharp_corners`), single-linkage clustered (errors closer than 1.5 mm share a spot); per spot, most errors first: box (board mm and TSX coordinates from the board centre), error kinds, nets, parts with pads within 1 mm, an `inspect --area` to paste | none | 1 without a `drc.json` |
| `ratsnest <board> [--source current\|unrouted]` | `ratsnest.unrouted`: per net (not `[planes]` nets, not nets with a pour), the pads its tracks/vias do not join yet, linked by a minimum spanning tree over pad centres between the joined groups; prints the 40 longest links, totals (links, mm, crossings of straight links of different nets) and the 5 10 mm cells with the most crossings; `unrouted` reads `.work/unrouted.kicad_pcb` (manual mode) | none | 0 |
| `place-score <board>.. [--source ...]` | `ratsnest.score` per board: one line with link count, total ratsnest length, crossings - the placement metric to compare `clone` variants | none | 0 |
| `place-check <board>` | `placement.run` on `.work/raw/<board>.unrouted.circuit.json` (the placement gate's; else the routed `circuit.json`): decoupling caps, crystals / load caps, regulator input / output caps and inductor farther than their limit from the pin they serve, side-entry connectors whose mating side is not at the board edge; one line per finding with distance, limit and a free spot (or edge position / turn) to move the part to (section 8.3); findings accepted in `findings.toml` are marked | none (`check` records them) | 0 (1 without a circuit JSON) |
| `place-suggest <board> [--all]` | `suggest.suggest` on the same circuit JSON: for each passive serving one chip pin beyond its limit (`--all`: any that can get 0.5 mm closer) a courtyard-clear spot and turn next to the pin, printed as the TSX `pcbX` / `pcbY` / `pcbRotation` edit of its element (file:line, now / edit, the move as a delta), the pad distance before / after and the ratsnest change; the parts without a useful spot and why; board ratsnest length and crossings before / after (section 8.3) | none (no TSX rewrite) | 0 (1 without a circuit JSON) |
| `rules <board>` | merges the board's rule profiles (`[rules] profiles` + `[rules.override]` in `vibepcb.toml`, `vibepcb.settings.rules`) and prints one line per value with the profile that set it (and the fab capability where an application layer or override changed it), then the profiles' / board's net classes; a value below the fab's capability is an error | none | 1 on an invalid profile set |
| `list` | prints board names (folders with `index.circuit.tsx` under `boards/`) | none | 0 |
| `doctor` | the setup check above | none | 1 on FAIL |
| `docs` | downloads `https://docs.tscircuit.com/llms.txt` to `docs/tscircuit-llms.txt` (60 s timeout) | `docs/` | 0 |

Output is verbose by default (`--quiet` on build / fix / check / all / fab gives the old output): every
stage prints `[elapsed] stage ...` when it starts and `time: stage N s` when it ends (`cli._phase`,
`progress.Stages`), the tsci subprocesses' output is streamed live line by line, prefixed `      | `
(`tscircuit.set_line_handler`; stdout and stderr merged, still captured for the error text), and a
closing `stages:` table (durations, total) and `written:` list (`cli._written`) follow, also after a
failure. Library code never prints: `Stages` and the tsci runner call back into `cli.py`.

Error handling in `main()`: `TscircuitError`, `KicadCliError` and `FileNotFoundError` are
caught and printed as `error: <message>` with exit 1. Other exceptions propagate with a
traceback. Only `cli.py` prints; library modules raise.

`check` detail (the console output is meant to be read by an LLM):

- ERC and DRC are printed through `kicad.CheckResult.__str__`: a summary line
  (`ERC: N issue(s) {...} - full report: <path>`) and one line per violation, plus
  one line per item with its position in mm.
- `Track bends: N sharper than 135 deg` followed by `[error] sharp_corner: ...` lines.
- `Test points: N rail / net without one` and `[warning] missing_testpoint: NET` lines (`[error]` and part of the exit code with `[testpoints] severity = "error"`).
- Exit 1 if `erc.errors`, `drc.errors` or any sharp corner remains. Warnings do not fail
  the check (the severity count uses `--severity-all` for the report, but `errors` only
  counts `severity == "error"`).

---

## 4. Hatch scripts

Defined in `pyproject.toml` under `[tool.hatch.envs.default.scripts]`:

| Script | Command | Purpose |
|--------|---------|---------|
| `setup` | node check/`nodeenv`, then `npm install` | one-time environment setup |
| `pcb` | `vibepcb {args}` | the PCB pipeline (section 3) |
| `tsci` | `npx --no-install tsci {args}` | raw tscircuit CLI, e.g. `hatch run tsci check netlist boards/x/index.circuit.tsx`, `hatch run tsci dev boards/x/index.circuit.tsx` |
| `update-skill` | `rm -rf .claude/skills/tscircuit`, `git clone --depth 1 https://github.com/tscircuit/skill ...`, remove its `.git` | re-vendor the official tscircuit agent skill |
| `clean` | `git clean -ffX .tmp`, `git clean -ffX out` | delete git-ignored temp files and generated boards |
| `test` | `pytest {args:tests}` | run tests |
| `type` | `mypy --install-types --non-interactive src tests {args}` | type check |
| `style` | `ruff check {args:.}` | lint without auto-fix |
| `fix` | `pre-commit install`, then `pre-commit run {args:--all-files}` | format and lint with auto-fixes |
| `update-precommit` | `pre-commit autoupdate --freeze`, `pre-commit install` | bump the frozen hook revisions |

Other env definitions: `hatch-uv` (provides `uv>=0.6.16`), `all` (`dev-mode = true`,
editable install, Python 3.12), `ciall` (`dev-mode = false`, installs the built wheel so
CI tests the packaged code), `ci` (`skip-install = true`).

`[tool.hatch.build.targets.wheel] packages = ["src/vibepcb"]`. Version comes from
`__version__` in `src/vibepcb/__init__.py`.

---

## 5. Fixes framework (`src/vibepcb/kicad/fixes/`)

### 5.1 Contract

```python
type Fix = Callable[[KicadProject], list[str]]
```

- A fix edits `project.pcb` / `project.sch` (parsed S-expression trees) in place and
  returns one human-readable line per change. `[]` means nothing to do.
- **Idempotent**: a second call on the output must return `[]`. The existing tests
  assert this with `assert fixes.xxx(project) == []  # idempotent`.
- Fixes never touch files directly, except the few that also rewrite side files
  (`strict_track_rules` writes `<stem>.kicad_dru` and `.kicad_pro`).
- `KicadProject` (dataclass): `directory`, `pcb`, `sch`, `pcb_path`, `sch_path`.
  `KicadProject.load(directory, stem)` parses both files; `save()` writes both.

### 5.2 Table of all fixes

Run order = `FIXES` order in `fixes.py`. Stage: **build** = `cmd_build`, **fix** = `cmd_fix`
(`fixes.apply_all`), **check** = `cmd_check` (needs KiCad's zone fill, so not in `FIXES`).
Track geometry lives in `src/vibepcb/routing/tracks.py`; every track change is kept only if KiCad's
connection rules still join the net's pads (checked net by net, else polyline by polyline).

| # | Name | What it does | Why (tscircuit / router quirk or rule) |
|---|------|--------------|----------------------------------------|
| - | `tscircuit.routed_errors` (build) | Build stops only on source/netlist errors and an aborted router; tscircuit's copper DRC is reported | `fix` repairs copper issues and KiCad's DRC in `check` is the authority |
| - | `tscircuit.repair_trace_nets` (build) | Re-links each routed trace to the `source_trace` of the net its end ports belong to | Autorouter sometimes tags a route with another net's id; the export then has shorts and broken nets |
| - | `tscircuit.router_keepouts` (build) | `[keepout.<name>]` entries that block `tracks` become `<keepout shape="rect" allowPlacements>` elements in the prepared TSX copy (before `</board>`; KiCad box -> tscircuit frame: x - 100, 100 - y; config layers or every copper layer): area entries in `prepared_source`, `ref` entries after the placement gate from the part's placed bounds + courtyard; written to `.work/raw/<board>.keepouts.json`. Not expressible, so KiCad-only (`build` says so): `pour` only and `vias` only entries (tscircuit's keepout always forbids tracks, vias and its pour together; a `tracks` entry thus also keeps the router's vias out) | The config reached only KiCad, so the router went through the areas and `check` reported `items_not_allowed` (bench-psu rev C: 9 in a mounting-hole keepout) |
| - | `fanout` (build) | For `[escape.<ref>]` parts in `vibepcb.toml`: plans the BGA escape from the placement-only JSON (ring 0 straight out on top, ring 1 through the channel between ring-0 balls, deeper balls a dogbone via + an escape layer along a ball line; side = nearest, ties towards the net's other pads; balls of `[planes]` nets only a via to their plane), checks its clearances, gives the part a stand-in footprint (a pad per escape end, none for via-only balls) and a keepout over the package for the routed evaluation; plan in `.work/raw/<board>.escapes.json` | tscircuit's router crowds BGA escapes on one side, its dogbone solver crashes with copper pours (tscircuit/core#4660), saved `<fanout pcbTracePaths>` crash its TopologyMergingSolver even for one straight escape (tscircuit/core#4663) |
| 1 | `rename_auto_nets` | Selector-style net names -> the schematic's names (`schgen.pin_net_names`: `U1_VREG_1V2` after the chip pin, else `D4_A` after a diode pin, `J1_12` after a connector pin, `R5_2` after the first pin; a net the generated schematic leaves unlabelled - two passives joined by a bare wire - gets KiCad's own name for it there, `Net-(C3-pin1)`, `schgen.sheet_net_names`) | tscircuit exports names KiCad does not use; schematic and board must agree (parity, "Update PCB from Schematic") |
| 2 | `propagate_split_pad_nets` | Gives every pad of a split pad (same number) the net of its siblings; marks the part `duplicate_pad_numbers_are_jumpers` | Export puts the net on one pad only; KiCad reports the rest as unconnected copper |
| 2a | `apply_rule_profiles` | `[rules]` in `vibepcb.toml`: merges the profiles of `rules/<name>.toml` (`vibepcb.settings.rules`; later profiles and `[rules.override]` win, application layers only tighten a minimum, anything below the fab's capability raises) and writes the minimums into `.kicad_pro` `board.design_settings.rules` (min track / clearance / via drill + diameter + annular ring / hole-to-hole / copper-to-edge / silk stroke), the Default net class (profile values, else its own raised to the minimums) and `.kicad_dru` rules for PTH pad hole-to-hole and annular ring; profile net classes (e.g. `hv-60v`'s HV60) go in with `apply_board_config` | Fab and application rules in one versioned place instead of per-board numbers; runs before the routing fixes so `board.Rules.from_pro` (VibePCB's router, `drc.py`) uses them |
| 2b | `apply_escapes` | Stand-in pads of escaped parts become the real balls again (nets carried over; via-only plane balls get their plane net), the planned escape tracks and vias are added, the courtyard is drawn, the build's keepout and the pour holes tscircuit cut under it go; `plane_pad_vias` leaves the escaped ball field alone | Second half of the `fanout` build step: tscircuit's tracks end exactly at the escape ends |
| 2c | `apply_keepouts` | `[keepout.<name>]` in `vibepcb.toml` becomes KiCad rule areas (named `vibepcb:keepout:<name>`) over a part's pads + courtyard or a box: no pour, tracks and/or vias on chosen layers (a global GND pour must not run under an antenna, a crystal, a switching node); the zones the export made of the build's router keepouts (`<board>.keepouts.json`, matched as rects by box) go first, they forbid pour too | tscircuit's `<keepout>` forbids everything and has no per-part, per-layer or pour-only form; KiCad's fill and DRC enforce the area, the router keeps out of its track / via restrictions |
| 2d | `apply_routes` | `[routing] mode = "manual"`: `routes.toml` becomes tracks and vias (`vibepcb.routing.routes`: board model, `drc`, `router`); the board before the routes is saved to `.work/unrouted.kicad_pcb` for `pcb route`. Auto mode (`reroute_named_nets`): each net a `[[route]] net = "..."` entry names loses tscircuit's tracks/vias and is routed again by `vibepcb.routing.routes` (one net at a time, file order); a net that does not route completely keeps tscircuit's copper | tscircuit's autorouter is the weak spot on boxed-in boards; here the agent steers (order, layers, waypoints, corridors), the router fills in clearance-checked paths |
| 2a2 | `complete_netclasses` | Every net class of the .kicad_pro gets KiCad's schematic keys it lacks (`wire_width` 6, `bus_width` 12, `line_style` 0, theme colours, `priority`) | tscircuit's export and the rule fixes wrote PCB keys only: KiCad then plotted every schematic wire with no stroke - the SVG / PDF showed parts and labels but no wires |
| 2d2 | `mask_covered_pads` | Pads the TSX covers with soldermask (`<smtpad coveredWithSolderMask />`, from the circuit JSON) lose their mask layer | tscircuit's KiCad export opens the mask on every pad: a capacitive touch electrode came out as bare copper |
| 2e | `apply_pours` | `[pour.<name>]` (net, layers, margin; optional `area` box or `outline` polygon + `priority`: a split-plane region, a patch on a signal layer or a power polygon, rewritten every run; an area / outline pour may set its own `clearance` (the fill's distance to other nets: a high-voltage polygon) and `connect = "solid"` (pads join the fill without thermal spokes, `zone_thermal_reliefs` leaves such a zone alone)) adds a pour for a net and layer the board has no zone for (a copy of the board's pour settings over the outline inset by margin) | tscircuit emits a pour only together with routing: a placement-only build (`[routing] mode = "manual"`) has no pour on e.g. a 3.3 V plane layer, and `check` fails a layer without a pour |
| 2f | `pours_to_board_outline` | The zones of a net on a layer (not `[pour.*]` areas, not keepouts) become one zone over the bounding box of their outlines, first zone's settings | tscircuit exports its pour result as zone outlines (13 pieces on one layer, holes where it left pockets): KiCad's refill only fills inside them, so a skipped pocket stayed bare and its GND pads floated |
| post | `stitch_pour_islands` (check, right after the first refill, before the pour-track prune, and again after it) | Refilled once with islands kept (`set_island_removal`: KiCad deletes a piece fenced in by tracks before it could get a via); pieces, pads, vias and tracks of the net form groups (`_pour_groups`, the main one has the most pads); each piece outside the main group gets a via landing in a main-group piece on another layer (repeated while a stitch connects more), at the spot nearest its middle that lies fully in the fill and keeps clearance on every layer; the new vias KiCad then reports dangling go again; kept unless KiCad then reports more unconnected items or a pad loses its connection | Tracks cut an outer GND pour into pieces; a piece without a via floats (unconnected zone items) although the plane is right below |
| post | `tuck_corners_into_pads` (check, corner touch-up and final touch-up) | A bend sharper than 135 deg or an acute junction (`_acute_vertices`) within 0.5 mm of a pad of its net slides towards the pad centre until the vertex's copper is all on the pad and every track keeps its clearance (else the nearest spot on the pad that does), no bend at the tracks' far ends getting sharper; without room there, one of its tracks is re-pointed to a via of the net within 0.6 mm (`_reanchor_at_via`); KiCad-verified | The router turned a track a hair before its pad (USB-C D-, 45.8 deg 0.1 mm off); on the pad the bend is pad copper, judged by neither KiCad's `track_angle` nor `sharp_corners`; smu-main A_MOSI: a hairpin at a 0.5 mm pitch DAC pin whose way to the pad centre passed the neighbouring pin |
| post | final touch-up (check, last) | With DRC errors left: `tuck_corners_into_pads`, `reroute_tracks`, folds, `square_tees`, `push_tracks_clear`, `split_at_tees`, folds once more; kept only if KiCad then reports fewer errors and nothing lost its connection | The steps before the split never see what it exposes (a 45 deg T), and a gap a hair short of the clearance |
| fab | CPL rotation for diodes / LEDs | `tscircuit.anode_first_refs`: `<diode>` / `<led>` parts (ftype) whose pin 1 is the anode are turned 180 deg in the CPL (not capacitors: their pin 1 carries an anode hint too) | tscircuit's diode / LED footprints have the anode on pad 1; JLCPCB's zero orientation (IPC-7351) has the cathode as pad 1, so they would be placed reversed |
| post | `drop_folded_back_tracks` (check, last, before `split_at_tees`) | Of two tracks of a net leaving a shared end <= 10 deg apart, the shorter goes when its far end lies on the longer one's copper | A fold left by the clean-up (4.8 mm of VCC under an 18 mm piece, 0.44 deg apart) is copper twice and an acute angle to KiCad |
| post | `split_at_tees` (check, last) | A track that another track of its net ends on (not at its ends) is split there, so every junction is a vertex; kept only if nothing loses its connection | KiCad's `track_angle` misjudged such a T (an exact 90 deg T reported as 0.001 deg); the clean-up merges straight runs back, so it runs last |
| post | `drop_vias_at` (check, after the stitching) | The vias KiCad reports `via_dangling` go (with the tracks only they held), refill + DRC; kept only if nothing loses its connection | A stitch can join two pour pieces that both reach no pad (a top island inside a QFP, the cut-off fill under it): the pair floats |
| 2c2 | `thermal_pad_vias` (runs before `apply_routes`, so VibePCB's router sees the vias: a bottom track routed under the pad made `relocate_vias` push them out of it) | `[thermal_vias.<ref>]`: a via grid (pitch 1.0, drill 0.3, size 0.5 mm, 0.2 mm from the pad edge; all configurable) in the part's exposed pad on its net, and the pad connects solid to the pours (`zone_connect 2`) | tscircuit has no via-in-pad; an exposed pad then spreads heat on its own layer only (LMR33630 at 3 A: Tj ~110 C instead of ~75 C), and thermal spokes would choke the path |
| 3 | `repair_zero_width_tracks` | Zero-width segments take the width of the tracks they join | Router occasionally emits width 0 = copper-less, broken connection |
| 4 | `drop_tracks_inside_pads` | Removes segments lying wholly inside a same-net pad; an in-pad wiggle that a track enters at the pad edge becomes one straight piece to the pad centre | Tiny stubs in custom pads add no connection and fail min track width; the wiggles make acute angles with the entering track |
| 5 | `merge_duplicate_vias` | Keeps one via (most layers) where several of one net sit on one spot; same-net vias with holes closer than the hole-to-hole minimum merge, their tracks bridged to the kept one | Router exports through + blind via at one centre; other fixes then trip over the twin. Holes 0.14 mm apart are a drill hazard (`hole_to_hole`) |
| - | `widen_thin_vias` | Vias with a drill below the Default net class drill or an annular ring below the board minimum get the class via (drill + diameter; else drill + 2 x minimum ring) where clearance and hole-to-hole spacing allow; others are reported | A trace `pcbPath` via gets tscircuit's 0.3 mm pad on a 0.2 mm drill: ring too thin, and the drill moves the whole board into JLCPCB's smaller-via price class |
| 5a | `net_placed_vias` | A `<via>` the TSX placed gets the net of the track ending in it; the empty `tscircuit:Unknown` footprint the export adds at its spot goes | tscircuit exports such a via with `(net 0)`; net-less, the track fixes took its own track for foreign copper (`relocate_vias` pushed a GND via off its pin) |
| 5b | `plane_pad_vias` | For `[planes] nets` in `vibepcb.toml` (left out of tscircuit's routing by `build`, see the patches): every SMD pad gets a track to a `<via>` of the net the TSX placed within 3 mm (for a pin boxed in by its neighbours' fan-out), else a track (straight, else a short maze-routed dogleg) to its own via into the net's zone on another layer (<= 3 mm, never in a pad, never in a pour keepout of that layer: the plane is not filled there); a pad without room joins a neighbouring same-net pad, else it is reported (its pour must reach it). Tracks of the net in the TSX stay | tscircuit wired plane nets pad to pad; the tracks knot up in fine-pitch pin fields (QFP GND/VCC) and took the room of the signals. Common practice is a via per power pad |
| 6 | `relocate_vias` | Moves vias too close to other nets to the nearest clear spot (<= 3 mm), with the track ends meeting them; else moves it and reroutes the first 2 mm of each of its runs, spliced into the rest | Crowded fan-outs: vias on neighbouring pads (shorts, hole/mask errors); rerouting a whole 50 mm run was one search too big to finish |
| 7 | `snap_near_ends` | Joins a track end that overlaps another track of its net (or ends a hair from its end) onto it; an end already on another track's centreline (a T) stays, also next to a corner (else it and `square_tees` undid each other every pass) | KiCad connects overlapping copper and measures its angle; the router leaves ends microns apart |
| 8 | `clean_tracks` | Per net: drops duplicate routes, loops, zig-zags inside pads, spikes; cuts/chamfers bends sharper than 135 deg; splits T-junctions (only where the snapped track keeps its clearance); a pad's track to a via inside a zone of its net counts as its connection (the via reaches the plane) | Autorouter output is messy; quality bar is no sharp bends / no antennas. Snapping a T pivots the whole track: a 7 mm one swung 0.05 mm into a via |
| 9 | `separate_ends_on_pads` | Pulls apart track ends meeting at an acute angle on a pad/via | KiCad `track_angle` measures them although the pad joins them anyway |
| 10 | `square_tees` | Slides a track ending on another track's side so it meets at 90 deg (in passes: tracks touching one moved in this pass wait for the next) | `track_angle` measures T-junctions too; two branches of one junction moved at once both landed on the other's old position |
| - | `straighten_via_exits` | A track leaving a via through stubs inside the via's copper (corners within via radius + half width) that hide a reported sharp bend starts straight from the via centre; if that would hit something, a new piece leaves the via at 45 deg and joins the track partway (135 deg) | Router stubs at a via edge (bench-psu SW5: a 92 deg bend 0.302 mm from a 0.3 mm via) |
| - | `snap_bends_to_45` | A reported bend 125-134 deg: the corner moves (<= 0.2 mm) to where both pieces, each turned to the nearest 45 deg about its far end, cross; if that does not fit and one piece ends alone on a pad of its net (`_turn_pad_entry`), the other keeps its line, the corner slides along it (<= 0.2 mm) and the pad piece leaves at exactly 135 deg, its end moving on the pad | Router pieces a degree or two off the grid (bench-psu EN1_MCU: 133.7 deg); open-theremin VCC: 131.7 deg into a CH340C pad, the long piece 0.7 deg off horizontal to clear USB_P (on the grid either piece hit it) |
| - | `collapse_bend_stubs` (also post-fill, corner touch-up) | A piece <= 0.6 mm between two plain bends, one of them reported: dropped, its neighbours extended to where their lines cross (<= 1 mm away); only if they keep clearance, the new bend is >= 135 deg (or no sharper than before), the far bends don't get sharper and nothing joins the piece mid-way | The router turned a 45 deg diagonal onto a horizontal through a 0.33 mm vertical stub (smu-main VP on In1.Cu: 135 + 90 deg) |
| 11 | `push_tracks_clear` | Slides track pieces sideways (<= 0.3 mm) that are a few hundredths too close to other nets; an end on a pad slides along inside the pad. A piece <= 1 mm wedged between two obstacles (no push clears both) is necked down, widest first, to the board's minimum track width | Router squeezes tracks past vias slightly under clearance, often the piece leaving a pin; or through a gap a few hundredths narrower than track + 2 clearances (bench-psu: V3V3 past C9 at 0.085 mm) |
| 12 | `reroute_tracks` | Rips up runs that still break a rule and reroutes the bad stretch (<= 25 mm, of a run of any length) with a local 45-deg maze router; keeps pieces a T-branch, via or pad joins mid-run (the stretch stops next to them); counts tracks passing through a via as junction branches; leaves a junction on a slightly tilted track with one off-grid stub; never reroutes its own new routes again | Last resort for cramped spots the geometric fixes cannot solve; old route stays if none found |
| 13 | `remove_antennas` | Deletes tracks with a loose end and vias joining fewer than 2 layers; a track end that runs past a pad of its net is cut back to the pad centre instead (the track is the pad's only link) | Quality bar: no antennas; a route starting at an escape end whose escape track the clean-up removed crosses its ball and sticks out |
| 13b | `tune_lengths` | Meanders (`vibepcb.routing.tune`) on the short nets of each `[length_group]`: bumps with 45-degree corners on the longest straight pieces, height solved for the exact length, every piece clearance-checked (other side / lower bumps / next piece when it does not fit); target `tune_to` or, without it, nets breaking `max_skew` to 90 % of it | KiCad's DRC only checks a group's skew; routing (tscircuit's or VibePCB's) makes lengths by chance |
| 14 | `drop_npth_edge_cuts` | Removes Edge.Cuts copies of footprint NPTH holes | Export writes holes twice; DRC then applies 0.5 mm board-edge clearance to them |
| 15 | `allow_footprints_in_keepouts` | Footprints may overlap keepouts; copper/pour restrictions stay | Export writes `footprints not_allowed`, so an antenna keepout flags its own module |
| 16 | `standard_board_thickness` | 1.4 mm -> 1.6 mm (or the rule profiles' `board_thickness`) | Export default; fabs default to 1.6 |
| 17 | `fix_value_equals_reference` | Derives Value from the footprint where Value == Reference | tscircuit sets Value = Reference for valueless parts |
| 18 | `fill_schematic_footprints` | Copies each footprint lib id into the schematic's empty Footprint field | Otherwise "Update PCB from Schematic" deletes every footprint |
| 19 | `schematic_net_labels` | Net-name texts next to wires become real net labels | Export draws label stubs as plain text; ERC sees unconnected pins |
| 20 | `schematic_no_connects` | No-connect flag on every schematic pin whose pad has no net | Export has none; ERC fails on every unused pin |
| 21 | `schematic_power_symbols` | GND/supply rail parts become power symbols, plus one PWR_FLAG per rail | Rails are exported as ordinary parts (own net each, in BOM, on board) |
| 22 | `drop_loose_power_symbols` | Removes power symbols whose pin touches no wire, label or pin | tscircuit's schematic can leave a rail symbol standing alone; ERC flags its hidden pin |
| 23 | `add_part_numbers` | Copies MPN / LCSC from the circuit JSON into hidden fields | Export drops them, so the BOM could not say what to buy |
| 23b | `mark_dnp_parts` | `doNotPlace` parts (circuit JSON `pcb_component.do_not_place`: bare pads) get `in_bom no` on the symbol and `board_only` / out of BOM and position files on the footprint, like test points | Neither the export nor `schgen` carries the flag: unpopulated pads (ISP header, antenna / touch pads) landed in the BOM / CPL without LCSC numbers. Not KiCad's DNP: that drew a red cross over each in the schematic, as if the antenna were missing |
| 23c | `exclude_testpoints_from_bom` | `<testpoint>` footprints get `(attr board_only exclude_from_pos_files exclude_from_bom)`, their symbols `in_bom no` | The export lists a bare test pad as a part: JLCPCB would try to buy and place it (verified: BOM and CPL of `pcb new` boards list R, D, J only) |
| 24 | `link_footprint_library` | Registers the footprint library under the `tscircuit` nickname | Footprints are `tscircuit:<name>`, library is `tscircuit_builtin` |
| 25 | `footprint_internal_clearance_rule` | Custom DRC rule: hole clearance inside one footprint follows its land pattern | Manufacturer land patterns (USB-C) sit under the board-wide hole clearance |
| 26 | `zone_thermal_reliefs` | Pad-to-pour connections via narrow thermal spokes instead of solid | Solid connect on 0402s causes tombstoning and hard rework |
| 27 | `thermal_spoke_rule` | Accepts a single spoke per pad | Hemmed-in pads get one spoke; KiCad would report `starved_thermal` |
| 28 | `router_clearance_tolerance` | 5 um slack on copper clearance | Router targets exactly the clearance; float error leaves gaps 1-2 um short |
| 29 | `strict_track_rules` | DRC rule "no acute angles" (`track_angle` min 89); `track_dangling`, `via_dangling`, `track_angle` set to error | KiCad only warns about dangling items by default; 135-deg bends are checked by `sharp_corners` |
| 29b | `apply_board_config` | Net classes (widths, clearance, diff-pair width/gap, net-name patterns; the board's `[netclass]` merged over the rule profiles' classes) into .kicad_pro; length groups as `skew` rules and diff-pair `diff_pair_uncoupled` rule into .kicad_dru, from `boards/<board>/vibepcb.toml` (see `vibepcb/config.py`). A class with `impedance` / `impedance_diff` (optional `layer`, default F.Cu) gets track_width / diff_pair_width / diff_pair_gap solved from the `[stackup]` (`vibepcb/stackup.py`: JLCPCB presets or explicit layers; Hammerstad-Jensen microstrip, Wheeler stripline, IPC-2141A edge coupling; a given diff_pair_gap stays fixed), replacing the class's width values, with a change line naming the layer and stack-up. Closed-form: a few % off a field solver (more for pairs), solder mask not modelled - the fab's impedance calculator is the final word | tscircuit has no net classes, KiCad length rules or impedance-driven widths; KiCad DRC (and `check`) then fails on skew / uncoupled length |
| 29c | `clip_footprint_silk` | Unfilled footprint silk lines / rects / polygons sampled every 0.02 mm and cut back where they come within 0.1 mm of a pad (its own included), within the edge clearance of the board outline, or within 0.05 mm of board-level silk / text or the silk of a part earlier in reference order (one of two touching outlines keeps the shared edge); pieces < 0.2 mm dropped; arcs, circles, filled marks kept (obstacles for the rest). Board-level silk (`<silkscreentext>`, `<silkscreenpath>`) is never moved | tscircuit draws outlines at nominal size: side-by-side 0603s share an edge, switch outlines cross their pads, connector outlines overhang the edge (KiCad `silk_overlap` / `silk_over_copper` / `silk_edge_clearance`: 41 / 8 / 13 of them on bench-psu) |
| 30 | `place_reference_designators` | Reference text (1.0 mm top, JLCPCB's minimum; 0.65 mm on the crowded bottom) moved to the first free spot around the part (gaps up to 1.6 mm, shifts up to 3 mm), clear of pads, vias, the clipped silk, board text and placed references; top: then 0.8 and 0.65 mm text; still no spot: onto the fab layer, centred on the part (reported); a fab reference is placed again on the next run; top and bottom parts separately (bottom text stays mirrored) | tscircuit's 0.4 mm text at fixed offsets lands on pads/silk/edge; the old last resort (the spot covering the fewest items) printed references over pads, outlines and each other (bench-psu: 11 overlaps, 2 over pads; now 14 bottom references on B.Fab, none on silk over anything). Text boxes are estimated at 0.9 x size per character: at 0.8 KiCad still found "R104" over "R100" (smu-main) |
| 31 | `fit_schematic_sheet` | Smallest landscape ISO sheet that fits, centred, with title block | Export picks A0/A1 and draws in a corner |
| - | `schgen.write` (fix) | Generates the schematic from the circuit JSON: one framed block per TSX section (`{/* ===== title ===== */}`; the `{/* note: text */}` comments of a section are drawn as text lines under its title - limits, formulas, hints (`schgen.notes_of`); parts the board's tree does not name literally - made by a sub-component like `<Channel n={1} />` or a `.map` - are placed by the circuit JSON's part order, which is tree order: an instance's parts go into a framed sub-block "Channel 1" inside the section it is used in, neighbouring instances of one component sharing their run evenly, a mapped `name={`TP${i}`}` into the section itself; `schgen.blocks_of`), R/C/L/D/crystal/button symbols, two-terminal parts wired as trees off the chip pins they serve (straight chains, the net label below), boxes with supply pins on top / grounds at the bottom and same-net pins joined into one symbol, rail symbols for GND / positive / negative supplies (a supply must feed a chip power pin: VDD/VCC*, VIN, 3V3-style module pins, ...), turned GND-down / supply-up wherever that room is free (`Sheet.finish` checks the drawn boxes and wires; an upside-down one at least turns sideways), global labels on every wired net (double arrow when it leaves the block; an unnamed net of just two passives' pins joined by the wire stays bare, KiCad names it), decoupling (rail-to-rail) caps standing at the supply pin of the chip they serve (left / right pins: a comb of standing caps with GND below, standing out past the trees of the pins below it, a stack if that is more than 12 grid units out; a signal pin with only caps to ground on it (a regulator's V3 cap) the same way, its label at the end; box chips make room under the pin instead; top pins: a bus with the caps hanging down; an unsectioned decoupling cap joins the block of the chip its rail powers), two parts in series between a supply and GND (LED + resistor) as one standing column, one-pin parts (test points, antennas) as a small circle instead of a box, standing side by side in rows along the bottom edge of their block (pins and labels level, a rail a stub off the pin with room to stand GND-down / supply-up; `schgen._layouts`), two-terminal parts with long values get lead wires so their texts do not overlap, text widths measured on KiCad's font (1.3 mm per capital at 1.27 mm), blocks packed compactly onto the smallest paper: each block takes its own shape (the skyline packings of its cells in source order, tallest first and widest first, at several widths; up to 8 shapes no other beats in both width and height), the sheet layout picks a shape per block (coordinate descent) and the packing of least bounding box that fits the paper's frame, clear of its title block; `fit_schematic_sheet` centres it (frame at least as wide as its title, 2.54 mm padding); an unsectioned board has no frames, so its cells are packed directly, clear of the title block when centred, and laid out again in a smaller room should `fit_schematic_sheet` (which places by anchor points, not texts) leave a text outside the frame. Chips get real symbols (section 6.1): pins keep the library pitch, a pin's passives stay wired to it and the rows fan out (jogs up to 8 grid units, so a CH340's TXD / RXD resistors and V3 cap all sit at their pins); only on long pin rows (> 12 pins, MCUs), where a tree would push its neighbours, it moves beside the chip, just past the pin attachments next to it, as level with its pin as the trees above allow: level and with nothing standing across the pin's row, one straight wire from the pin (the net's label stays on the tree), else from a label facing the pin's label (top / bottom pins: packed under the chip); top supply pins (and signal pins with only caps to ground) carry a bus with the caps hanging down to GND, to the left when it is the row's first pin and the caps would push the others; a net seen first at a pin with nothing else on it gets its label straight on the pin, in line with its next pin's; each unit of a multi-unit part (dual op-amp) is its own cell. Each passive belongs to the chip it sits next to on the PCB (`pcb_component` centres, among the chips it connects to; passives joined by a net no chip pin is on share one owner, so the chain is not cut into labels): trees only grow through a chip's own passives, and a chip is placed as one piece with everything it keeps. MOSFETs with only G/S/D pins (SO-8) get KiCad's generic `Q_[NP]MOS_GSD`, repeated pins stacked, P-channel when the source is on a positive supply. Cells are skyline-packed. The drawing is checked against the netlist (`schgen.connectivity_errors`) and redrawn with boxes if a symbol ever broke a net | tscircuit's schematic layout does not finish on a few hundred parts, so builds always disable it; BOM/ERC/PDF need symbols. Runs in about a second on a 239-part board (first run: LCSC downloads, cached) |
| - | `restore_nets` (fix, end) | Nets KiCad still finds unconnected after the track fixes go back to their routed state, then `merge_duplicate_vias` again; not `[planes]` nets (unrouted: no routed state, their pads are stitched after the refill) | Safety net: one unclean net beats a disconnected one; the routed state has the stacked vias back (`holes_co_located`) |
| - | `prune_pour_tracks` (check) | Removes tracks of a poured net that KiCad's fill already provides | tscircuit routes GND as tracks before pouring; redundant, take room, short thermal reliefs |
| - | second pass (check) | After pruning: `clean_tracks`, `separate_ends_on_pads`, `square_tees`, `push_tracks_clear`, `reroute_tracks`, `remove_antennas` again | Pruned tracks free room for corners that had none |
| - | repair after restore (fix) | After `restore_nets`, `relocate_vias` + `push_tracks_clear` + `corner_touch_up` (`straighten_via_exits`, `snap_bends_to_45`, `collapse_bend_stubs`, `tuck_corners_into_pads`) once more; undone if KiCad then finds another net broken | A restored net's routed geometry can clash with its cleaned-up neighbours |
| - | corner touch-up (check) | After the post-fill and stitching, if sharp bends remain: `corner_touch_up` on the finished board, kept only if KiCad finds nothing newly unconnected | A net restored as routed (bench-psu SW5: `clean_tracks` opened a loop KiCad saw as a break) skipped the clean-up and keeps the router's corners |
| - | post-fill second pass, repeated (check) | The second pass runs up to 3 times while it still changes something; it includes `relocate_vias` | Each step leaves work for an earlier one (a snap creates a T to square, ...) |
| - | `unlabelled_connectors` (check, warning) | Connectors (J..., 3+ pads) with no board silkscreen text within 6 mm | A header nobody can read is useless on the bench |
| - | `testpoints.findings` (check, warning or error) | Every supply rail (by name: VCC/VDD/+3V3/5V/VBUS/VIN/VBAT..., plus nets of power symbols) and GND needs a test-point footprint (`TP...`, `test_point_*`) or a connector pad (J/P/CN/X) on it; `[testpoints]` in `vibepcb.toml` sets `required` (groups `power`, `gnd`, or net patterns), `ignore`, `severity` (`warning` default, `error` fails `check`) | Bring-up needs somewhere to put a probe; the designer should not have to remember |
| - | `stitch_unconnected_pads` (check) | A pad of a poured net that KiCad reports unconnected after the fill gets a via beside it (not in it) into the net's filled plane on another layer, plus a short track; kept only if DRC finds fewer unconnected items | Pads boxed in by other nets' tracks get no copper from their own layer's pour, and tscircuit routes nothing to a poured net (seen: an ESD part's GND pin between the USB lines) |
| - | `restore_nets` (check, last attempt) | If DRC still finds more unconnected items after 4 post-fill attempts, those nets (not `[planes]` nets) are restored from before the post-fill | Same safety net, after the refill |
| - | `sharp_corners`, `unpoured_copper_layers` (check) | Not fixes, hard gates: bends < 135 deg; copper layers without a pour fail `check` | Quality bar: 135-deg minimum (not expressible in KiCad); common practice = every layer poured |

`apply_all(project, skip=None)` runs every `FIXES` entry (except `skip`), saves once, and returns
`{name: [changes]}`. `fix` prints `fix <name>: <change>` per change.

### 5.3 Adding a fix

1. Write `def my_fix(project: KicadProject) -> list[str]:` in `fixes.py`. Use
   `sexpr` helpers (section 6). Return one line per change. Keep the output deterministic.
2. Register it in `FIXES` at the right position. Order matters: net renames before
   anything keyed on net names, track cleanup after the pad-track fixes.
3. Add a test to `tests/test_fixes.py` using the `project` fixture. It copies
   `tests/data/led-indicator.kicad_pcb` and `.kicad_sch` into a temporary `board.*` project.
   Assert the change, then assert the second call returns `[]`.
4. If the fix needs KiCad's zone fill, it does **not** belong in `FIXES` (section 8).

Fixes must be deterministic. New track UUIDs are derived from content, because KiCad's
zone fill depends on item order and random UUIDs make `check` results vary between runs.

### 5.4 Strict rules

`strict_track_rules` makes KiCad fail on what the project cares about:

- writes `(rule "no acute track angles" (constraint track_angle (min 89)))` to
  `<stem>.kicad_dru` (`MIN_JUNCTION_DEG - 1`). KiCad's `track_angle` is an interior-angle
  "no acute angles" rule; it also measures junction branches, which cannot all be 135 degrees apart.
- sets `track_dangling`, `via_dangling` and `track_angle` to `error` in `<stem>.kicad_pro`
  under `board.design_settings.rule_severities`.

The 135 degree bend minimum is not a KiCad rule here; it is `fixes.sharp_corners` (section 8).

---

## 6. Schematic symbols (`symlib.py`, `easyeda.py`)

`schgen` draws a chip with a real symbol when one fits its netlist, else with a generated box:

1. **KiCad's library** (`symlib.Library`): the installed `*.kicad_sym` directory (`$KICAD*_SYMBOL_DIR`,
   `/usr/share/kicad/symbols`, the flatpak runtime). Names are indexed once (`~/.cache/vibepcb/kicad-symbols.json`,
   keyed by path + mtime); a name matches the MPN's start, a lowercase `x` being a wildcard
   (`STM32G431RBTx` matches `STM32G431RBT6`). `extends` is resolved, resolved symbols are cached.
2. **LCSC / EasyEDA** (`easyeda.fetch_all`, `easyeda.to_symbol`) by the part's LCSC number: the EasyEDA
   component JSON (`https://easyeda.com/api/products/<C...>/components`) is downloaded once into
   `~/.cache/vibepcb/easyeda/` and converted (pins, rect, polyline, polygon, ellipse, arc, text; sub-parts
   become units). Offline, an uncached part keeps the box. Own converter: `easyeda2kicad` is AGPL.

`symlib.fits` decides: identical pin numbers, no stacked pins on different nets, and (KiCad library only)
at least half the pin names agree; LCSC symbols come from the same data as tscircuit's imports, so their
numbers are authoritative. `symlib.for_schematic` makes every pin passive (tscircuit has no pin types)
and shows hidden pins that are not stacked under a visible one. `fixes._pin_positions` is unit-aware.

## 6a. S-expression module (`src/vibepcb/core/sexpr.py`)

A lossless reader and writer for KiCad files. A node is a `list`; its items are:

- `Sym`: a bare atom (`footprint`, `F.Cu`, `1.6`). `class Sym(str)`.
- `str`: a quoted string (`"VCC"`).
- nested `list`s.

The distinction matters on write. `Sym("1.6")` is written as `1.6`; plain `"1.6"` is written
as `"1.6"`, which KiCad rejects for numeric fields. Keep it in mind for every value you set.

| Function | Purpose |
|----------|---------|
| `loads(text)` / `dumps(node)` | parse one top-level expression; write it back (ends with newline) |
| `load(path)` / `dump(node, path)` | the same with UTF-8 files |
| `head(node)` | leading `Sym` of a list (`"footprint"`) or `None` |
| `children(node, name)` | direct sub-lists whose head is `name` (generator) |
| `child(node, name)` | first such sub-list or `None` |
| `walk(node)` | all list nodes, depth first, including `node` |
| `property_node(node, key)` / `property_value(node, key)` | `(property "<key>" "<value>" ...)` of a footprint or symbol |

Parser details: `loads` raises `ValueError` on unbalanced parens, an unexpected character,
or when the text is not exactly one top-level list. Quoted strings unescape `\"`, `\\`,
`\n`, `\t`, `\r`. The writer puts leaf-only lists on one line and indents lists that
contain sub-lists.

Tests: `tests/test_sexpr.py` checks atoms and escapes, bare-vs-quoted output, a lossless
round trip of the test data (parametrized), rejection of malformed input and the helpers.

---

## 7. Track cleaning (`clean_tracks`, `src/vibepcb/routing/tracks.py`)

`tracks.py` is pure geometry on plain data (`Seg`, `Obstacle`, points as `(x, y)` tuples,
KiCad millimetres with y down). It never touches the S-expression tree. `fixes.py`
extracts the board's copper into these types, calls `tracks`, and writes back.

Constants in `tracks.py`:

| Name | Value | Meaning |
|------|-------|---------|
| `EPS` | 0.01 mm | points closer than this are the same point |
| `SPIKE_DEG` | 10 | a polyline turning back by more than 170 degrees is a spike |
| `MIN_CORNER_DEG` | 135 | interior angle: 180 straight, 135 a 45 degree bend |
| `CORNER_TOLERANCE_DEG` | 0.5 | rounding tolerance |
| `MIN_JUNCTION_DEG` | 90 | minimum branch angle at a junction |
| `PAD_INSET_MM` | 0.1 | a trimmed track ends this far inside a pad/via edge |
| `SHORTCUT_LEG_MM` | 0.3 | corners with a leg this short are cut straight across |
| `CHAMFER_STEPS_MM` | (0.5 ... 0.08) | chamfer sizes tried, largest first |
| `NECK_MAX_MM` | 0.6 | only short new pieces may be narrower than their track |
| `MOVE_STEPS_MM`, `MOVE_DIRECTIONS` | 0.1-0.6 mm, 32 | corner/junction move search |
| `COVER_SAMPLE_MM` | 0.05 mm | sampling for "covered by other copper" |

Main functions in `tracks.py` (names as in the code): `interior_angle`,
`point_seg_distance`, `seg_seg_distance`, `point_in_polygon`, `chains`, `trim_ends`,
`drop_inside_start`, `simplify`, `round_off_corners`, `sharp_corners` (the geometric
check on points; not the same function as `fixes.sharp_corners`), `clearance_check`,
`pad_groups`, `still_connected`, `sharp_junctions`, `tees`, `junctions`, `move_junction`,
`redundant`, `dangling`.

`fixes.clean_tracks` runs up to `CLEAN_ROUNDS = 3` passes of `_clean_round` (per net:
`_clean_net`, with `_split_tees`, `_snap_via_ends`, `_open_junctions`, `_open_loops`).
Per net it:

1. removes duplicate segments covered by the net's other copper;
2. per polyline between pads, vias and junctions: trims the part inside its end pads,
   drops duplicate, spike and collinear points, cuts sharp corners across or chamfers them
   to 45 degrees;
3. keeps every new piece only if it keeps the net-class clearance to other nets' copper and
   the board-edge clearance (`_design_clearances` reads the default net class / rules,
   falling back to 0.2 mm and 0.5 mm);
4. verifies connectivity with `pad_groups` / `still_connected`, which follow KiCad's rules
   (pad: track end within half its width of the pad copper, or pad centre on the track; via: via centre on the track;
   track-track: end to end). If a net's connectivity breaks, it falls back to per-polyline
   decisions, and a polyline that cannot be cleaned without cutting a connection is left as routed.

Reported summary lines: removed duplicates, dropped points, removed sharp corners,
corners left (no room, check by eye), polylines kept as routed.

Related fix `remove_antennas`: deletes track stubs whose loose end touches no pad, via,
same-net track or (after refill) zone, repeating until nothing dangles; and deletes vias
that connect fewer than two layers.

Tests: `tests/test_tracks.py` covers geometry (angles, simplify, corner rounding,
clearance check, redundant/dangling, pad groups, tees and junctions). `tests/test_fixes.py`
has `test_clean_tracks_*` and `test_strict_track_rules` on the fixture board.

---

## 8. Checks and post-fill logic (`kicad.py`, `cli.cmd_check`, `fixes.apply_post_fill`)

### 8.1 `kicad.py`

- `find_kicad_cli()`: `$KICAD_CLI` or `kicad-cli` on PATH. `_kicad_cli()` raises
  `KicadCliError` with an install hint if none is found. `cli_version()` (cached `kicad-cli version`),
  `version_warning()` (None for KiCad 9/10): `main()` prints it once for `fix`, `check`, `all`, `fab`, `publish`.
- `assemble_project(zip, library_dir, target, stem)`: wipes `target`, extracts the zip,
  renames `index.circuit.*` to `<stem>.*`, sets `project_name`, `last_opened_files` and
  `last_opened_board` in the `.kicad_pro` JSON, and copies `lib/` (without `*-lib-table`).
- `run_drc(pcb, report)`: `kicad-cli pcb drc --format json --severity-all --schematic-parity
  --refill-zones --save-board`. It merges `violations`, `unconnected_items` and
  `schematic_parity`. Note `--refill-zones --save-board` rewrites the board file.
- `run_erc(sch, report)`: `kicad-cli sch erc --format json --severity-all`, merges per-sheet violations.
- `CheckResult` (dataclass): `errors` (severity error), `unconnected`,
  `unconnected_spots()` (mm positions of unconnected items), `__str__` (LLM-readable).
- `export_fab(pcb, out_dir)`, `jlcpcb_files(bom, pos, gerbers, out_dir)`: section 9.
- `KicadCliError` is raised for missing CLI or a failed command without a report file.

### 8.1a Regression table (`history.py`)

After every `check`, the key metrics go to `.work/reports/history.json` (last 30 runs) and a table compares them
with the previous run, `WORSE` flagged: ERC errors, DRC errors (total and per type), unrouted connections, ratsnest
length, sharp bends, vias, track length, warnings, and KiCad's silkscreen warnings (`silk_overlap`,
`silk_over_copper`, `silk_edge_clearance`; also one `Silkscreen:` line in `check.txt`, with how many involve board
text the TSX places). Counts are worse at any increase, lengths above +1 %. It goes to
stdout only (the last line of `check.txt` stays the verdict). The first run just records.

### 8.2 The `check` post-fill loop

`check` does not just run ERC and DRC:

1. Run ERC and DRC in parallel (two independent kicad-cli processes). The DRC refills zones with KiCad and saves the board
   (tscircuit's pre-computed pour is a mosaic with floating islands; KiCad's fill has
   thermal reliefs and island removal, and the Gerbers use it).
2. Remember the board bytes (`backup`) and the number of unconnected items (`before`).
3. Up to `POST_FILL_ATTEMPTS = 4` times: `fixes.apply_post_fill(project, keep)`. If it
   changes nothing, stop. Otherwise re-run DRC. If unconnected items did not increase, print
   the changes and stop. If they did, add the spots KiCad reports unconnected to `keep`
   and restore `backup`, then retry. `keep` makes `prune_pour_tracks` leave tracks near
   those spots (`KEEP_RADIUS_MM = 1.5`) in place.
4. If all attempts fail (`for ... else`), print `gave up after 4 attempts` and re-run DRC on
   the restored board.
5. Run `fixes.sharp_corners` and print each bend sharper than 135 degrees.
6. Print ERC, DRC and the bend list. Exit 1 on any error.

`apply_post_fill` (`fixes.py`): `prune_pour_tracks`, then if it changed something, a second
pass of `clean_tracks` and `remove_antennas(filled_zones=True)`, then write the PCB.

`prune_pour_tracks`: removes tracks of a poured net when every sample point (every
`POUR_SAMPLE_MM = 0.05` mm) is in the net's fill on that layer, in one of its pads, or in
the thermal gap (`THERMAL_GAP_MM + 0.05`) of such a pad. The pour already connects those
tracks; they only take room and short the thermal reliefs.

`fixes.sharp_corners(project)`: bends between exactly two track ends that are sharper than
134 degrees (`MIN_CORNER_DEG - 1`), not counting bends on a pad or via of their net. This is
the 135 degree rule that KiCad's `track_angle` cannot express.

Why post-fill is separate from `FIXES`: it needs KiCad's zone fill, which only exists after
`kicad-cli` refilled and saved the board. `fix` always re-assembles from the raw zip, so
`FIXES` runs on fresh tscircuit output only. The KiCad 10 save writes `(net "NAME")` without
ids, which the registered fixes do not expect.

### 8.3 Circuit verification (`verify.py`, called at the end of `check`)

Answers "does the circuit do what it should", not "is the layout clean". Policy file: `rules/sim-defaults.toml`
(house limits, required sims per circuit type, netlist parameters; `<project>/rules/` overrides the tool's).

| Module | Content |
|--------|---------|
| `intent.py` | `boards/<board>/intent.toml`: the agent's assumption list (supply, rails with voltage / tolerance / current / regulator / vref). Format in the module docstring. Source of net voltages and sim ranges |
| `sim.py` | decks `boards/<board>/sim/*.cir`: `* range: <measure> <min> <max> source=<text>` and `* covers: <kind> <refs>` comment lines, `.measure` lines; value parsing (SPICE suffixes), deck-vs-board value comparison, `ngspice -b` run, range resolution |
| `netcheck.py` | deterministic checks on the circuit JSON: cap rating vs net voltage, one I2C pull-up, power-pin decoupling, feedback divider vs vref, floating EN/RESET/BOOT; regulator detection |
| `placement.py` | deterministic placement checks on the circuit JSON (positions, no routing): see below; `pcb place-check` runs it alone |
| `suggest.py` | `pcb place-suggest`: positions + turns for the passives that serve one chip pin, as TSX edits with the ratsnest change (see below) |
| `layoutdoc.py` | the package's `layout.md` from `placement.analyse`: bottom-side chips first (pin rows after mirroring, parts serving each pin with distance / side, `WRONG SIDE` / `far` mismatches), top-side chips, regulator loops (SW track length from the KiCad board), part positions; `layout_hash` (part layers, centres, rotations) |
| `findings.py` | `boards/<board>/findings.toml` read / merge / write (per `source`: `netcheck`, `placement`, `review`) |
| `review.py` | reviewer agent: package, part classification (element type, reference letters, regulator / MCU detection), answer validation, findings, record `boards/<board>/review.toml` with the netlist and layout hashes, `check`'s missing / stale / layout-stale status. Checklists: `rules/review-checklists.toml`; agent: `.claude/agents/pcb-reviewer.md`; workflow: `docs/REVIEW.md` |
| `verify.py` | glue: runs the above, builds the summary lines, counts issues |

A deck that sweeps corners in `.control` echoes its result as `name = value`; the `* range:` line of that name
declares it (`meas` inside `.control` are scratch values, not judged). Pass ranges come from (in order) a datasheet-sourced `* range:`, the intent (`vmax_<rail>`, `vmin_<rail>`,
`imax_<rail>`), the house `[limits]` (measure name or `*_<name>`); a `* range:` without `source=` and a measure
without any range are "assumed". A deck passive named like a board reference (`R5`) must equal the board's
value, one that is not on the board is stale; a stale deck is not run and covers nothing. A regulator
(pins VIN + VOUT/FB/SW, or a known part family) needs a passing deck with `* covers: powerup <ref>`.
`ngspice` missing: one `sim_no_ngspice` line, no crash.

Modes: **vibe** (default) prints every issue as `[warning]` (failed / stale / error sims, `sim_assumed`,
`sim_missing`, open findings) and the check still passes; **strict** (`check --strict`) prints `[error]` and
fails. `fab` needs the last check to have been strict-clean. Findings: ids `<rule>:<what>`; `check` keeps the
status / reason of ids it still finds and drops the others; entries with another `source` (the reviewer
agent's, `docs/REVIEW.md`) are never touched; `accepted` needs a reason.

Placement check (`placement.py`, findings `source = "placement"`, ids `place_<rule>:<ref>`). Distances are pad
centre to pad centre (pcb_port positions), positions in the board frame (= TSX `pcbX` / `pcbY` outside a moved
`<group>`):

| Rule | Judged | Limit (`[placement]`) |
|------|--------|-----------------------|
| `decoupling` | a cap (at most `bulk_cap_uf`) between a supply net (schematic rail, a voltage in the name, or a chip power pin on it) and ground, to the supply pin it serves: of the chip pins on its net the nearest one (the schematic owner's, `schgen.passive_owners`, when that is within the limit); a chip's caps on one net share out its pins, closest pairs first, one cap per pin. BGA balls (no pin names) count as supply pins | `decoupling_mm` 3 |
| `crystal` / `load_cap` | a crystal / resonator (ftype, or an X / Y / Q / OSC part on a chip clock pin: OSC*, XI/XO, CLK, RS/RTC) or an oscillator's OUT pin to the chip pin on its net (worst net); a cap from a crystal net to ground to the crystal pad | `crystal_mm` 5, `load_cap_mm` 3 |
| `regulator` | for each `netcheck.find_regulators` part: the inductor on SW / LX to that pin; a cap whose nearest pin is the regulator's VIN / VOUT (any value) or its inductor's output side | `regulator_mm` 5 |
| `connector` | J / CN / USB designators or side-entry part text (USB, TYPE-C, RJ45, HR911, SJ- jacks, DG30x terminal blocks): the mating side is the footprint's `insertionDirection` (`from_above` / `from_below`: skipped), else the side where courtyard + silkscreen reach > 1 mm farther past the pads than the opposite side (pads sit at the back of a side-entry part); symmetric parts (headers) are skipped, and an inferred side is not judged when another side is already at an edge (the guess was wrong, e.g. an SMD audio jack) | `connector_edge_mm` 1.5 |

Every finding names a position (`placement.free_spot`, 0.25 mm grid, 8 mm + the part's size around the pin): the
part turned in 90 deg steps, the least cost wins = its pad on the net to the pin, +1 mm behind the pin (not on the
side of the chip the pin faces), +0.25 mm when it does not point away from the pin with that pad first; its box +
courtyard clears the other parts on its layer (THT parts on any) by 0.25 mm, keepouts / cutouts / mounting holes /
source vias, the board edge by 0.5 mm and the spots already handed to earlier findings. Turned where it is, a part
may keep overlapping what it overlaps now (a designer's tight fit: a buck inductor with the wrong pad at SW gets
`pcbRotation=180` in place). For a connector: the centre that puts its mating side on the edge, plus a
`pcbRotation` turn when another side already is at an edge (explicit `insertionDirection` only). Limits: house
`[placement]` in `rules/sim-defaults.toml`, per board `[placement]` in `vibepcb.toml` (keys as in the table).
`placement.analyse` returns every judged relation (`Link`: part, pin, target pin, distance, limit, also those
within it), the connector `Edge`s, the `Layout` (bodies, pads, outline, blocked areas) and the owners.

Placement suggestions (`suggest.py`, `pcb place-suggest <board> [--all]`; prints, writes nothing). The parts:
every `analyse` link beyond its limit, then every other R / C / L whose schematic owner (a U / IC chip or a
connector) has a pin on one of its signal nets farther than 5 mm (`signal`; thermistors RT / TH / NTC stay where
they measure); `--all`: also those within their limit. In that order (crystal, regulator, decoupling, load cap,
signal; farthest first) each goes to `free_spot` next to its pin on the layout the earlier moves left; its other
pads pull towards their nets (0.3 x the distance to the nearest pad of the net). Not suggested: a spot less than
0.5 mm closer than now, or one that makes the ratsnest of the part's nets more than 1 mm longer. The ratsnest is
`place-score`'s metric on the circuit JSON (`ratsnest.pad_links`: a spanning tree per net, without `[planes]` nets
and poured nets), board total before / after with every suggestion applied. The edit is written against the TSX
element (`name="C5"` in `boards/<board>/*.tsx`): its `pcbX` / `pcbY` expressions shifted (`{YL + 4}` ->
`{YL + 1.5}`, `{...bot(13, 3)}` helpers too), `pcbRotation` absolute (the circuit JSON's rotation is the TSX
one, bottom side too); a part in a `<group>`, written inside a sub-component (above `export default`) or generated
(`name={`C${n}02`}`) gets a note, its board place and the move as a delta instead. First runs (unrouted JSON,
no build): open-theremin 30 suggestions for 36 parts (ratsnest 2029 -> 1919 mm, crossings 310 -> 288), smu-main
81 / 131 (5174 -> 4878 mm, crossings 811 -> 723), bench-psu 35 / 74 (3139 -> 2997 mm; its bottom side is full, 16 still beyond the
limit); all courtyard-clear except turns in place.

Reviewer agent (`pcb review`): each part gets the checklist of its type (regulator, mcu, ic, connector, diode,
transistor, crystal; passives are covered by the `[board]` items), ids `<ref>:<key>` / `board:<key>`. The
reviewer answers each `ok` / `issue` / `unknown` with a datasheet `cite` (`ok` / `issue`) and a `text`
(`issue` / `unknown`); merging refuses unanswered, unknown, duplicate items and pins the part does not
have. `issue` / `unknown` become open `review:<item>` findings (status / reason kept per id). The record
`boards/<board>/review.toml` holds all answers, a hash of the netlist (parts, values, part text, every pin's
net) and a layout hash (`layoutdoc.layout_hash`: every part's layer, centre, rotation; not the routing): `check`
reports `review_missing` / `review_stale` (netlist changed: every item) / `review_layout_stale` (only the
placement changed, or a record from before the layout hash: the layout items, keys `layout` and the `[bottom]`
items) as a verification issue, so a strict check and `fab` need a review of the current netlist and placement.
After a placement-only change, `pcb review` pre-fills the other answers from the record and leaves the layout
items empty. Re-packaging the same netlist and placement keeps answers in progress. The package's `layout.md`
(`layoutdoc`) lists the bottom-side chips first with their pin rows after mirroring and flags every serving part
on another side of the chip than its pin (`WRONG SIDE`, beyond the placement limit) or beyond the limit (`far`);
every bottom-side chip gets the `[bottom]` checklist item `<ref>:bottom-mirroring`.

---

## 9. Fab outputs (`kicad.export_fab`)

`vibepcb fab <board>` writes into `out/<board>/fab/`. It does not run `check`.

| File | Source |
|------|--------|
| `<board>-gerbers.zip` | `kicad-cli pcb export gerbers` + `drill` into a `gerbers/` folder, zipped (deflate) |
| `<board>-bom.csv` | `sch export bom`, grouped by `Value,Footprint,LCSC,MPN`, `--exclude-dnp`; fields Qty, Designator, Value, Footprint, MPN, LCSC Part # |
| `<board>-pos.csv` | `pcb export pos --format csv --units mm --side both --exclude-dnp` |
| `<board>-schematic.pdf` | `sch export pdf` |
| `<board>-top.png`, `<board>-bottom.png` | `pcb render`, 1600x1200, high quality |
| `jlcpcb/<board>-gerbers.zip` | copy of the gerber zip |
| `jlcpcb/<board>-bom-jlcpcb.csv` | columns Comment, Designator, Footprint (last `:` part), LCSC Part # |
| `jlcpcb/<board>-cpl-jlcpcb.csv` | columns Designator, Mid X, Mid Y (`mm` suffix, 4 decimals), Layer (Top/Bottom), Rotation; rows without a reference (mounting holes) are skipped |

### 9a. Bring-up sheet and firmware header (`bringup.py`)

`fab` (or `pcb bringup <board>` alone) also writes, deterministically and from the finished board:

| File | Content |
|------|---------|
| `<board>-bringup.md` | rails (nets matching the power-name patterns of `testpoints.py` or carrying a power symbol) with the voltage the name promises (`+3V3`, `V3V3`, `1V8`, `5V`, `VBUS` = 5 V; else "see schematic"), their test points / connector pads, regulators (a U part with at most 8 pads and 2+ supply nets, or a regulator-like value), the GND test points, a power-on checklist (visual, continuity, current-limited supply, rails one by one highest voltage first, load, then signals) and the signal nets that carry a TP |
| `<board>-pins.h` | only if an MCU is found: the U part with the most pads among those with 4+ GPIO-like pin names (PA5, PB12, GPIO4, IO4, GP2, P0.13, D3, A0; names from the circuit JSON `source_port`s). `#define <NET>_PIN <pin>` per connected pin on a named net (no rails, no `Net-(...)` nets); `GPIO4`/`IO4`/`GP4` become the number `4`, others stay the identifier (`PA5`); a net on several pins gets `_<PIN>` appended |

Gerber and drill export clear the `gerbers/` folder first. Run `check` first; the CLI does
not enforce it, but the project rule is "never hand over fab files of a board whose check
fails" (AGENTS.md).

### 9b. Assembly drawings (`output/assembly.py`, `output/assembly_draw.py`)

`fab` (or `pcb assembly <board>` alone) writes Draftsman-style documents for soldering the board by hand, from
the checked `out/<board>/kicad/<board>.kicad_pcb`:

| File | Content |
|------|---------|
| `<board>-assembly.pdf` | A4 landscape. Title page(s): board, revision (silkscreen `rev X`, else the title block), design date, size, copper layers, thickness, part counts, the side order, test points / DNP parts (not steps), `CHECK:` lines for parts whose polarity is unknown, the mark legend and the assembly order table (step, side, value, package, qty, references, note). One overall drawing per side (scaled to fill the page, board dimensions, mounting holes, every part labelled and marked). Then two assembly steps per page: the step's parts highlighted on their side (small parts of a step with up to 6 parts ringed), earlier steps of that side filled grey, the step data (value, package, LCSC, MPN, category, polarity / handling notes) and a checkbox per reference with its nets (`left \| right` / `upper / lower` pad as drawn, `K / A`, `+ / -`); parts with 3+ pins get a **pin map** (enlarged, every pad with number, pin name, net) beside the step or on the pages after the steps. Last: the **net list** (pads per net, and which other nets beep through a low-ohm part) |
| `<board>-assembly.html` | one self-contained file (inline SVG, CSS, JS; no network): steps grouped by side in assembly order with a checkbox per reference (kept in `localStorage`, key `vibepcb-assembly:<board>:<rev>`, every access in try/catch), top / bottom view; click a step -> its parts highlight and its side shows, hover a part -> tooltip and its step, click a part -> its step and pin map; nets: highlight a net on both sides and in the pin map, click two pads -> same net / joined by a low-ohm part / short; light / dark via `prefers-color-scheme` |

- **Data** (`assembly.collect`): footprints, pads (rotated rectangles in board mm) and courtyards (the part
  outline; the pad extent + 0.25 mm without one) parsed with `core.sexpr`. Value / footprint / LCSC / MPN from
  the fab BOM (`<board>-bom.csv`, its rows are the BOM lines = what was ordered) when present, else from the
  footprint properties (`Value`, `Supplier Part Number`, `MPN`). Test points (`TP*`), DNP parts and parts left
  out of the BOM are listed apart, never steps.
- **Polarity** (`assembly._mark`): diodes / LEDs (`D`, `LED`, ... with 2 pads) get a cathode mark from the
  schematic pin names (`K`, `C`, `cathode`, `-`; or the pad opposite `A` / `anode`), else from the circuit JSON
  port hints (`simple_diode` / `simple_led`: `cathode`), else from a tscircuit diode / LED footprint (pad 1 =
  anode, AGENTS.md); none found = a pin-1 dot plus a `CHECK:` warning. Polarised capacitors: `+` from the pin
  names, or the circuit JSON for capacitors with `are_pins_interchangeable: false`. Every other part with 3+ pads
  and exactly one pad `1` / `A1` gets a pin-1 dot (not switches). Drawn: the marked pad filled red plus a dot
  (outside pin 1, away from the part centre), a bar (outside the cathode pad, across the pad axis) or a `+`.
- **Pins and nets** (`output/assembly_pins.py`; pads carry `name` / `net`): GND pads blue, supply pads purple
  (`testpoints.rail_nets` + the rails of `intent.toml`), unconnected ones dashed. `assembly.bridges`: neighbouring pads
  (gap <= 0.8 mm, no other net between) on the same net, a green bar = a solder bridge there is no short.
  `Assembly.low_ohm_links`: nets joined by L / FB / F / JP parts or a resistor <= 10 ohm, where a continuity beep is no
  short. Through-hole pin maps are seen from the solder side. A board without nets (`pcb guide`) gets none of this.
- **Order** (`assembly.assembly_order`): SMD before through-hole; the side with the fine-pitch / leadless ICs first
  (else the side with more SMD parts); within a side by rank: fine-pitch (pitch <= 0.65 mm) or leadless (a pad
  inside the pad field: exposed pad, QFN, LGA) ICs, other ICs (5+ pads), small parts (courtyard <= 15 mm2:
  0402..1206, SOT-23, SOD-123), large parts (incl. modules > 150 mm2), SMD connectors / switches (by reference
  prefix); then by size, prefix and value. A BOM line with parts on both sides becomes one step per side. Notes:
  fine pitch (drag-solder, check bridges), pads under the body (hot air / hotplate), through-hole (insert from
  the part side, solder on the other).
- **Drawing** (`assembly_draw`): the base is `kicad-cli pcb export svg --black-and-white` of the side's mask
  layer (pads) and Edge.Cuts (outline, drills), its colours replaced by `currentColor` and embedded under a
  board -> page matrix; the bottom view mirrors x (`View`: the board turned over around its vertical axis, as the
  person holding it sees it; checked against the bottom 3D render). Through-hole parts of the other side are
  dashed outlines (their pins come through). Everything else is drawn in page coordinates, so text is never
  mirrored. Without kicad-cli (tests) the pads are drawn from the footprint data.
- **Labels** (`assembly_draw.place_labels`): inside the part when the reference fits (horizontal, then
  vertical, preferably off the pads; 1.5 mm text at the smallest), else right next to it when no other labelled
  part is within 1 mm (an adjacent label must not read as its neighbour's), else on a leader line (rings of
  candidate spots; cost = length + 8 per crossed leader + 5 per crossed part + 4 next to another part), as a
  last resort anywhere in the drawing. Labels never overlap each other, other parts, marks, holes or the
  through-hole pads of the other side; text boxes use DejaVu Sans widths (an upper bound for Arial too), bold
  +10 %.
- **PDF**: one SVG per page (`.work/assembly/page-NNN.svg`), joined by `rsvg-convert -f pdf` (multi-page).

### 9c. Assembly guide without a KiCad board (`output/assembly_kit.py`, `packages.py`, `images.py`)

`pcb guide` feeds the same `Assembly` / drawing code from a *kit* folder: BOM, pick-and-place, gerbers, renders,
schematic from any EDA tool, tied together by `assembly.toml` (format: the module docstring). Agent workflow:
`.claude/skills/assembly-guide/SKILL.md`.

- **Tables** (`read_table`): CSV with the delimiter whose header row names a designator column (title lines before
  it skipped: Altium), KiCad `.pos`; column names of KiCad / Altium / JLCPCB / EasyEDA / Eagle mapped by
  `COLUMNS` (unit suffixes `(mm)` / `(mil)` dropped). Values `12.5mm` / `500mil`, designator ranges `R1-R4`.
- **Frame**: the pick-and-place frame (y up); the board frame is (x, -y). The outline comes from the gerber outline
  layer (`gerber_outline`: Edge_Cuts / `.gko` / `.gm1` / `Profile` file function, extent of its draws), else
  `[board] size` + `origin`. A part centre outside the outline is an error (wrong origin / units).
- **Packages** (`packages.recognise`): footprint names of KiCad, JLCPCB / LCSC (`LQFP-48_7x7x05P`,
  `QFN-32_L5.0-W5.0-P0.50`, `SMD,D6.3xL7.7mm`), tscircuit and common connector families -> a `Package` (family +
  typical dimensions) -> pads in the IPC-7351 zero orientation, so `assembly_order` and `_mark` work unchanged.
  Unknown names: `init` asks LCSC (`cost.package`, `encapStandard`, cached a day) and writes the answer as
  `package`; else a `[package."name"]` table or a 2 mm box with a warning.
- **Zero orientation** (`ZERO`): `[sources] footprints = "easyeda"` turns dual / quad packages by 90 deg, SOT-23 and
  SMA by 180 deg in the part frame, measured on bench-psu (KiCad board with EasyEDA-derived footprints, pads compared
  part by part). Not every EasyEDA part follows it (ESOP-8, SMB did not): per part `zero`. Bottom parts are mirrored
  in x in the part frame before the rotation (KiCad's pos convention; `bottom_rotation` for others).
- **Polarity**: a `cathode` / `plus` / `pin1` in the spec wins; else KiCad schematic pin names, else conventions
  (diode pad 1 = cathode, CP / tantalum / SMD electrolytic pad 1 = +, pin 1). Every mark without `verified = true`
  is a warning and a `CHECK:` line in the guide.
- **Pictures** (`images.py`, stdlib): size from PNG / JPEG / WebP headers; `board_box` decodes 8-bit PNGs and
  takes the extent of the pixels unlike the edge pixels of their row and column (plain, transparent and gradient
  backgrounds: KiCad's render); rows / columns with < 2 % board pixels are dropped. `board_px` overrides; an aspect
  ratio 1.5 % off the board's is a warning (overhanging antennas / connectors widen the box). The picture is the
  drawing base (a nested SVG viewport cropped to the board, 62 % opacity), the bottom one flipped back when it is
  `mirrored`. Sides without a picture get the synthetic pads.
- **Check images** (`check_images`): `side-<side>.png` (the overview page as PNG) and `marks-N.png` (per marked
  part: the picture around it alone and with the mark), for the agent to verify alignment and marks.
- **PDF size**: cairo embeds the picture once per page (bench-psu: 34 pages, 10.5 MB); `compact_pdf` runs
  Ghostscript with duplicate-image detection, lossless (1.4 MB). Without `gs` the PDF stays as it is.

---

## 10. Testing, style and types

- **Tests**: pytest, `testpaths = ["tests"]`, `--strict-markers --strict-config -ra`, markers
  `slow` and `integration` (declared, not used by a script). Test files: `test_sexpr.py`,
  `test_tracks.py`, `test_fixes.py`. Data: `tests/data/led-indicator.kicad_pcb` and `.kicad_sch`
  (KiCad 9 format). `test_jlcpcb_files` uses `tmp_path`. Run with `hatch run test`.
  Coverage is configured (`[tool.coverage.*]`, branch coverage on `src`) and `pytest-cov` is a dev
  dependency, but no script wraps it; use `pytest --cov` in the env if needed.
- **Lint and format**: ruff. `hatch run style` runs `ruff check .` with no fixes. `hatch run fix`
  runs pre-commit (ruff with `--fix --exit-non-zero-on-fix`, `ruff-format`, trailing whitespace
  (markdown line breaks kept), end-of-file fixer, `check-yaml`). The pre-commit config excludes
  `.claude/skills/tscircuit/`, `tests/data/` and `.gitlab-ci.yml`.
  - Ruff: `target-version = "py312"`, `line-length = 120`, `show-fixes`, `unsafe-fixes = true`.
  - Rule sets: E, W, F, I, UP, B, C4, DTZ, EM, FA, PIE, PT, RSE, RET, SIM, TID252 (no parent
    relative imports), TC, PLE, PLW, PLC, RUF, N. Ignored: E501 (formatter handles length), E722,
    B007, DTZ005, N806, N803, N815, N816, N999, PLC0206, PLW2901, RUF012.
  - isort: `known-first-party = ["vibepcb"]`, `required-imports = ["from __future__ import annotations"]`.
  - pre-commit pins ruff v0.11.0 (frozen); the dev dependency is unpinned.
- **Types**: `hatch run type` runs mypy on `src` and `tests` (`ignore_missing_imports`,
  `no_implicit_reexport`, `strict_equality`, `warn_return_any`, `warn_unused_ignores`, ...).
  basedpyright is configured for editors only (`typeCheckingMode = "standard"`,
  `venv = "vibepcb"` in `.hatch`); mypy is the real checker.
- **Python conventions** (AGENTS.md): `from __future__ import annotations` in every file,
  typing-only imports under `if TYPE_CHECKING:`, absolute imports, `X | None` hints, error
  messages assigned to `msg` before `raise` (ruff EM), library code raises and only `cli.py` prints.

---

## 11. External tools and where they are used

| Tool | Used by | Found via | Notes |
|------|---------|-----------|-------|
| `tsci` (tscircuit CLI) | `tscircuit.py`, `hatch run tsci` | `node_modules/.bin/tsci`, run as `npx --no-install tsci` | `_tsci()` raises `TscircuitError` if the binary or `node` is missing |
| node / npm | tscircuit, bun | `nodeenv` (hatch env) or system | `shutil.which("node")` is checked |
| bun | tsci's shebang is `env bun` | npm devDependency | comes from `node_modules/.bin` |
| `kicad-cli` (KiCad 9 / 10) | `kicad.py`, `symlib.py` (library dir) | `$KICAD_CLI`, else PATH | ERC, DRC, refill, fab exports, renders |
| `rsvg-convert` / `cairosvg` | `cli._png` (build, fix, check, inspect) | PATH / pip, optional | makes the PNG previews in `.work/preview/`; if neither exists one warning is printed per run, the SVGs are still written |
| `rsvg-convert` | `assembly_draw.write_pdf` (`fab`, `assembly`, `guide`) | PATH, required there | joins the page SVGs into the assembly PDF; missing = `AssemblyError` |
| `gs` (Ghostscript) | `assembly_kit.compact_pdf` (`guide build`) | PATH, optional | stores the board picture once in the guide PDF; missing = a larger PDF |
| `pdftotext` (poppler) | `cli.cmd_guide` (`guide init`) | PATH, optional | `guide/schematic.txt` from a PDF schematic, for grep |
| ngspice | `sim.py` (`check`) | PATH | `ngspice -b <deck>` per deck; missing = warning (error in strict mode), never a crash |
| git | `update-skill` (`scripts/update_skill.py`, no `rm`), `clean` | PATH | `git clean -ffX` deletes ignored files in `.tmp` and `out` |
| network | `docs` (llms.txt), `update-skill` (GitHub clone), `fix` (LCSC symbols, first time per part) | - | `fix` works offline: uncached parts get boxes |

The tscircuit skill is vendored in `.claude/skills/tscircuit/` (`SKILL.md`, `elements/*.md`,
`CLI.md`, `SYNTAX.md`, ...). `SKILL.md` frontmatter: `name`, `description`, `allowed-tools`.
Re-vendor with `hatch run update-skill`. pre-commit does not touch it.

---

### Build flow and timings (smu-main, 238 parts, 4 layers)

| Step | Time | Notes |
|------|------|-------|
| `build` | ~75 s with routing cached; ~7-10 min fresh route | placement gate (`--routing-disabled`, ~1 min) + ONE routed `circuit-json` evaluation; KiCad zip, netlist, SVGs converted from the JSON |
| `fix` | ~1.5-2.5 min | assemble from zip, `FIXES`, then KiCad-verified `restore_nets` |
| `check` | ~1.5-5 min | ERC + DRC in parallel, refill, post-fill loop (up to 4 DRC reruns) |

History: used to be circuit-json export (~10 min) + a second `kicad-library` export that re-routed
(32 min) + `fix` 17 min. Rule: never evaluate the TSX more than once per build.

---

## 12. Gotchas

1. **Project root lookup.** `paths.find_root()` uses `$VIBEPCB_ROOT`, else the nearest parent
   of the cwd that holds `boards/` and `package.json`, else the checkout the code lives in
   (`Path(__file__).resolve().parents[2]`). A non-editable install (the `ciall` env) run from
   outside a project therefore needs `$VIBEPCB_ROOT`.
2. **`hatch run setup` first.** `tscircuit._tsci()` checks for `node_modules/.bin/tsci` and
   `node` on PATH; without them `build` fails with "run `hatch run setup` first".
3. **`fix` deletes `out/<board>/kicad/`.** Any manual edits in KiCad are lost on the next
   `fix` (and `all`). Make hand edits on a copy, or move the board source changes into the TSX.
4. **Do not run registered fixes on a checked board.** `check` refills and saves the KiCad
   files; the registered fixes expect fresh tscircuit output. Re-running `fix` is safe
   because it re-assembles from the raw zip.
5. **`check` rewrites the board** (`--refill-zones --save-board`) and restores its backup
   on a failed post-fill attempt. Its output is the file that `fab` exports.
6. **`all` short-circuits**: a `build` failure stops before `fix`. `check` runs only after
   `fix` returned 0.
7. **Two `sharp_corners` functions.** `fixes.sharp_corners(project)` is the board check
   used by `check`; `tracks.sharp_corners(points)` is the geometric helper it builds on.
8. **Warnings do not fail `check`.** Only ERC/DRC `error` severities and sharp corners
   set exit 1. Read the printed warnings anyway.
9. **`schematic_net_labels` and `place_reference_designators` depend on geometry thresholds**
   (`LABEL_SNAP_MM = 3.0`, text box estimates with `CHAR_ADVANCE = 0.8`). Check the
   result on `.work/preview/schematic.png` / `routed.png` / `board.png` after changes.
10. **Board thickness, reference size and clearances are constants** in `fixes.py`
    (`STANDARD_BOARD_THICKNESS_MM = 1.6`, `REF_TEXT_SIZE_MM = 0.8`, `THERMAL_GAP_MM = 0.3`,
    `FOOTPRINT_INTERNAL_HOLE_CLEARANCE_MM = 0.15`). Change them there, not per board.
11. **Router results jump with tiny placement changes.** Nudge the nearby passive by 0.5 mm
    (or 0.2-0.5 mm) and rebuild; `autorouterEffortLevel` helped on one board. tscircuit's
    routing is deterministic, so compare variants as separate boards (`boards/<copy>`).
12. **Hidden 1 mm max length** on pad-to-pad traces between a capacitor and a chip pin
    (tscircuit's decoupling heuristic). Set `maxLength` on such traces and the cap's GND trace.
13. **Right-angle connectors**: `standard="jst_sh"` merges parts-engine candidates before your
    `supplierPartNumbers`; import the exact part with `tsci import` instead.
14. **Split pads**: a chip with several pads sharing a pin number breaks `schPinArrangement`;
    give the extra pads their own numbers in the import or turn the arrangement off.
15. **The `docs` output is big** (about 900 KB). Grep `docs/tscircuit-llms.txt`, never read it whole.
    It is git-ignored.
16. **`hatch run clean`** removes every git-ignored file under `out` and `.tmp`. It does not
    touch `node_modules/` (ignored, but outside those paths) or `.hatch/`.
17. **Parts engine off for exports.** `tscircuit.export` passes `--disable-parts-engine` (no per-part
    network lookups on each build; all parts carry LCSC numbers). `vibepcb fab` runs the availability check
    once (`tscircuit.availability_warnings`, a placement-only `tsci build --routing-disabled`). Measured on
    smu-front, circuit-json export: 7 s with, 6 s without (network up); the output differs only by the
    availability warnings and `supplier_pin1_location_map`, and was byte-deterministic only without the engine.
18. **Output is LLM-oriented.** `tsci check` strips autorouter chatter lines; `CheckResult`
    prints a summary plus per-violation lines. Keep that format if you extend the CLI.

---

---

## 13. Porting to another project

Generic, reusable without changes (apart from the names):

- `src/vibepcb/core/sexpr.py`: lossless S-expression reader/writer with navigation helpers.
- `src/vibepcb/routing/tracks.py`: pure polyline and clearance geometry (no KiCad dependency).
- The fixes contract (`(KicadProject) -> list[str]`, `FIXES` registry, `apply_all`, idempotent tests).
- `kicad.py`: `kicad-cli` wrappers, DRC/ERC merge, JLCPCB file export.
- `pyproject.toml`: the hatch scripts, ruff, mypy, pytest and coverage blocks, the `ciall` and
  `ci` envs, and the `nodeenv`-based `setup`.
- `.pre-commit-config.yaml`.
- The `check` post-fill retry loop (`cli.cmd_check`).

Project-specific: the tscircuit wrapper (`tscircuit.py`), the board template in `cli.py`,
the constants in `fixes.py`, and the `AGENTS.md` workflow that tells an LLM agent how to run
the loop.

---

## 14. Components (`src/vibepcb/parts/`, `pcb part`)

From a part number to a symbol, footprint and rough 3D body that follow a component standard; plan and phases
in `PART-PLAN.md`, the agent's workflow in `AGENTS.md` (Components).

| Module | Does |
|--------|------|
| `standard.py` | `rules/parts/<name>.toml`: every rule `{ value, source = "§..." }`, open choices `{ value, reason }`, `[unexpressed]` items for the manual check; unknown keys fail |
| `spec.py` | `parts/<MPN>.toml`: part, package drawing (dimensions min / nom / max, datasheet pages), the datasheet's `[land]` (pad size + centres, or explicit pads), pins; validation; skeleton |
| `fetch.py` | DigiKey v4 (OAuth2 client credentials, token cached without the secret) then Mouser; exact MPN match; answers + datasheet cached in `~/.cache/vibepcb/parts/<MPN>/` |
| `ipc7351.py` | IPC-7351B Z / G / X (RMS heel tolerance, F 0.05, P 0.025), fillet tables 3-2, 3-3, 3-5/3-6, 3-15; pads in IPC zero orientation; IPC names (`SOIC127P600X175-8N`); SOT-23-3/5 slots |
| `footprint.py` | KiCad 9 `(footprint ...)`: pads from the datasheet land, else IPC-7351B (§2, Figure 5); roundrect, mask / paste 0; Mech 13 body + pin-1 circle; Mech 15 placement outline, cross with circle, `.Designator` (Arial TrueType), pad 1 copied as PIN1 (no copper), cathode / + marks; silk clipped 0.2 mm from pads (out of connector pin fronts) with a pin-1 dot; F.CrtYd; no F.Fab; model link |
| `symbol.py` | KiCad 9 symbol: 2 mm grid and pins, inputs left / outputs right / supply top / ground and EP bottom, numbered repeats, designator top left (Arial), empty hidden Value, Datasheet / Description empty (no parameters, §1.3); op-amp triangles, two-terminal drawings |
| `model3d.py` | optional CadQuery STEP: max body box, leads to the max span, QFN terminals, pin-1 dimple |
| `check.py` | `check.txt`: errors (KiCad load, pins vs pads, each rule with its §), warnings (lifecycle, calculated land), manual items |
| `altium_script.py` | `<MPN>.pas`, the native Altium route: a DelphiScript whose `CreateFootprint` / `CreateSymbol` build the part as Altium objects from the same geometry (y flipped for footprints): pads with manual mask / paste 0, overlay, Mech 13 body + 3D body, Mech 15 outline / cross / `.Designator` TrueType / PIN1 pad, symbol body in the border colour, black pins, Arial designator, empty hidden comment, footprint link. Written from Altium's scripting reference, not run here: check it on one part in Altium |
| `altium.py` | `export --altium`: files, `IMPORT-<MPN>.md`, sidecar JSON (layer map, line widths, field visibility) |

Two routes into Altium: the generated script (`<MPN>.pas`, preferred: Altium objects, so a PIN1 pad on Mech 15,
pin colours and the 3D body on Mech 13 are possible) and the KiCad files through Altium's importer (fallback: a
KiCad pad always has copper, symbols carry no pin colour, the 3D model is only a link). The KiCad files also feed
the previews and the check.

Files are written in **KiCad 9 format** (footprint `20241229`, symbol `20241209`) because Altium 26's KiCad
importer reads up to KiCad 9; KiCad 10's `kicad-cli` loads them for the previews and the load check.

IPC calculation checked against KiCad's library: SOIC-8 (JEDEC MS-012) gives 1.95 x 0.6 mm pads at x = +-2.475,
the same as `SOIC-8_3.9x4.9mm_P1.27mm`; a 0603 gives Z = 2.45, X = 0.95 as `R_0603_1608Metric`.

### Altium import findings

To fill in from `scripts/altium/probe/` (import it once, see its README): which Altium layer F.Fab / F.CrtYd /
User.13 / User.15 land on, whether line widths, roundrect pads, zero mask / paste expansion, the reference text
and field visibility survive. Until then `[layers]` in the standard's TOML assumes User.13 -> Mechanical 13 and
User.15 -> Mechanical 15.
