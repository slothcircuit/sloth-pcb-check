# sloth-pcb-check

Independent safety checks for [tscircuit](https://tscircuit.com) boards, made for CI.

tscircuit already runs its own design checks. This tool does not trust them: it reads the
`circuit.json` that tscircuit produces, **rebuilds connectivity from the copper geometry**
(pads, plated holes, vias, trace segments) and checks the result against:

| Check | What it catches |
| --- | --- |
| **fab** | trace width, copper gaps, via and drill sizes, annular rings, hole spacing, copper near the board edge or unplated holes — against a fab's published minimums (JLCPCB 2-layer included) |
| **connectivity** | shorts (two intended nets touching) and opens (one intended net split), using the copper, not the netlist |
| **netlist expectations** | your own table of what each pin must connect to, written independently of the design file |
| **electrical** | a DC worst-case model of the board, see below |
| **snapshot** | the board no longer matches what you ordered (copper, drills, outline, BOM values) |
| **gerbers** | the fabrication zip has its layers, assembly files and sane drill sizes |

Python 3.10+, standard library only.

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

Every rating carries its source. A rating without a source is reported as a warning
(`assumptions`) until someone checks the datasheet.

It is a DC model. It does not simulate timing, inrush, ESD or signal integrity.

## Firmware

`pcbcheck.firmware` reads pin numbers from firmware and compares them with the copper:
`python_constants()` loads a MicroPython/CPython module with `machine` stubbed out,
`c_defines()` reads `#define NAME value` from a C header, and `check_pin_map()` asserts
that each connector pin shares copper with the MCU pin the firmware uses.

## Not covered yet

Planned, roughly in this order: inrush current, temperature rise (regulator and resistor
dissipation), decoupling capacitors near IC supply pins, power-up/down sequencing,
signal integrity. EMI/ESD needs a lab, not a script.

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
r.print()
r.exit()
```

Run it after `tsci build` (and `tsci export -f gerbers` if you check the zip).

### In CI

Pin this repository to a commit, so a change here never silently changes your results:

```yaml
- uses: actions/checkout@v4
  with:
    repository: yuki5155/sloth-pcb-check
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
