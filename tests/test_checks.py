"""Each check must pass a good board and catch a deliberately broken one."""

from __future__ import annotations

import json
import random
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fixtures import Builder  # noqa: E402

from pcbcheck import (  # noqa: E402
    GPIO, INPUT, JLCPCB_2LAYER, OUTPUT, POWER_IN, Board, Model, Pin, Rating, Report,
    bits, c_defines, check_connectivity, check_gerber_zip, check_manufacturing, check_pin_map, check_snapshot,
    ipc2221_external_amps, python_constants,
)
from pcbcheck.geometry import Copper, gap, near_pairs, segment_distance  # noqa: E402

SRC = "test datasheet"
MCU_PIN = Pin(GPIO, v_max=3.6, v_max_off=3.63, drive_v=3.3, max_ma=Rating(4.0, SRC), reset="pulldown", group="mcu")


def levels(r: Report, section_part: str) -> list[str]:
    return [x.level for x in r.results if section_part in x.section]


def mcu_board(load_ohms=1000.0):
    """MCU GPIO -> resistor -> GND rail; 3V3 rail pin; all wired with traces."""
    b = Builder()
    b.component("U1", {"GP0": (-10, 0), "3V3": (-10, 5), "GND": (-10, -5)})
    b.resistor("R1", load_ohms, (0, 0), (0, -5))
    b.net("sig", "U1.GP0", "R1.pin1").net("gnd", "U1.GND", "R1.pin2")
    b.trace((-10, 0), (0, 0)).trace((-10, -5), (0, -5))
    return b


class Geometry(unittest.TestCase):
    def test_segment_distance(self):
        self.assertAlmostEqual(segment_distance((0, 0), (10, 0), (0, 1), (10, 1)), 1.0)
        self.assertEqual(segment_distance((0, -1), (0, 1), (-1, 0), (1, 0)), 0.0)

    def test_ipc2221(self):
        # ~0.25 mm (10 mil) outer trace, 1 oz, +10 °C is a little under 1 A
        self.assertTrue(0.7 < ipc2221_external_amps(0.254, 1.0, 10) < 1.0)


class Connectivity(unittest.TestCase):
    def test_good(self):
        r = Report()
        check_connectivity(mcu_board().build(), r)
        self.assertEqual(levels(r, "connectivity"), ["OK"] * 4)

    def test_short(self):
        b = mcu_board()
        b.trace((0, 0), (0, -5))  # signal touches GND
        r = Report()
        check_connectivity(b.build(), r)
        self.assertIn("FAIL", levels(r, "connectivity"))

    def test_open(self):
        b = Builder()
        b.component("U1", {"A": (-10, 0)}).component("U2", {"A": (10, 0)}).net("n", "U1.A", "U2.A")
        r = Report()
        check_connectivity(b.build(), r)
        self.assertIn("FAIL", levels(r, "connectivity"))


class Fab(unittest.TestCase):
    def test_good(self):
        r = Report()
        check_manufacturing(mcu_board().build(), JLCPCB_2LAYER, r, clearance_warn=None)
        self.assertNotIn("FAIL", levels(r, "fab"))

    def test_narrow_trace_and_small_gap(self):
        b = mcu_board()
        b.trace((0.56, 0), (3, 0), width=0.05)  # 0.05 mm wide, 0.035 mm from R1's pad
        r = Report()
        check_manufacturing(b.build(), JLCPCB_2LAYER, r, clearance_warn=None)
        msgs = [x.message for x in r.results if x.level == "FAIL"]
        self.assertTrue(any("narrowest trace" in m for m in msgs))
        self.assertTrue(any("copper gap" in m for m in msgs))

    def test_via_standard_size(self):
        b = mcu_board()
        b.via(5, 0).trace((0, 0), (5, 0))  # 0.3 / 0.6 mm on the sig net
        r = Report()
        check_manufacturing(b.build(), JLCPCB_2LAYER, r, clearance_warn=None)
        self.assertNotIn("FAIL", levels(r, "fab"))

    def test_via_below_standard_process(self):
        # tscircuit's default via (0.2 / 0.3 mm) is buildable only as a paid extra at JLCPCB
        b = mcu_board()
        b.via(5, 0, drill=0.2, diameter=0.3).trace((0, 0), (5, 0))
        r = Report()
        check_manufacturing(b.build(), JLCPCB_2LAYER, r, clearance_warn=None)
        msgs = [x.message for x in r.results if x.level == "FAIL"]
        self.assertTrue(any("smallest via drill" in m for m in msgs))
        self.assertTrue(any("smallest via diameter" in m for m in msgs))

    def test_copper_outside(self):
        b = mcu_board()
        b.trace((0, 0), (25, 0))  # board is 40 wide: x = 25 is outside
        r = Report()
        check_manufacturing(b.build(), JLCPCB_2LAYER, r, clearance_warn=None)
        self.assertTrue(any("inside the board outline" in x.message and x.level == "FAIL" for x in r.results))


def model(board, **kw):
    m = Model(board)
    m.rail("U1.3V3", "3V3", 3.3, Rating(300, SRC))
    m.ground("U1.GND")
    m.pin("U1.GP0", MCU_PIN)
    m.mcu_total("mcu", Rating(100, SRC))
    m.resistors(0.01, Rating(0.1, SRC), Rating(75, SRC))
    m.leds(1.6, 2.4, Rating(25, SRC))
    return m


class Electrical(unittest.TestCase):
    def run_model(self, m):
        r = Report()
        m.check(r)
        return r

    def fails(self, r, section):
        return [x.message for x in r.results if x.level == "FAIL" and section in x.section]

    def test_good(self):
        r = self.run_model(model(mcu_board(1000).build()))
        self.assertFalse([x for x in r.results if x.level == "FAIL"], r.results)

    def test_gpio_current_with_tolerance(self):
        # 825 Ω nominal: 3.3 / 825 = 4.0 mA, but 1 % low gives 4.04 mA -> over 4 mA
        r = self.run_model(model(mcu_board(825).build()))
        self.assertTrue(self.fails(r, "gpio-current"))

    def test_mcu_total(self):
        b = mcu_board(1000)
        m = model(b.build())
        m.mcu_total("mcu", Rating(3.0, SRC))
        self.assertTrue(self.fails(self.run_model(m), "gpio-current"))

    def test_part_rating(self):
        b = Builder()
        b.component("U1", {"3V3": (-10, 5), "GND": (-10, -5)})
        b.resistor("R1", 33, (0, 5), (0, -5)).net("v", "U1.3V3", "R1.pin1").net("g", "U1.GND", "R1.pin2")
        b.trace((-10, 5), (0, 5)).trace((-10, -5), (0, -5))
        m = Model(b.build())
        m.rail("U1.3V3", "3V3", 3.3, Rating(1000, SRC)).ground("U1.GND").resistors(0.01, Rating(0.1, SRC), Rating(75, SRC))
        r = self.run_model(m)  # 3.3^2 / 32.67 = 0.33 W on a 0.1 W part
        self.assertTrue(self.fails(r, "part-ratings"))

    def test_power_budget(self):
        b = mcu_board()
        b.component("J1", {"VDD": (10, 5)}).net("v", "U1.3V3", "J1.VDD").trace((-10, 5), (10, 5))
        m = model(b.build())
        m.pin("J1.VDD", Pin(POWER_IN, v_max=3.6, max_ma=Rating(500, SRC)))
        self.assertTrue(self.fails(self.run_model(m), "power-budget"))

    def test_voltage(self):
        b = mcu_board()
        b.component("J1", {"IN": (10, 5)}).net("v", "U1.3V3", "J1.IN").trace((-10, 5), (10, 5))
        m = model(b.build())
        m.rail("U1.3V3", "5V", 5.0, Rating(300, SRC))
        m.pin("J1.IN", Pin(INPUT, v_max=3.6))
        self.assertTrue(self.fails(self.run_model(m), "voltage"))

    def test_pull_up_does_not_drag_the_rail(self):
        # 3V3 -> R1 -> GP0 (a WR-style pull-up): the GPIO may drive low, but VDD on the rail stays 3.3 V
        b = Builder()
        b.component("U1", {"3V3": (-10, 5), "GP0": (-10, 0), "GND": (-10, -5)})
        b.component("J1", {"VDD": (10, 5), "WR": (10, 0)})
        b.resistor("R1", 4700, (0, 5), (0, 0))
        b.net("v", "U1.3V3", "R1.pin1", "J1.VDD").net("wr", "U1.GP0", "R1.pin2", "J1.WR")
        b.trace((-10, 5), (10, 5)).trace((-10, 0), (10, 0))
        m = Model(b.build())
        m.rail("U1.3V3", "3V3", 3.3, Rating(300, SRC)).ground("U1.GND").pin("U1.GP0", MCU_PIN)
        m.resistors(0.01, Rating(0.1, SRC), Rating(75, SRC))
        m.pin("J1.VDD", Pin(POWER_IN, v_max=3.6, max_ma=Rating(10, SRC), v_op=(2.7, 3.6)))
        m.pin("J1.WR", Pin(INPUT, v_max=3.6, safe_level="high"))
        r = self.run_model(m)
        self.assertFalse(self.fails(r, "voltage"), r.results)
        self.assertFalse(self.fails(r, "boot-state"), r.results)

    def test_contention_gpio_to_rail(self):
        b = mcu_board()
        b.trace((-10, 0), (-10, 5))  # GP0 straight to 3V3
        b.net("sig", "U1.GP0", "U1.3V3", "R1.pin1")
        self.assertTrue(self.fails(self.run_model(model(b.build())), "contention"))

    def test_contention_external_driver_warns(self):
        b = mcu_board()
        b.component("J1", {"D": (10, 0)}).net("sig", "U1.GP0", "R1.pin1", "J1.D").trace((0, 0), (10, 0))
        m = model(b.build())
        m.pin("J1.D", Pin(OUTPUT, v_max=3.6, drive_v=3.3))
        r = self.run_model(m)
        self.assertIn("WARN", levels(r, "contention"))

    def test_boot_state(self):
        b = mcu_board(1000)
        b.component("J1", {"WR": (10, 0)}).net("sig", "U1.GP0", "R1.pin1", "J1.WR").trace((0, 0), (10, 0))
        m = model(b.build())
        m.pin("J1.WR", Pin(INPUT, v_max=3.6, safe_level="high"))
        self.assertTrue(self.fails(self.run_model(m), "boot-state"))  # R1 pulls it low

    def test_back_power(self):
        b = mcu_board()
        b.component("J1", {"OUT": (10, 0)}).net("sig", "U1.GP0", "R1.pin1", "J1.OUT").trace((0, 0), (10, 0))
        m = model(b.build())
        m.pin("U1.GP0", Pin(GPIO, v_max=3.6, v_max_off=None, drive_v=3.3, max_ma=Rating(4, SRC)))
        m.pin("J1.OUT", Pin(OUTPUT, v_max=3.6, drive_v=3.3, domain="sensor"))
        m.power_scenario("board off, sensor on", off={"main"}, on={"sensor"})
        self.assertTrue(self.fails(self.run_model(m), "back-power"))

    def test_trace_current(self):
        b = mcu_board()
        b.component("J1", {"VDD": (10, 5)}).net("v", "U1.3V3", "J1.VDD").trace((-10, 5), (10, 5), width=0.1)
        m = model(b.build())
        m.rail("U1.3V3", "3V3", 3.3, Rating(5000, SRC))
        m.pin("J1.VDD", Pin(POWER_IN, v_max=3.6, max_ma=Rating(2000, SRC)))
        self.assertTrue(self.fails(self.run_model(m), "trace-current"))

    def test_led_reverse_blocks(self):
        b = mcu_board()
        b.led("D1", (0, -10), (-10, 0)).net("sig", "U1.GP0", "R1.pin1", "D1.pin2").net("gnd", "U1.GND", "R1.pin2", "D1.pin1")
        b.trace((-10, 0), (-10, 0)).trace((0, -10), (0, -5))
        r = self.run_model(model(b.build()))
        self.assertFalse(self.fails(r, "gpio-current"))

    def test_assumption_fails_by_default(self):
        m = model(mcu_board().build())
        m.rail("U1.3V3", "3V3", 3.3, Rating(300))  # no source
        r = self.run_model(m)
        self.assertIn("FAIL", levels(r, "assumptions"))

    def test_lenient_mode_warns(self):
        m = model(mcu_board().build())
        m.strict = False
        m.rail("U1.3V3", "3V3", 3.3, Rating(300))
        r = self.run_model(m)
        self.assertEqual(levels(r, "assumptions"), ["WARN"])
        self.assertIn("WARN", levels(r, "strict"))  # the report says strict mode is off


class Margins(unittest.TestCase):
    def run_model(self, m):
        r = Report()
        m.check(r)
        return r

    def test_total_needs_margin(self):
        m = model(mcu_board(1000).build())  # 3.33 mA worst case
        m.mcu_total("mcu", Rating(4.0, SRC))  # 83 % of the limit, over the default 80 %
        r = self.run_model(m)
        self.assertTrue(any(x.level == "FAIL" and "allowed" in x.message for x in r.results))

    def test_firmware_contract(self):
        m = model(mcu_board(1000).build())
        m.mcu_total("mcu", Rating(4.0, SRC), max_driven=0, contract="firmware never drives this pin")
        r = self.run_model(m)
        self.assertFalse([x for x in r.results if x.level == "FAIL" and "gpio-current" in x.section])
        self.assertIn("WARN", levels(r, "gpio-current"))  # reminds that the contract carries the margin


class Unverified(unittest.TestCase):
    def test_accepted_assumption_warns_with_reason(self):
        m = model(mcu_board().build())
        cap = Rating(300)
        m.rail("U1.3V3", "3V3", 3.3, cap).accept_assumption(cap, "boards ordered on it; measure first")
        r = Report()
        m.check(r)
        self.assertEqual(levels(r, "assumptions"), ["WARN"])
        self.assertTrue(any("measure first" in x.message for x in r.results))
        with self.assertRaises(ValueError):
            m.accept_assumption(cap, "")

    def test_accepting_one_does_not_accept_others(self):
        m = model(mcu_board().build())
        m.rail("U1.3V3", "3V3", 3.3, Rating(300)).accept_assumption(Rating(301), "another value")
        r = Report()
        m.check(r)
        self.assertIn("FAIL", levels(r, "assumptions"))

    def test_all_sourced(self):
        r = Report()
        model(mcu_board().build()).check(r)
        self.assertEqual(levels(r, "assumptions"), ["OK"])

    def test_coverage(self):
        b = mcu_board()
        b.component("J1", {"X": (10, 0)}).net("sig", "U1.GP0", "R1.pin1", "J1.X").trace((0, 0), (10, 0))
        r = Report()
        model(b.build()).check(r)
        self.assertIn("FAIL", levels(r, "coverage"))
        m = model(b.build())
        m.strict = False
        r = Report()
        m.check(r)
        self.assertIn("WARN", levels(r, "coverage"))


class Firmware(unittest.TestCase):
    def test_c_defines(self):
        with tempfile.TemporaryDirectory() as d:
            h = Path(d) / "pins.h"
            h.write_text("#define PIN_RD 27\n#define PIN_CS (28u) // ROM\n#define AD_MASK 0xFFFF\n#define NAME \"x\"\n")
            self.assertEqual(c_defines(h), {"PIN_RD": 27, "PIN_CS": 28, "AD_MASK": 0xFFFF})

    def constants(self, source: str):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "fw.py"
            f.write_text(source)
            return python_constants(f), Path(d)

    def test_python_constants(self):
        g, _ = self.constants("from machine import Pin, mem32\nRD = 1 << 27\nMAP = {4: 27}\nMAP.update({5: 28})\n"
                              "MAP.update({6 + i: i for i in range(2)})\nV1 = False\nCS = 28 if V1 else 29\n"
                              "if V1:\n    PINS = [1]\nelse:\n    PINS = list(range(3)) + [CS]\n")
        self.assertEqual((g["RD"], g["MAP"], g["CS"], g["PINS"]), (1 << 27, {4: 27, 5: 28, 6: 0, 7: 1}, 29, [0, 1, 2, 29]))
        self.assertEqual(bits(g["RD"]), [27])

    def test_python_constants_never_runs_code(self):
        g, d = self.constants("import os\nopen('touched', 'w').write('x')\n"
                              "def f():\n    return 1\nX = f()\nY = 2\nraise SystemExit(3)\nZ = 4\n")
        self.assertFalse((d / "touched").exists())
        self.assertEqual((g["Y"], g["Z"]), (2, 4))
        for name in ("X", "os", "f"):
            with self.assertRaises(KeyError):
                g[name]

    def test_python_constants_unknown_branch(self):
        # the test depends on the hardware: keep only what both branches agree on
        g, _ = self.constants("import os\nif 'RP2350' in os.uname().machine:\n    A, B = 1, 5\nelse:\n    A, B = 2, 5\n")
        self.assertEqual(g["B"], 5)
        with self.assertRaises(KeyError):
            g["A"]

    def test_python_constants_size_limits(self):
        g, _ = self.constants("BIG = 1 << 10**9\nLONG = [0] * 10**9\nOK = 3\n")
        self.assertEqual(g["OK"], 3)
        for name in ("BIG", "LONG"):
            with self.assertRaises(KeyError):
                g[name]

    def test_pin_map(self):
        b = mcu_board().build()
        r = Report()
        check_pin_map(b, r, {"R1.pin1": "U1.GP0"})
        self.assertEqual(levels(r, "firmware"), ["OK"])
        r = Report()
        check_pin_map(b, r, {"R1.pin1": "U1.3V3"})
        self.assertEqual(levels(r, "firmware"), ["FAIL"])


class UnconnectedPins(unittest.TestCase):
    def test_pin_without_copper_fails(self):
        b = mcu_board()
        b.component("J1", {"A": (10, 0)}).net("sig", "U1.GP0", "R1.pin1", "J1.A")
        b.els = [e for e in b.els if not (e["type"] == "pcb_smtpad" and e["x"] == 10)]  # J1.A loses its pad
        board = b.build()
        self.assertEqual([p.label for p in board.bare], ["J1.A"])
        r = Report()
        check_connectivity(board, r)
        self.assertTrue(any(x.level == "FAIL" and "J1.A" in x.message for x in r.results))

    def test_pins_without_copper_are_not_connected_to_each_other(self):
        b = Builder()
        b.component("U1", {"A": (-10, 0), "B": (-10, 5)})
        b.els = [e for e in b.els if e["type"] != "pcb_smtpad"]
        board = b.build()
        self.assertEqual(board.connected("U1.A"), {"U1.A"})
        self.assertNotEqual(board.port("U1.A").net, board.port("U1.B").net)

    def test_pin_not_placed_fails(self):
        b = mcu_board()
        b.component("J1", {"A": (10, 0)}).net("sig", "U1.GP0", "R1.pin1", "J1.A")
        b.els = [e for e in b.els if not (e["type"] in ("pcb_smtpad", "pcb_port") and e.get("x") == 10)]
        board = b.build()
        r = Report()
        check_connectivity(board, r)
        self.assertTrue(any(x.level == "FAIL" and "placed" in x.message for x in r.results))

    def test_spare_pin_may_be_bare(self):
        b = mcu_board()
        b.component("J1", {"A": (10, 0)}).net("sig", "U1.GP0", "R1.pin1", "J1.A")
        b.els = [e for e in b.els if not (e["type"] == "pcb_smtpad" and e["x"] == 10)]
        r = Report()
        check_connectivity(b.build(), r, spare=lambda p: p.label == "J1.A")
        self.assertNotIn("FAIL", levels(r, "connectivity"))


class Shapes(unittest.TestCase):
    def pad(self, **kw):
        b = Builder()
        b.component("U1", {"A": (0, 0)})
        pad = next(e for e in b.els if e["type"] == "pcb_smtpad")
        pad.update(kw)
        return b

    def test_round_pill_rotated_polygon_pads_connect(self):
        for kw in ({"shape": "circle", "radius": 0.5}, {"shape": "pill", "width": 2.0, "height": 1.0, "radius": 0.5},
                   {"shape": "rotated_rect", "ccw_rotation": 45}, {"shape": "rect", "ccw_rotation": 90},
                   {"shape": "polygon", "points": [{"x": -0.5, "y": -0.5}, {"x": 0.5, "y": -0.5}, {"x": 0, "y": 0.5}]}):
            b = self.pad(**kw)
            b.component("U2", {"A": (5, 0)}).net("n", "U1.A", "U2.A").trace((0, 0), (5, 0))
            r = Report()
            check_connectivity(b.build(), r)
            self.assertNotIn("FAIL", levels(r, "connectivity"), kw)

    def test_quarter_turn_keeps_rect_points(self):
        b = self.pad(ccw_rotation=90, width=2.0, height=1.0).build()
        xs = sorted({round(p[0], 6) for p in b.copper[0].poly})
        self.assertEqual(xs, [-0.5, 0.5])  # 2 x 1 turned a quarter = 1 wide

    def test_unknown_pad_shape_is_an_error(self):
        with self.assertRaises(ValueError) as e:
            self.pad(shape="hexagon").build()
        self.assertIn("hexagon", str(e.exception))

    def test_unknown_element_type_is_an_error(self):
        b = mcu_board()
        b.els.append({"type": "pcb_copper_pour", "layer": "top"})
        with self.assertRaises(ValueError) as e:
            b.build()
        self.assertIn("pcb_copper_pour", str(e.exception))
        Board.from_elements(b.els, "x", ignore_types={"pcb_copper_pour"})  # the caller vouches for it

    def test_non_copper_types_are_fine(self):
        b = mcu_board()
        b.els += [{"type": "pcb_silkscreen_text", "text": "hi"}, {"type": "pcb_courtyard_rect"},
                  {"type": "pcb_trace_error", "message": "x"}, {"type": "pcb_component"}]
        b.build()

    def test_layer_change_without_via_is_an_error(self):
        b = mcu_board()
        b.els.append({"type": "pcb_trace", "pcb_trace_id": "t9", "route": [
            {"route_type": "wire", "x": 0, "y": 0, "width": 0.25, "layer": "top"},
            {"route_type": "wire", "x": 5, "y": 0, "width": 0.25, "layer": "bottom"}]})
        with self.assertRaises(ValueError):
            b.build()

    def test_route_via_needs_a_pcb_via(self):
        route = [{"route_type": "wire", "x": 0, "y": 0, "width": 0.25, "layer": "top"},
                 {"route_type": "via", "x": 5, "y": 0, "from_layer": "top", "to_layer": "bottom"},
                 {"route_type": "wire", "x": 5, "y": 0, "width": 0.25, "layer": "bottom"}]
        b = mcu_board()
        b.els.append({"type": "pcb_trace", "pcb_trace_id": "t9", "route": route})
        with self.assertRaises(ValueError):
            b.build()
        b.via(5, 0)
        b.build()

    def test_unknown_route_type_is_an_error(self):
        b = mcu_board()
        b.els.append({"type": "pcb_trace", "pcb_trace_id": "t9", "route": [
            {"route_type": "wire", "x": 0, "y": 0, "width": 0.25, "layer": "top"},
            {"route_type": "arc", "x": 5, "y": 0, "width": 0.25, "layer": "top"}]})
        with self.assertRaises(ValueError):
            b.build()


class NearPairs(unittest.TestCase):
    def test_same_as_all_pairs(self):
        rng = random.Random(1)
        shapes = []
        for _ in range(300):
            x, y = rng.uniform(-20, 20), rng.uniform(-20, 20)
            if rng.random() < 0.5:
                shapes.append(Copper("trace", ("top",), [((x, y), (x + rng.uniform(-8, 8), y + rng.uniform(-8, 8)))], 0.1))
            else:
                shapes.append(Copper("via", ("top",), [((x, y), (x, y))], rng.uniform(0.1, 1.0)))
        for margin in (1e-6, 0.65):
            brute = {(i, j) for i in range(len(shapes)) for j in range(i + 1, len(shapes)) if gap(shapes[i], shapes[j]) <= margin}
            fast = {(i, j) for i, j in near_pairs(shapes, margin) if gap(shapes[i], shapes[j]) <= margin}
            self.assertEqual(brute, fast)


def write_gerbers(board: Board, path: Path, move_first_pad: float = 0.0, extra_copper: bool = False):
    """A minimal RS-274X / Excellon export of a test board, independent of pcbcheck's reader."""
    def coord(v):
        return f"{round(v * 1e6):d}"

    layers = {}
    for layer, fname in (("top", "F_Cu.gbr"), ("bottom", "B_Cu.gbr")):
        aps, body = {}, []

        def ap(spec):
            if spec not in aps:
                aps[spec] = 10 + len(aps)
            return aps[spec]
        moved = False
        for c in board.copper:
            if layer not in c.layers:
                continue
            if c.poly:
                xs, ys = [p[0] for p in c.poly], [p[1] for p in c.poly]
                dx = move_first_pad if not moved else 0.0
                moved = True
                body += [f"D{ap(f'R,{max(xs) - min(xs):.6f}X{max(ys) - min(ys):.6f}')}*",
                         f"X{coord((min(xs) + max(xs)) / 2 + dx)}Y{coord((min(ys) + max(ys)) / 2)}D03*"]
            else:
                (p, q), = c.segs
                body.append(f"D{ap(f'C,{c.r * 2:.6f}')}*")
                if p == q:
                    body.append(f"X{coord(p[0])}Y{coord(p[1])}D03*")
                else:
                    body += [f"X{coord(p[0])}Y{coord(p[1])}D02*", f"X{coord(q[0])}Y{coord(q[1])}D01*"]
        if extra_copper and layer == "top":
            body += [f"D{ap('C,0.500000')}*", "X15000000Y10000000D03*"]
        head = ["%FSLAX46Y46*%", "%MOMM*%", "G01*", "%LPD*%"] + [f"%ADD{n}{spec}*%" for spec, n in aps.items()]
        layers[fname] = "\n".join(head + body + ["M02*"])
    n = len(board.outline)
    edge = ["%FSLAX46Y46*%", "%MOMM*%", "%ADD10C,0.050000*%", "D10*",
            f"X{coord(board.outline[0][0])}Y{coord(board.outline[0][1])}D02*"]
    edge += [f"X{coord(board.outline[(i + 1) % n][0])}Y{coord(board.outline[(i + 1) % n][1])}D01*" for i in range(n)]
    layers["Edge_Cuts.gbr"] = "\n".join(edge + ["M02*"])
    drills = [c for c in board.copper if c.kind in ("via", "hole")]
    tools = sorted({c.drill for c in drills})
    drl = ["M48", "METRIC"] + [f"T{10 + i}C{d:.6f}" for i, d in enumerate(tools)] + ["%", "G90", "G05"]
    for i, d in enumerate(tools):
        drl.append(f"T{10 + i}")
        drl += [f"X{c.center[0]:.4f}Y{c.center[1]:.4f}" for c in drills if c.drill == d]
    layers["drill.drl"] = "\n".join(drl + ["M30"])
    with zipfile.ZipFile(path, "w") as z:
        for f in ("F_Mask.gbr", "B_Mask.gbr"):
            z.writestr(f, "M02*")
        for f, text in layers.items():
            z.writestr(f, text)


class Gerbers(unittest.TestCase):
    def board(self):
        b = mcu_board()
        b.via(5, 0).trace((0, 0), (5, 0))
        b.trace((5, 0), (5, 5), layer="bottom")
        return b.build()

    def run_zip(self, **kw):
        board = self.board()
        with tempfile.TemporaryDirectory() as d:
            z = Path(d) / "g.zip"
            write_gerbers(board, z, **kw)
            r = Report()
            check_gerber_zip("t", z, JLCPCB_2LAYER, r, board=board)
            return r

    def test_matching_zip_passes(self):
        r = self.run_zip()
        self.assertNotIn("FAIL", levels(r, "gerbers"), [x.message for x in r.results if x.level == "FAIL"])
        self.assertTrue(any("F_Cu.gbr copper" in x.message for x in r.results))

    def test_moved_pad_fails(self):
        r = self.run_zip(move_first_pad=0.05)
        fails = [x.message for x in r.results if x.level == "FAIL"]
        self.assertTrue(any("F_Cu.gbr" in m and "not in the gerber" in m for m in fails), fails)

    def test_extra_copper_fails(self):
        fails = [x.message for x in self.run_zip(extra_copper=True).results if x.level == "FAIL"]
        self.assertTrue(any("not on the board" in m for m in fails), fails)

    def test_arc_is_not_skipped(self):
        from pcbcheck.gerber import parse_gerber
        g = parse_gerber("%FSLAX46Y46*%%MOMM*%%ADD10C,0.25*%D10*X0Y0D02*G02*X1000000Y0I500000J0D01*M02*")
        self.assertTrue(g.unsupported)


class Snapshot(unittest.TestCase):
    def test_change_is_caught(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "ordered.json"
            board = mcu_board().build("a")
            check_snapshot([board], path, Report(), update=True)
            r = Report()
            check_snapshot([board], path, r)
            self.assertEqual(levels(r, "snapshot"), ["OK"])
            moved = mcu_board()
            moved.trace((-10, 0), (0, 1))
            r = Report()
            check_snapshot([moved.build("a")], path, r)
            self.assertEqual(levels(r, "snapshot"), ["FAIL"])
            self.assertIn("a", json.loads(path.read_text()))

    def test_pending_change_only_warns(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "ordered.json"
            check_snapshot([mcu_board().build("a")], path, Report(), update=True)
            moved = mcu_board()
            moved.trace((-10, 0), (0, 1))
            r = Report()
            check_snapshot([moved.build("a")], path, r, pending={"a": "v2.1 changes"})
            self.assertEqual(levels(r, "snapshot"), ["WARN"])
            self.assertIn("v2.1 changes", r.results[-1].message)

    def test_stale_or_unknown_pending_warns(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "ordered.json"
            board = mcu_board().build("a")
            check_snapshot([board], path, Report(), update=True)
            r = Report()
            check_snapshot([board], path, r, pending={"a": "old", "ghost": "typo"})
            msgs = [x.message for x in r.results if x.level == "WARN"]
            self.assertEqual(r.count("FAIL"), 0)
            self.assertTrue(any("remove it from the pending list" in m for m in msgs), msgs)
            self.assertTrue(any("no board with this name" in m for m in msgs), msgs)

    def test_pending_does_not_hide_other_boards(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "ordered.json"
            check_snapshot([mcu_board().build("a"), mcu_board().build("b")], path, Report(), update=True)
            moved = mcu_board()
            moved.trace((-10, 0), (0, 1))
            r = Report()
            check_snapshot([moved.build("a"), moved.build("b")], path, r, pending={"a": "planned"})
            self.assertEqual([x.level for x in r.results if x.section == "b / snapshot"], ["FAIL"])


if __name__ == "__main__":
    unittest.main()
