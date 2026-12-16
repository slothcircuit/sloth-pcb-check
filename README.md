# sloth-pcb-check

Independent safety checks for [tscircuit](https://tscircuit.com) boards, made for CI.

tscircuit already runs its own design checks. This tool does not trust them: it reads the
`circuit.json` that tscircuit produces, **rebuilds connectivity from the copper geometry**
(pads, plated holes, vias, trace segments) and checks the result against:

| Check | What it catches |
| --- | --- |
| **fab** | trace width, copper gaps, via and drill sizes, annular rings, hole spacing, copper near the board edge or unplated holes — against a fab's published minimums (JLCPCB 2-layer included) |
| **connectivity** | shorts (two intended nets touching), opens (one intended net split), and pins of a net that have no copper or are not placed at all, using the copper, not the netlist |
| **netlist expectations** | your own table of what each pin must connect to, written independently of the design file |
| **electrical** | a DC worst-case model of the board, see below |
| **snapshot** | the board no longer matches what you ordered (copper, drills, outline, BOM values). Boards listed in `pending` (changed on purpose, waiting for the next order) only warn; a stale pending entry warns too |
| **gerbers** | the fabrication zip has its layers and assembly files, and (with `board=`) its copper, drills and outline match the board object by object |

Python 3.10+, standard library only.

**Fail-closed loading.** `Board.load` raises on anything it cannot read instead of skipping it:
an unknown pad or hole shape, a route point that is not a wire or a via, a layer change with no
via, or an element type it does not know (`pcb_copper_pour`, `pcb_cutout`...). Pass
`ignore_types=` only for types you know carry no copper. Supported shapes: rect (any rotation),
circle, pill, polygon pads; circle, oval/pill and rect-pad plated holes; round unplated holes.
Pins without copper each get their own (negative) net, so they never look connected to each other.

**Gerbers are read back.** `check_gerber_zip(..., board=b)` parses `F_Cu`/`B_Cu` (RS-274X:
circle/rect/obround apertures, tscircuit's pill and rounded-rect macros, regions), the Excellon
drill files and `Edge_Cuts`, and pairs every pad, via, hole, trace segment, drill hit and outline
edge with the board within 0.002 mm. Anything missing, extra, or unreadable (arcs, clear polarity,
step-repeat, unknown macros) fails.

## Electrical model

You describe what the copper cannot tell — rails, MCU pins, what an external device does on
each pin, part ratings — and resistors/LEDs are read from the board. Every check uses
worst-case values (resistor tolerance, minimum LED forward voltage):

| Check | Question |
| --- | --- |
| gpio-current | Does any GPIO, or the sum of an MCU's GPIOs, exceed its limit? |
| power-budget | Does each rail's worst-case load stay under its capacity? |
| voltage | Is every level a net can reach inside every connected pin's rating? |
| tolerance | Do current limits still hold at R × (1 − tol)? |
| contention | Can two outputs fight (GPIO to rail, GPIO to GPIO, GPIO to an external driver)? |
| boot-state | Do pins that must hold a level (e.g. a write strobe) do so before firmware runs? |
| back-power | With one power domain off, can a signal feed its pins through the ESD diodes? |
| trace-current | Can each trace carry its net's current (IPC-2221, outer layer)? |
| part-ratings | Do resistor power/voltage and LED current keep a margin (default 50 %)? |
| coverage | Does every connected pin have a model, and every part a rating? |
| assumptions | Is every rating backed by a datasheet or a measurement? (`strict=True` fails instead of warning) |

The MCU total-current check requires a margin (80 % of the limit by default). If the firmware
guarantees that only some pins are driven, declare it with `mcu_total(..., max_driven=N,
contract="...")` and verify the firmware in your spec (see Firmware below).

Every rating carries its source. **Strict by default**: a rating without a source, or a connected
pin without a model, fails. To keep going on a value you have not verified yet, waive that one
rating with a reason — it then shows as a warning carrying the reason:

```python
cap = Rating(300, "", "regulator capacity (mA)")
m.accept_assumption(cap, "boards already ordered on this value; measure before the next order")
```

Leave the waivers out in a release check (`--release` in your spec) so every assumption has to be
resolved. `Model(board, strict=False)` turns every such failure into a warning, for sketching a model.

It is a DC model. It does not simulate timing, inrush, ESD or signal integrity.

## Firmware

`pcbcheck.firmware` reads pin numbers from firmware and compares them with the copper:
`python_constants()` computes a MicroPython/CPython module's constants from its syntax tree
**without running it** (literals, arithmetic, dicts/lists/comprehensions, `range`/`len`/`sorted`...,
`d.update(...)`, and `if` on known values; when an `if` depends on the hardware, only names both
branches agree on are kept). Imports, functions and loops never execute; asking for a name they
bind raises `KeyError` with the reason.
`c_defines()` reads `#define NAME value` from a C header, and `check_pin_map()` asserts
that each connector pin shares copper with the MCU pin the firmware uses.

## Not covered yet

Planned, roughly in this order: inrush current, temperature rise (regulator and resistor
dissipation), decoupling capacitors near IC supply pins, power-up/down sequencing,
signal integrity. ESD and transient response need a lab (or a circuit simulator with
models of the parts), not a geometry script.

Copper comparisons use a uniform grid, so only nearby shapes are compared (roughly linear
in the number of shapes instead of quadratic).

## Usage

Write a small spec next to your boards:

```python
import sys
from pcbcheck import (Board, Report, Model, Pin, Rating, JLCPCB_2LAYER, INPUT,
                      check_manufacturing, check_connectivity, expect_connected, check_snapshot)
from pcbcheck.parts import RP2350_GPIO, RP2350_IOVDD_TOTAL, UNIROYAL_0603WAF

b = Board.load("dist/index/circuit.json", "main")
r = Report()
check_manufacturing(b, JLCPCB_2LAYER, r)
check_connectivity(b, r)
expect_connected(b, r, "J1.VDD", {"J1.VDD", "U1.3V3"})

m = Model(b)
m.rail("U1.3V3", "3V3", 3.3, Rating(300, "regulator datasheet"))
m.ground("U1.GND")
m.pin(lambda p: p.component == "U1" and p.name.startswith("GP"), RP2350_GPIO)
m.mcu_total("", RP2350_IOVDD_TOTAL)
m.resistors(UNIROYAL_0603WAF["tolerance"], UNIROYAL_0603WAF["power"], UNIROYAL_0603WAF["voltage"])
m.pin("J1.WR", Pin(INPUT, v_max=3.6, safe_level="high"))
m.check(r)

check_snapshot([b], "ordered.json", r, update="--update-snapshot" in sys.argv)
# a board changed on purpose and waiting for the next order: warn instead of fail
# check_snapshot([b], "ordered.json", r, pending={"main": "v2.1: WR moved to GP30"})
r.print()
r.exit()
```

Run it after `tsci build` (and `tsci export -f gerbers` if you check the zip).

### In CI

Pin this repository to a commit, so a change here never silently changes your results:

```yaml
- uses: actions/checkout@v4
  with:
    repository: slothcircuit/sloth-pcb-check
    ref: <commit sha>
    path: .pcbcheck
- run: PCBCHECK_PATH=.pcbcheck/src python3 tests/spec.py
```

## Development

```sh
python3 -m unittest discover -s tests
```

Every check has a test that feeds it a deliberately broken synthetic board.

## License

MIT
