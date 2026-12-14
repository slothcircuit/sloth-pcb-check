"""Manufacturing rules (DFM): widths, gaps, drills and edge clearances from the copper geometry."""

from __future__ import annotations

import math
from dataclasses import dataclass

from .board import Board
from .geometry import Copper, gap, near_pairs, point_in_polygon
from .report import Report


@dataclass(frozen=True)
class FabRules:
    name: str
    trace_width: float
    clearance: float
    via_drill: float
    via_diameter: float
    pth_annular_ring: float
    via_hole_gap: float
    hole_gap: float
    copper_to_edge: float
    copper_to_npth: float
    max_drill: float
    source: str = ""


# https://jlcpcb.com/capabilities/pcb-capabilities (checked 2026-12-13), 1-2 layer, 1 oz copper.
# Vias use the standard-process minimums, not the absolute ones (0.15 / 0.25 mm): JLCPCB's review
# (2026-12) asks for a 0.3 mm drill / 0.4 mm pad on a conventional 2-layer board, and charges for a
# mandatory 4-wire Kelvin test below 0.2 / 0.45 mm. 0.3 / 0.45 mm meets both.
JLCPCB_2LAYER = FabRules(
    name="JLCPCB 2-layer",
    trace_width=0.10,
    clearance=0.10,
    via_drill=0.30,
    via_diameter=0.45,
    pth_annular_ring=0.18,
    via_hole_gap=0.20,
    hole_gap=0.45,
    copper_to_edge=0.20,
    copper_to_npth=0.20,
    max_drill=6.3,
    source="https://jlcpcb.com/capabilities/pcb-capabilities",
)


def check_manufacturing(b: Board, rules: FabRules, r: Report, clearance_warn: float | None = 0.15):
    """Check the board against a fab's minimums. ``clearance_warn`` flags gaps that pass but have little margin."""
    sec = f"{b.name} / fab ({rules.name})"
    traces = [c for c in b.copper if c.kind == "trace"]
    vias = [c for c in b.copper if c.kind == "via"]
    holes = [c for c in b.copper if c.kind == "hole"]

    if traces:
        w = min(c.r * 2 for c in traces)
        r.check(w >= rules.trace_width, sec, f"narrowest trace {w:.3f} mm (min {rules.trace_width})")
    if vias:
        d = min(v.drill for v in vias)
        r.check(d >= rules.via_drill, sec, f"smallest via drill {d:.3f} mm (min {rules.via_drill})")
        d = min(v.r * 2 for v in vias)
        r.check(d >= rules.via_diameter, sec, f"smallest via diameter {d:.3f} mm (min {rules.via_diameter})")
    if holes:
        rings = []
        for h in holes:
            if h.poly:
                xs, ys = [p[0] for p in h.poly], [p[1] for p in h.poly]
                size = min(max(xs) - min(xs), max(ys) - min(ys))
            else:
                size = h.r * 2
            rings.append(((size - h.drill) / 2, h.desc))
        ring, desc = min(rings)
        r.check(ring >= rules.pth_annular_ring, sec, f"smallest plated-hole annular ring {ring:.3f} mm at {desc} (min {rules.pth_annular_ring})")
    drills = [c.drill for c in vias + holes] + [d for _, _, d in b.npth]
    if drills:
        r.check(max(drills) <= rules.max_drill, sec, f"largest drill {max(drills):.2f} mm (max {rules.max_drill})")

    # copper-to-copper between different copper nets (only shapes closer than ``reach`` can matter)
    reach = max(rules.clearance, clearance_warn or 0.0) + 0.5
    worst, where = math.inf, ""
    for i, j in near_pairs(b.copper, reach):
        a, c = b.copper[i], b.copper[j]
        if b.copper_net[i] == b.copper_net[j] or not (set(a.layers) & set(c.layers)):
            continue
        g = gap(a, c)
        if g < worst:
            worst, where = g, f"{a.desc} / {c.desc}"
    if worst <= reach:
        r.check(worst >= rules.clearance, sec, f"smallest copper gap between different nets {worst:.3f} mm at {where} (min {rules.clearance})")
        if clearance_warn is not None and rules.clearance <= worst < clearance_warn:
            r.warn(sec, f"copper gap {worst:.3f} mm passes but is below {clearance_warn} mm; widen it on the next revision")
    elif len(set(b.copper_net)) > 1:
        r.check(True, sec, f"no copper of different nets within {reach:.2f} mm of each other")

    # drill-to-drill
    centers = [(c.center, c.drill, c.kind) for c in vias + holes] + [((x, y), d, "npth") for x, y, d in b.npth]
    via_gap, hole_gap = math.inf, math.inf
    for i in range(len(centers)):
        for j in range(i + 1, len(centers)):
            (p, dp, kp), (q, dq, kq) = centers[i], centers[j]
            g = math.dist(p, q) - dp / 2 - dq / 2
            if kp == kq == "via":
                via_gap = min(via_gap, g)
            else:
                hole_gap = min(hole_gap, g)
    if via_gap < math.inf:
        r.check(via_gap >= rules.via_hole_gap, sec, f"smallest via-to-via drill gap {via_gap:.3f} mm (min {rules.via_hole_gap})")
    if hole_gap < math.inf:
        r.check(hole_gap >= rules.hole_gap, sec, f"smallest hole-to-hole drill gap {hole_gap:.3f} mm (min {rules.hole_gap})")

    # copper around unplated holes
    for x, y, d in b.npth:
        hole = Copper("npth", ("top", "bottom"), [((x, y), (x, y))], d / 2)
        g = min((gap(hole, c) for c in b.copper), default=math.inf)
        r.check(g >= rules.copper_to_npth, sec, f"unplated hole at ({x:.2f}, {y:.2f}): copper gap {g:.3f} mm (min {rules.copper_to_npth})")

    # outline
    edge = Copper("edge", ("top", "bottom"), [(b.outline[i], b.outline[(i + 1) % len(b.outline)]) for i in range(len(b.outline))], 0.0)
    outside = [c.desc for c in b.copper if not all(point_in_polygon(p, b.outline) for s in c.segs for p in s)]
    r.check(not outside, sec, "all copper is inside the board outline" + (f" (outside: {outside[:3]})" if outside else ""))
    if b.copper:
        g = min(gap(edge, c) for c in b.copper)
        r.check(g >= rules.copper_to_edge, sec, f"smallest copper-to-edge distance {g:.3f} mm (min {rules.copper_to_edge})")
