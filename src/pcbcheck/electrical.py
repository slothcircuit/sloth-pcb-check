"""Electrical safety checks from a small DC model of the board.

You describe what the copper cannot tell: which pins are power rails, which are MCU
GPIOs, what an external device (a cartridge, a sensor...) does on each pin, and the
ratings of the parts. Resistors and LEDs are read from the board. Then ``Model.check``
runs these checks with worst-case values (resistor tolerance, LED forward voltage):

=====================  ==========================================================
gpio-current           each GPIO and each MCU's total stay under their limits
power-budget           each rail's load stays under its capacity
voltage                every voltage a net can reach is inside every pin's range
tolerance              currents use R*(1 - tol); missing tolerances are warned
contention             no two outputs are wired together without a resistor
boot-state             pins that must sit at a level do so before firmware runs
back-power             with a power domain off, no signal can feed its pins
trace-current          trace widths carry the expected current (IPC-2221)
part-ratings           resistor power/voltage and LED current keep a margin
=====================  ==========================================================

The model is DC and worst-case. It does not simulate timing, inrush or ESD.

Strict by default: a rating without a source, or a connected pin without a model, fails.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace

from .board import Board, Port
from .report import Report

INF = math.inf


@dataclass(frozen=True)
class Rating:
    """A number from a datasheet. Leave ``source`` empty for an assumption: it is reported as a warning."""

    value: float
    source: str = ""
    name: str = ""


# Pin kinds
POWER_OUT = "power_out"  # a rail source (regulator output, USB 5 V...)
GROUND = "ground"
GPIO = "gpio"  # MCU pin: may be input or drive 0 / drive_v
POWER_IN = "power_in"  # a load's supply pin
INPUT = "input"  # external device input
OUTPUT = "output"  # external device push-pull output
BIDIR = "bidir"  # external device pin that drives at times (data bus)
PASSIVE = "passive"
NC = "nc"

DRIVERS = {GPIO, OUTPUT, BIDIR}


@dataclass(frozen=True)
class Pin:
    kind: str
    v_min: float = -0.3  # absolute minimum while powered
    v_max: float = INF  # absolute maximum while powered
    v_max_off: float | None = None  # absolute maximum while its domain is off (None: 0.3 V, i.e. not fail-safe)
    drive_v: float = 0.0  # high level it drives (GPIO/OUTPUT/BIDIR)
    max_ma: Rating | None = None  # GPIO drive limit, or POWER_IN consumption
    reset: str = "float"  # GPIO before firmware: "pulldown" | "pullup" | "float" | "low" | "high"
    safe_level: str | None = None  # "high" | "low": must hold while firmware is not running
    domain: str = "main"
    group: str = ""  # MCU name for the total-current limit
    v_op: tuple[float, float] | None = None  # POWER_IN operating range


@dataclass(eq=False)
class Element:
    name: str
    kind: str  # "R" | "LED"
    a: int  # net of pin1 (LED: anode)
    b: int  # net of pin2 (LED: cathode)
    r: float = 0.0
    tol: float = 0.0
    vf_min: float = 0.0
    vf_max: float = 0.0
    power: Rating | None = None
    voltage: Rating | None = None
    max_ma: Rating | None = None


@dataclass
class Rail:
    name: str
    volts: float
    capacity_ma: Rating | None
    domain: str
    nets: set[int] = field(default_factory=set)


def ipc2221_external_amps(width_mm: float, copper_oz: float, temp_rise_c: float) -> float:
    """IPC-2221 current capacity of an outer-layer trace."""
    width_mil = width_mm / 0.0254
    thickness_mil = 1.378 * copper_oz
    return 0.048 * temp_rise_c**0.44 * (width_mil * thickness_mil) ** 0.725


class Model:
    def __init__(self, board: Board, derating: float = 0.5, strict: bool = True):
        self.b = board
        self.derating = derating  # use at most this fraction of a part's rating
        # Unverified ratings and unmodelled pins fail. strict=False turns both into warnings
        # (for sketching a model); accept_assumption() waives one rating, with a reason.
        self.strict = strict
        self.accepted: dict[Rating, str] = {}
        self.pins: dict[str, Pin] = {}  # port id -> model
        self.rails: list[Rail] = []
        self.fixed: dict[int, tuple[float, str]] = {}  # net -> (volts, rail name)
        self.mcu_limits: dict[str, tuple[Rating, float, int | None, str]] = {}
        self.acks: dict[int, str] = {}
        self.scenarios: list[tuple[str, set[str], set[str]]] = []
        self.r_default: dict = {"tol": None, "power": None, "voltage": None}
        self.r_override: dict[str, dict] = {}
        self.led_default: dict = {"vf_min": 1.6, "vf_max": 2.4, "max_ma": None}
        self.elements: list[Element] = []
        self.extra_loads: list[tuple[str, Rating, str]] = []
        self._ratings_used: dict[Rating, str] = {}  # rating -> what it limits

    # ---------- description ----------

    def _ports(self, which: str | Callable[[Port], bool]) -> list[Port]:
        if callable(which):
            return [p for p in self.b.ports.values() if which(p)]
        return self.b.find_ports(which)

    def pin(self, which: str | Callable[[Port], bool], model: Pin) -> "Model":
        ports = self._ports(which)
        if not ports:
            raise KeyError(f"no pins match {which}")
        for p in ports:
            self.pins[p.id] = model
        return self

    def rail(self, which: str, name: str, volts: float, capacity_ma: Rating | None = None, domain: str = "main") -> "Model":
        rail = Rail(name, volts, capacity_ma, domain)
        ports = self._ports(which)
        redefined = {p.net for p in ports}
        self.rails = [rl for rl in self.rails if not (rl.nets & redefined)]  # a later rail() replaces an earlier one
        for p in ports:
            self.pins[p.id] = Pin(POWER_OUT, domain=domain, drive_v=volts)
            if p.net >= 0:
                rail.nets.add(p.net)
                self.fixed[p.net] = (volts, name)
        self.rails.append(rail)
        return self

    def load(self, rail: str, max_ma: Rating, what: str = "") -> "Model":
        """A load on a rail that is not a pin on this board (e.g. the MCU module's own supply current)."""
        self.extra_loads.append((rail, max_ma, what))
        return self

    def ground(self, which: str, domain: str = "main") -> "Model":
        return self.rail(which, "GND", 0.0, None, domain)

    def mcu_total(self, group: str, max_ma: Rating, margin: float = 0.8, max_driven: int | None = None, contract: str = "") -> "Model":
        """Limit the sum of an MCU's GPIO currents to ``margin`` of ``max_ma``.

        By default every GPIO is assumed to drive at its worst level at the same time. If the
        firmware guarantees fewer outputs (e.g. it refuses to drive pins when a test fixture is
        detected), pass ``max_driven`` and describe the guarantee in ``contract``; the check then
        sums the ``max_driven`` largest currents and reports the contract so it can be verified.
        """
        self.mcu_limits[group] = (max_ma, margin, max_driven, contract)
        return self

    def resistors(self, tolerance: float | None, power: Rating | None, voltage: Rating | None) -> "Model":
        self.r_default = {"tol": tolerance, "power": power, "voltage": voltage}
        return self

    def resistor(self, name: str, **kw) -> "Model":
        self.r_override[name] = kw
        return self

    def leds(self, vf_min: float, vf_max: float, max_ma: Rating | None) -> "Model":
        self.led_default = {"vf_min": vf_min, "vf_max": vf_max, "max_ma": max_ma}
        return self

    def ack_shared_bus(self, label: str, reason: str) -> "Model":
        """A GPIO shares a net with an external driver on purpose (e.g. a data bus)."""
        self.acks[self.b.port(label).net] = reason
        return self

    def accept_assumption(self, rating: Rating, reason: str) -> "Model":
        """Let one sourceless rating pass strict mode as a warning that carries ``reason``
        (e.g. "boards already ordered on this value; measure before the next order").
        Leave the call out in a release check so every assumption must be resolved."""
        if not reason:
            raise ValueError("accept_assumption needs a reason")
        self.accepted[rating] = reason
        return self

    def power_scenario(self, name: str, off: Iterable[str], on: Iterable[str]) -> "Model":
        self.scenarios.append((name, set(off), set(on)))
        return self

    # ---------- netlist ----------

    def _build_elements(self):
        self.elements = []
        for comp in self.b.components.values():
            ports = {p.name: p for p in self.b.ports.values() if p.component == comp.name}
            if comp.ftype == "simple_resistor":
                kw = {**self.r_default, **self.r_override.get(comp.name, {})}
                self.elements.append(Element(comp.name, "R", ports["pin1"].net, ports["pin2"].net, r=float(comp.data["resistance"]),
                                             tol=kw["tol"] if kw["tol"] is not None else 0.05,
                                             power=kw["power"], voltage=kw["voltage"]))
            elif comp.ftype == "simple_led":
                d = self.led_default
                self.elements.append(Element(comp.name, "LED", ports["pin1"].net, ports["pin2"].net,
                                             vf_min=d["vf_min"], vf_max=d["vf_max"], max_ma=d["max_ma"]))

    def _ports_on(self, net: int) -> list[tuple[Port, Pin | None]]:
        return [(p, self.pins.get(p.id)) for p in self.b.net_members(net)]

    def _drivers(self, net: int) -> list[tuple[Port, Pin]]:
        return [(p, m) for p, m in self._ports_on(net) if m and m.kind in DRIVERS]

    def _paths(self, start: int, max_depth: int = 4):
        """Series paths of elements from ``start`` to a net that has a voltage (rail or driver)."""
        out = []

        def walk(net, used, chain):
            if len(chain) > max_depth:
                return
            for e in self.elements:
                if e in used or e.a == e.b:
                    continue
                if e.a == net:
                    nxt, forward = e.b, True
                elif e.b == net:
                    nxt, forward = e.a, False
                else:
                    continue
                step = chain + [(e, forward)]
                ends = self._terminal_voltages(nxt)
                if ends:
                    out.append((step, ends))
                else:
                    walk(nxt, used | {e}, step)

        walk(start, frozenset(), [])
        return out

    def _terminal_voltages(self, net: int) -> list[float]:
        if net in self.fixed:
            return [self.fixed[net][0]]
        levels = set()
        for _, m in self._drivers(net):
            levels |= {0.0, m.drive_v}
        return sorted(levels)

    @staticmethod
    def _path_current(v_from: float, step, v_to: float) -> float:
        """Worst-case (largest) current in mA along a series path."""
        r = sum(e.r * (1 - e.tol) for e, _ in step if e.kind == "R")
        flow_forward = v_from >= v_to
        drop = 0.0
        for e, forward in step:
            if e.kind == "LED":
                conducts = forward == flow_forward  # anode -> cathode along the current
                if not conducts:
                    return 0.0
                drop += e.vf_min
        dv = abs(v_from - v_to) - drop
        if dv <= 0:
            return 0.0
        return INF if r == 0 else dv / r * 1000

    def _source_current(self, net: int, volts: float, record: dict | None = None) -> float:
        total = 0.0
        for step, ends in self._paths(net):
            worst = max(self._path_current(volts, step, v) for v in ends)
            total += worst
            if record is not None:
                for e, _ in step:
                    record[e.name] = max(record.get(e.name, 0.0), worst)
        return total

    def _possible_voltages(self, net: int) -> set[float]:
        """Every DC level a net can be pushed to: rails, drivers, and resistive pulls to those.
        A rail holds its own voltage: a pull-up from the rail to a GPIO does not drag the rail down."""
        if net in self.fixed:
            return {self.fixed[net][0]}
        vs = set(self._terminal_voltages(net))
        for step, ends in self._paths(net):
            if all(e.kind == "R" for e, _ in step):
                vs |= set(ends)
        for _, m in self._ports_on(net):
            if m and m.kind == POWER_OUT:
                vs.add(m.drive_v)
        return vs

    # ---------- checks ----------

    def _use(self, rating: Rating | None, what: str):
        if rating is not None:
            self._ratings_used.setdefault(rating, rating.name or what)

    def check(self, r: Report, copper_oz: float = 1.0, temp_rise_c: float = 10.0):
        self._build_elements()
        name = self.b.name
        element_ma: dict[str, float] = {}

        # gpio-current (uses worst-case resistor tolerance)
        net_current: dict[int, float] = {}
        per_gpio: list[tuple[float, str, Rating | None]] = []
        for p in self.b.ports.values():
            m = self.pins.get(p.id)
            if not m or m.kind != GPIO or len(self.b.net_members(p.net)) < 2:
                continue  # unconnected GPIOs carry no current
            i = max(self._source_current(p.net, v, element_ma) for v in (0.0, m.drive_v))
            net_current[p.net] = max(net_current.get(p.net, 0.0), i)
            per_gpio.append((i, p.label, m.max_ma))
        for i, label, limit in per_gpio:
            if limit:
                self._use(limit, "GPIO current limit (mA)")
                if i > limit.value:
                    r.check(False, f"{name} / gpio-current", f"{label}: worst-case {i:.2f} mA (limit {limit.value} mA)")
        if per_gpio:
            i, label, limit = max(per_gpio)
            ok = all(not lim or x <= lim.value for x, _, lim in per_gpio)
            if ok:
                r.check(True, f"{name} / gpio-current", f"{len(per_gpio)} connected GPIOs, highest worst-case {i:.2f} mA at {label}" + (f" (limit {limit.value} mA)" if limit else ""))
        per_group: dict[str, list[float]] = {}
        for p in self.b.ports.values():
            m = self.pins.get(p.id)
            if m and m.kind == GPIO and len(self.b.net_members(p.net)) >= 2:
                per_group.setdefault(m.group, []).append(max(self._source_current(p.net, v) for v in (0.0, m.drive_v)))
        for group, (limit, margin, max_driven, contract) in self.mcu_limits.items():
            self._use(limit, f"{group} total GPIO current (mA)")
            currents = sorted(per_group.get(group, []), reverse=True)
            everything = sum(currents)
            total = everything if max_driven is None else sum(currents[:max_driven])
            allowed = limit.value * margin
            how = "all GPIOs at their worst level together" if max_driven is None else f"at most {max_driven} GPIOs driven ({contract or 'no contract given'})"
            r.check(total <= allowed, f"{name} / gpio-current",
                    f"{group}: {how}: {total:.1f} mA, allowed {allowed:.0f} mA ({margin:.0%} of {limit.value} mA)")
            if max_driven is not None and everything > allowed:
                r.warn(f"{name} / gpio-current",
                       f"{group}: without the firmware contract it would be {everything:.1f} mA ({everything / limit.value:.0%} of the limit); keep the contract verified")

        # power-budget
        for rail in self.rails:
            if rail.name == "GND":
                continue
            load = 0.0
            for net in rail.nets:
                load += self._source_current(net, rail.volts, element_ma)
                for p, m in self._ports_on(net):
                    if m and m.kind == POWER_IN and m.max_ma:
                        self._use(m.max_ma, f"{p.label} supply current (mA)")
                        load += m.max_ma.value
                net_current[net] = max(net_current.get(net, 0.0), load)
            for rail_name, rating, what in self.extra_loads:
                if rail_name == rail.name:
                    self._use(rating, what or f"load on {rail_name} (mA)")
                    load += rating.value
            if rail.capacity_ma:
                self._use(rail.capacity_ma, f"{rail.name} rail capacity (mA)")
                r.check(load <= rail.capacity_ma.value, f"{name} / power-budget",
                        f"{rail.name} ({rail.volts} V): worst-case load {load:.1f} mA = {load * rail.volts:.0f} mW (capacity {rail.capacity_ma.value} mA)")
            else:
                r.warn(f"{name} / power-budget", f"{rail.name}: worst-case load {load:.1f} mA, but the rail has no capacity set")
        gnd_nets = {n for rail in self.rails if rail.name == "GND" for n in rail.nets}
        total_load = sum(v for n, v in net_current.items() if n in {x for rl in self.rails if rl.name != "GND" for x in rl.nets})
        for n in gnd_nets:
            net_current[n] = max(net_current.get(n, 0.0), total_load)

        # voltage
        checked, failures = 0, 0
        for net in {p.net for p in self.b.ports.values() if p.net >= 0}:
            vs = self._possible_voltages(net)
            if not vs:
                continue
            for p, m in self._ports_on(net):
                if not m or m.kind in (NC, PASSIVE):
                    continue
                checked += 1
                bad = [v for v in vs if v < m.v_min or v > m.v_max]
                if bad:
                    failures += 1
                    r.check(False, f"{name} / voltage", f"{p.label}: can see {sorted(bad)} V, outside {m.v_min}..{m.v_max} V")
                if m.kind == POWER_IN and m.v_op:
                    lo, hi = m.v_op
                    r.check(all(lo <= v <= hi for v in vs), f"{name} / voltage", f"{p.label}: supply {sorted(vs)} V within operating range {lo}..{hi} V")
        if checked and not failures:
            r.check(True, f"{name} / voltage", f"{checked} modelled pins: every level their nets can reach is inside their ratings")

        # tolerance
        for e in self.elements:
            if e.kind == "R":
                given = self.r_override.get(e.name, {}).get("tol", self.r_default["tol"])
                if given is None:
                    r.warn(f"{name} / tolerance", f"{e.name}: no tolerance given, assumed ±5%")
        if any(e.kind == "R" for e in self.elements):
            r.check(True, f"{name} / tolerance", "all currents above use the minimum resistance R*(1-tol)")

        # contention
        acked: dict[str, list[str]] = {}
        for net in {p.net for p in self.b.ports.values() if p.net >= 0}:
            drivers = self._drivers(net)
            gpios = [p.label for p, m in drivers if m.kind == GPIO]
            externals = [p.label for p, m in drivers if m.kind in (OUTPUT, BIDIR)]
            fixed = self.fixed.get(net)
            if fixed and (gpios or [p for p, m in drivers if m.kind == OUTPUT]):
                r.check(False, f"{name} / contention", f"{gpios + externals} wired straight to rail {fixed[1]}")
            elif len(gpios) > 1:
                r.check(False, f"{name} / contention", f"GPIOs {gpios} share one net with no resistor")
            elif gpios and externals:
                if net in self.acks:
                    acked.setdefault(self.acks[net], []).append(gpios[0])
                else:
                    r.warn(f"{name} / contention", f"{gpios[0]} shares a net with external driver {externals}; firmware must never drive it while the device does")
        for reason, labels in acked.items():
            r.check(True, f"{name} / contention", f"{len(labels)} GPIOs share nets with an external driver, acknowledged: {reason}")
        if not any(res.section == f"{name} / contention" and res.level == "FAIL" for res in r.results):
            r.check(True, f"{name} / contention", "no GPIO is wired to a rail or to another GPIO")

        # boot-state
        for p in self.b.ports.values():
            m = self.pins.get(p.id)
            if not m or not m.safe_level:
                continue
            level, why = self._boot_level(p.net)
            r.check(level == m.safe_level, f"{name} / boot-state", f"{p.label} must be {m.safe_level} before firmware runs: it is {level} ({why})")

        # back-power
        for scen, off, on in self.scenarios:
            problems = []
            for net in {p.net for p in self.b.ports.values() if p.net >= 0}:
                sources = self._sources_in(net, on)
                if not sources:
                    continue
                v_src, src = max(sources)
                for p, m in self._ports_on(net):
                    if m and m.domain in off and m.kind not in (NC, PASSIVE):
                        limit = 0.3 if m.v_max_off is None else m.v_max_off
                        if v_src > limit:
                            problems.append(f"{src} ({v_src} V) -> {p.label} (max {limit} V when off)")
            r.check(not problems, f"{name} / back-power", f"{scen}: no signal feeds an unpowered pin" + (f"; {problems[:4]}" if problems else ""))

        # trace-current
        worst = (INF, "")
        for i, c in enumerate(self.b.copper):
            if c.kind != "trace":
                continue
            amps = net_current.get(self.b.copper_net[i], 0.0) / 1000
            if amps <= 0:
                continue
            cap = ipc2221_external_amps(c.r * 2, copper_oz, temp_rise_c)
            if cap / amps < worst[0]:
                worst = (cap / amps, f"{c.desc}: {c.r * 2:.2f} mm carries {cap:.2f} A, needs {amps:.3f} A")
        if worst[1]:
            r.check(worst[0] >= 1.0, f"{name} / trace-current", f"tightest trace {worst[1]} (IPC-2221, {copper_oz} oz, +{temp_rise_c} °C)")

        # part-ratings (current was computed with R*(1-tol), so use the same R for power and voltage)
        worst_p, worst_v, worst_led, n_ok = (0.0, ""), (0.0, ""), (0.0, ""), 0
        for e in self.elements:
            i = element_ma.get(e.name, 0.0)
            if e.kind == "R":
                r_used = e.r * (1 - e.tol)
                p_mw = (i / 1000) ** 2 * r_used * 1000
                v = i / 1000 * r_used
                if e.power:
                    self._use(e.power, "resistor power (W)")
                    if p_mw > e.power.value * 1000 * self.derating:
                        r.check(False, f"{name} / part-ratings", f"{e.name}: {p_mw:.2f} mW, over {self.derating:.0%} of {e.power.value * 1000:.0f} mW")
                    worst_p = max(worst_p, (p_mw / (e.power.value * 1000), e.name))
                else:
                    r.warn(f"{name} / part-ratings", f"{e.name}: no power rating given ({p_mw:.2f} mW worst case)")
                if e.voltage:
                    self._use(e.voltage, "resistor voltage (V)")
                    if v > e.voltage.value * self.derating:
                        r.check(False, f"{name} / part-ratings", f"{e.name}: {v:.2f} V across, over {self.derating:.0%} of {e.voltage.value} V")
                    worst_v = max(worst_v, (v / e.voltage.value, e.name))
                n_ok += 1
            elif e.kind == "LED":
                if e.max_ma:
                    self._use(e.max_ma, "LED current (mA)")
                    if i > e.max_ma.value * self.derating:
                        r.check(False, f"{name} / part-ratings", f"{e.name}: {i:.2f} mA, over {self.derating:.0%} of {e.max_ma.value} mA")
                    worst_led = max(worst_led, (i / e.max_ma.value, f"{e.name} {i:.2f} mA"))
                else:
                    r.warn(f"{name} / part-ratings", f"{e.name}: no current rating given ({i:.2f} mA worst case)")
                n_ok += 1
        if n_ok and not any(res.section == f"{name} / part-ratings" and res.level == "FAIL" for res in r.results):
            parts = []
            if worst_p[1]:
                parts.append(f"resistor power peaks at {worst_p[0]:.0%} of rating ({worst_p[1]})")
            if worst_v[1]:
                parts.append(f"resistor voltage at {worst_v[0]:.0%} ({worst_v[1]})")
            if worst_led[1]:
                parts.append(f"LED current at {worst_led[0]:.0%} ({worst_led[1]})")
            r.check(True, f"{name} / part-ratings", f"{n_ok} parts within {self.derating:.0%} of their ratings: " + ", ".join(parts))

        # coverage: every pin that touches another pin needs a model (or belongs to a modelled resistor/LED)
        element_parts = {e.name for e in self.elements}
        unmodelled = sorted(p.label for p in self.b.ports.values()
                            if p.id not in self.pins and p.component not in element_parts and len(self.b.net_members(p.net)) >= 2)
        unknown_parts = sorted(c.name for c in self.b.components.values()
                               if c.ftype not in ("simple_resistor", "simple_led")
                               and not any(p.id in self.pins for p in self.b.ports.values() if p.component == c.name))
        msg = "every connected pin has an electrical model"
        if unmodelled or unknown_parts:
            msg = f"no electrical model for pins {unmodelled[:6]}" + (f" and parts {unknown_parts[:6]}" if unknown_parts else "")
        if (unmodelled or unknown_parts) and not self.strict:
            r.warn(f"{name} / coverage", msg)
        else:
            r.check(not (unmodelled or unknown_parts), f"{name} / coverage", msg)

        unverified = sorted(((what, rating) for rating, what in self._ratings_used.items() if not rating.source), key=lambda x: x[0])
        for what, rating in unverified:
            if rating in self.accepted:
                r.warn(f"{name} / assumptions", f"{what} is not backed by a datasheet or a measurement; accepted for now: {self.accepted[rating]}")
            elif self.strict:
                r.check(False, f"{name} / assumptions", f"{what} is not backed by a datasheet or a measurement (add a source, or accept_assumption() with a reason)")
            else:
                r.warn(f"{name} / assumptions", f"{what} is not backed by a datasheet or a measurement; verify it")
        if not unverified:
            r.check(True, f"{name} / assumptions", f"all {len(self._ratings_used)} ratings used have a source")
        if not self.strict:
            r.warn(f"{name} / strict", "strict mode is off: unverified ratings and unmodelled pins only warn")

    def _boot_level(self, net: int) -> tuple[str, str]:
        if net in self.fixed:
            v, rail = self.fixed[net]
            return ("high" if v > 0 else "low"), f"tied to {rail}"
        pulls = set()
        for step, ends in self._paths(net):
            if all(e.kind == "R" for e, _ in step) and len(ends) == 1:
                pulls.add(("high" if ends[0] > 0 else "low", step[0][0].name))
        if len({lv for lv, _ in pulls}) == 1:
            lv, via = next(iter(pulls))
            return lv, f"pulled by {via}"
        if pulls:
            return "unknown", "pulled both ways"
        states = {m.reset for _, m in self._drivers(net) if m.kind == GPIO}
        mapping = {"pulldown": "low", "low": "low", "pullup": "high", "high": "high"}
        levels = {mapping.get(s, "unknown") for s in states}
        if len(levels) == 1 and "unknown" not in levels:
            return levels.pop(), f"GPIO reset state {states}"
        return "unknown", "floating until firmware runs"

    def _sources_in(self, net: int, on: set[str]) -> list[tuple[float, str]]:
        out = []
        if net in self.fixed:
            v, rail = self.fixed[net]
            dom = next((rl.domain for rl in self.rails if rl.name == rail), "main")
            if dom in on and v > 0:
                out.append((v, rail))
        for p, m in self._ports_on(net):
            if m and m.domain in on and m.kind in (OUTPUT, BIDIR, GPIO, POWER_OUT) and m.drive_v > 0:
                out.append((m.drive_v, p.label))
        return out


def with_domain(pin: Pin, domain: str) -> Pin:
    return replace(pin, domain=domain)
