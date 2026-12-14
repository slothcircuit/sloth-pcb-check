"""Each check must pass a good board and catch a deliberately broken one."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fixtures import Builder  # noqa: E402

from pcbcheck import (  # noqa: E402
    GPIO, INPUT, JLCPCB_2LAYER, OUTPUT, POWER_IN, Model, Pin, Rating, Report,
    bits, c_defines, check_connectivity, check_manufacturing, check_pin_map, check_snapshot,
    ipc2221_external_amps, python_constants,
)
from pcbcheck.geometry import segment_distance  # noqa: E402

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
        self.assertEqual(levels(r, "connectivity"), ["OK", "OK"])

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

    def test_assumption_is_warned(self):
        m = model(mcu_board().build())
        m.rail("U1.3V3", "3V3", 3.3, Rating(300))  # no source
        r = self.run_model(m)
        self.assertIn("WARN", levels(r, "assumptions"))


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
    def test_strict_fails_on_assumptions(self):
        m = model(mcu_board().build())
        m.strict = True
        m.rail("U1.3V3", "3V3", 3.3, Rating(300))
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
        self.assertIn("WARN", levels(r, "coverage"))
        m = model(b.build())
        m.strict = True
        r = Report()
        m.check(r)
        self.assertIn("FAIL", levels(r, "coverage"))


class Firmware(unittest.TestCase):
    def test_c_defines(self):
        with tempfile.TemporaryDirectory() as d:
            h = Path(d) / "pins.h"
            h.write_text("#define PIN_RD 27\n#define PIN_CS (28u) // ROM\n#define AD_MASK 0xFFFF\n#define NAME \"x\"\n")
            self.assertEqual(c_defines(h), {"PIN_RD": 27, "PIN_CS": 28, "AD_MASK": 0xFFFF})

    def test_python_constants_with_stubs(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "fw.py"
            f.write_text("from machine import Pin, mem32\nRD = 1 << 27\nMAP = {4: 27}\nMAP.update({5: 28})\n")
            g = python_constants(f)
            self.assertEqual((g["RD"], g["MAP"]), (1 << 27, {4: 27, 5: 28}))
            self.assertEqual(bits(g["RD"]), [27])

    def test_pin_map(self):
        b = mcu_board().build()
        r = Report()
        check_pin_map(b, r, {"R1.pin1": "U1.GP0"})
        self.assertEqual(levels(r, "firmware"), ["OK"])
        r = Report()
        check_pin_map(b, r, {"R1.pin1": "U1.3V3"})
        self.assertEqual(levels(r, "firmware"), ["FAIL"])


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


if __name__ == "__main__":
    unittest.main()
