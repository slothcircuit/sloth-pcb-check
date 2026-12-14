"""Load a tscircuit circuit.json and rebuild connectivity from the copper geometry.

The source netlist says what the designer *intended*. The copper (pads, holes, vias,
trace segments) says what the factory will actually *make*. This module keeps both:

- ``Port.intended``: intended net id (from the source netlist, with module-internal
  connections such as several GND pins of a dev board merged)
- ``Port.net``: copper net id (pieces of copper that touch on a shared layer); a pin with
  no copper gets its own negative id

Loading fails on any shape or element type it cannot read, instead of skipping it.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from .geometry import Copper, circle, gap, near_pairs, pill, polygon, rect, rotated_rect

COPPER_TYPES = {"pcb_smtpad", "pcb_plated_hole", "pcb_via", "pcb_trace", "pcb_hole", "pcb_board"}
# Element types known to carry no copper and no board shape (tscircuit circuit-json)
NO_COPPER_TYPES = {"pcb_component", "pcb_port", "pcb_solder_paste", "pcb_group", "pcb_trace_hint",
                   "pcb_keepout", "pcb_breakout_point", "pcb_placement_constraint"}
NO_COPPER_PREFIXES = ("pcb_silkscreen_", "pcb_courtyard_", "pcb_fabrication_note_", "pcb_note_")


def _known(type_: str) -> bool:
    return (type_ in COPPER_TYPES or type_ in NO_COPPER_TYPES or type_.startswith(NO_COPPER_PREFIXES)
            or type_.endswith(("_warning", "_error")))


@dataclass
class Port:
    id: str  # pcb_port_id
    component: str  # e.g. "U1"
    name: str  # pin name/label, e.g. "GP0", "pin1"
    intended: str = ""
    net: int = -1
    hints: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        return f"{self.component}.{self.name}"


@dataclass
class Component:
    name: str
    ftype: str
    data: dict


@dataclass
class Board:
    name: str
    elements: list[dict]
    copper: list[Copper] = field(default_factory=list)
    ports: dict[str, Port] = field(default_factory=dict)
    components: dict[str, Component] = field(default_factory=dict)
    npth: list[tuple[float, float, float]] = field(default_factory=list)  # x, y, diameter
    outline: list[tuple[float, float]] = field(default_factory=list)
    copper_net: list[int] = field(default_factory=list)  # index in copper -> net id
    unplaced: list[Port] = field(default_factory=list)  # source ports with no pcb_port (pin not on the board)
    unsupported: list[str] = field(default_factory=list)

    # ---------- loading ----------

    @classmethod
    def load(cls, path: str | Path, name: str | None = None, ignore_types: Iterable[str] = ()) -> "Board":
        path = Path(path)
        return cls.from_elements(json.loads(path.read_text()), name or path.parent.name, ignore_types)

    @classmethod
    def from_elements(cls, elements: list[dict], name: str, ignore_types: Iterable[str] = ()) -> "Board":
        """Raises ValueError if any copper or board shape cannot be read: a check that skips
        copper it does not understand would pass a board it never looked at."""
        b = cls(name, elements)
        b._check_types(ignore_types)
        b._load_ports()
        b._load_copper()
        b._load_outline()
        if b.unsupported:
            raise ValueError(f"{name}: cannot read the whole board:\n  " + "\n  ".join(b.unsupported))
        b._build_nets()
        return b

    def of(self, type_: str) -> list[dict]:
        return [e for e in self.elements if e["type"] == type_]

    def _load_ports(self):
        comp_name = {}
        for c in self.of("source_component"):
            comp_name[c["source_component_id"]] = c["name"]
            self.components[c["name"]] = Component(c["name"], c.get("ftype", ""), c)
        source_ports = {p["source_port_id"]: p for p in self.of("source_port")}

        parent: dict[str, str] = {}

        def find(x):
            parent.setdefault(x, x)
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a, b):
            parent[find(a)] = find(b)

        for ic in self.of("source_component_internal_connection"):
            ids = ic["source_port_ids"]
            for other in ids[1:]:
                union("p:" + other, "p:" + ids[0])
        for sp in source_ports.values():
            key = sp.get("subcircuit_connectivity_map_key")
            find("p:" + sp["source_port_id"])
            if key:
                union("p:" + sp["source_port_id"], "k:" + key)

        placed = set()
        for pp in self.of("pcb_port"):
            sp = source_ports[pp["source_port_id"]]
            placed.add(sp["source_port_id"])
            port = Port(
                pp["pcb_port_id"],
                comp_name.get(sp["source_component_id"], "?"),
                sp["name"],
                intended=find("p:" + sp["source_port_id"]),
                hints=tuple(sp.get("port_hints", [])),
            )
            self.ports[port.id] = port
        for sid, sp in source_ports.items():
            if sid not in placed:
                self.unplaced.append(Port("", comp_name.get(sp["source_component_id"], "?"), sp["name"], intended=find("p:" + sid)))

    def _label(self, port_id: str | None, fallback: str) -> str:
        return self.ports[port_id].label if port_id in self.ports else fallback

    def _check_types(self, ignore: Iterable[str]):
        unknown = sorted({e["type"] for e in self.elements
                          if e["type"].startswith("pcb_") and not _known(e["type"]) and e["type"] not in ignore})
        if unknown:
            self.unsupported.append(f"element types this checker does not read: {unknown} "
                                    "(add support, or pass ignore_types=... if they carry no copper)")
        if len(self.of("pcb_board")) != 1:
            self.unsupported.append(f"{len(self.of('pcb_board'))} pcb_board elements (expected 1)")

    def _pad(self, s: dict) -> tuple[list, float, list | None] | None:
        shape, rot = s["shape"], s.get("ccw_rotation") or 0.0
        if shape in ("rect", "rotated_rect"):
            segs, poly = rotated_rect(s["x"], s["y"], s["width"], s["height"], rot)
            return segs, 0.0, poly
        if shape == "circle":
            return circle(s["x"], s["y"], 2 * s["radius"]), s["radius"], None
        if shape in ("pill", "rotated_pill"):
            segs, r = pill(s["x"], s["y"], s["width"], s["height"], rot)
            return segs, r, None
        if shape == "polygon" and len(s.get("points", [])) >= 3:
            segs, poly = polygon([(q["x"], q["y"]) for q in s["points"]])
            return segs, 0.0, poly
        return None

    def _plated(self, h: dict) -> tuple[list, float, list | None, float] | None:
        shape, x, y = h["shape"], h["x"], h["y"]
        if shape == "circle":
            return circle(x, y, h["outer_diameter"]), h["outer_diameter"] / 2, None, h["hole_diameter"]
        if shape in ("oval", "pill"):
            segs, r = pill(x, y, h["outer_width"], h["outer_height"], h.get("ccw_rotation") or 0.0)
            return segs, r, None, min(h["hole_width"], h["hole_height"])
        if shape in ("circular_hole_with_rect_pad", "pill_hole_with_rect_pad"):
            if h.get("hole_offset_x") or h.get("hole_offset_y"):
                return None
            segs, poly = rotated_rect(x, y, h["rect_pad_width"], h["rect_pad_height"], h.get("rect_ccw_rotation") or 0.0)
            drill = h["hole_diameter"] if shape.startswith("circular") else min(h["hole_width"], h["hole_height"])
            return segs, 0.0, poly, drill
        return None

    def _load_copper(self):
        for s in self.of("pcb_smtpad"):
            shape = self._pad(s)
            if shape is None or s["layer"] not in ("top", "bottom"):
                self.unsupported.append(f"pad {s.get('pcb_smtpad_id')}: shape {s['shape']} on layer {s['layer']}")
                continue
            port = s.get("pcb_port_id")
            segs, r, poly = shape
            self.copper.append(Copper("pad", (s["layer"],), segs, r, poly, port, self._label(port, "pad")))
        for h in self.of("pcb_plated_hole"):
            shape = self._plated(h)
            if shape is None:
                self.unsupported.append(f"plated hole {h.get('pcb_plated_hole_id')}: shape {h['shape']}")
                continue
            segs, r, poly, drill = shape
            port = h.get("pcb_port_id")
            self.copper.append(Copper("hole", ("top", "bottom"), segs, r, poly, port, self._label(port, "hole"),
                                      drill=drill, center=(h["x"], h["y"])))
        vias = []
        for v in self.of("pcb_via"):
            vias.append(v)
            self.copper.append(
                Copper("via", tuple(v["layers"]), circle(v["x"], v["y"], v["outer_diameter"]), v["outer_diameter"] / 2,
                       drill=v["hole_diameter"], desc="via", center=(v["x"], v["y"]))
            )
        for t in self.of("pcb_trace"):
            route, name = t["route"], t.get("connection_name", t.get("pcb_trace_id", ""))
            for p in route:
                if p["route_type"] not in ("wire", "via"):
                    self.unsupported.append(f"trace {name}: route point of type {p['route_type']}")
                elif p["route_type"] == "via" and not any(
                        math.dist((v["x"], v["y"]), (p["x"], p["y"])) < 0.01
                        and {p.get("from_layer", "top"), p.get("to_layer", "bottom")} <= set(v["layers"]) for v in vias):
                    self.unsupported.append(f"trace {name}: layer change at ({p['x']:.3f}, {p['y']:.3f}) has no pcb_via")
            for p, q in zip(route, route[1:]):
                if p["route_type"] == "wire" and q["route_type"] == "wire":
                    if p["layer"] != q["layer"]:
                        self.unsupported.append(f"trace {name}: changes layer at ({q['x']:.3f}, {q['y']:.3f}) without a via")
                        continue
                    self.copper.append(
                        Copper("trace", (p["layer"],), [((p["x"], p["y"]), (q["x"], q["y"]))], p["width"] / 2,
                               desc=f"trace {name}")
                    )
        for h in self.of("pcb_hole"):
            shape = h.get("hole_shape", "circle")
            if shape not in ("circle", "round"):
                self.unsupported.append(f"unplated hole {h.get('pcb_hole_id')}: shape {shape}")
                continue
            self.npth.append((h["x"], h["y"], h["hole_diameter"]))

    def _load_outline(self):
        board = self.of("pcb_board")[0]
        if board.get("outline"):
            self.outline = [(p["x"], p["y"]) for p in board["outline"]]
        else:
            c = board.get("center", {"x": 0, "y": 0})
            self.outline = rect(c["x"], c["y"], board["width"], board["height"])[1]

    def _build_nets(self):
        n = len(self.copper)
        parent = list(range(n))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        for i, j in near_pairs(self.copper, 1e-6):
            a, b = self.copper[i], self.copper[j]
            if set(a.layers) & set(b.layers) and gap(a, b) <= 1e-6:
                parent[find(i)] = find(j)
        self.copper_net = [find(i) for i in range(n)]
        for i, c in enumerate(self.copper):
            if c.port in self.ports:
                self.ports[c.port].net = self.copper_net[i]
        # A pin without copper is its own net (a negative id), never shared with another copper-less pin
        for k, p in enumerate(p for p in self.ports.values() if p.net < 0):
            p.net = -1 - k

    @property
    def bare(self) -> list[Port]:
        """Pins that have no copper at all (no pad, hole or trace end is tied to them)."""
        return [p for p in self.ports.values() if p.net < 0]

    # ---------- queries ----------

    @property
    def board(self) -> dict:
        return self.of("pcb_board")[0]

    def find_ports(self, label: str) -> list[Port]:
        """All ports with this label ("U1.GND" may match several pins)."""
        found = [p for p in self.ports.values() if p.label == label]
        if not found:
            raise KeyError(f"{self.name}: no pin {label}")
        return found

    def port(self, label: str) -> Port:
        found = self.find_ports(label)
        if len(found) > 1:
            raise KeyError(f"{self.name}: {label} matches {len(found)} pins; use find_ports()")
        return found[0]

    def net_members(self, net: int) -> list[Port]:
        return [p for p in self.ports.values() if p.net == net]

    def connected(self, label: str) -> set[str]:
        """Labels of every pin that shares copper with this pin (including itself)."""
        return {p.label for p in self.net_members(self.port(label).net)}

    def silkscreen_texts(self) -> list[str]:
        return [t["text"] for t in self.of("pcb_silkscreen_text")]

    def warnings(self, type_: str) -> list[str]:
        return [w.get("message", "") for w in self.of(type_)]
