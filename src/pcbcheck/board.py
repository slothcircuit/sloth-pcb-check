"""Load a tscircuit circuit.json and rebuild connectivity from the copper geometry.

The source netlist says what the designer *intended*. The copper (pads, holes, vias,
trace segments) says what the factory will actually *make*. This module keeps both:

- ``Port.intended``: intended net id (from the source netlist, with module-internal
  connections such as several GND pins of a dev board merged)
- ``Port.net``: copper net id (pieces of copper that touch on a shared layer)
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .geometry import Copper, circle, gap, rect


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

    # ---------- loading ----------

    @classmethod
    def load(cls, path: str | Path, name: str | None = None) -> "Board":
        path = Path(path)
        return cls.from_elements(json.loads(path.read_text()), name or path.parent.name)

    @classmethod
    def from_elements(cls, elements: list[dict], name: str) -> "Board":
        b = cls(name, elements)
        b._load_ports()
        b._load_copper()
        b._load_outline()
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

        for pp in self.of("pcb_port"):
            sp = source_ports[pp["source_port_id"]]
            port = Port(
                pp["pcb_port_id"],
                comp_name.get(sp["source_component_id"], "?"),
                sp["name"],
                intended=find("p:" + sp["source_port_id"]),
                hints=tuple(sp.get("port_hints", [])),
            )
            self.ports[port.id] = port

    def _label(self, port_id: str | None, fallback: str) -> str:
        return self.ports[port_id].label if port_id in self.ports else fallback

    def _load_copper(self):
        for s in self.of("pcb_smtpad"):
            if s["shape"] != "rect" or s.get("ccw_rotation"):
                raise ValueError(f"{self.name}: unsupported pad shape {s['shape']} (rotation {s.get('ccw_rotation')})")
            segs, poly = rect(s["x"], s["y"], s["width"], s["height"])
            port = s.get("pcb_port_id")
            self.copper.append(Copper("pad", (s["layer"],), segs, 0.0, poly, port, self._label(port, "pad")))
        for h in self.of("pcb_plated_hole"):
            port = h.get("pcb_port_id")
            if h["shape"] == "circle":
                c = Copper("hole", ("top", "bottom"), circle(h["x"], h["y"], h["outer_diameter"]), h["outer_diameter"] / 2)
            elif h["shape"] == "circular_hole_with_rect_pad":
                segs, poly = rect(h["x"], h["y"], h["rect_pad_width"], h["rect_pad_height"])
                c = Copper("hole", ("top", "bottom"), segs, 0.0, poly)
            else:
                raise ValueError(f"{self.name}: unsupported plated hole shape {h['shape']}")
            c.port, c.drill, c.center, c.desc = port, h["hole_diameter"], (h["x"], h["y"]), self._label(port, "hole")
            self.copper.append(c)
        for v in self.of("pcb_via"):
            self.copper.append(
                Copper("via", tuple(v["layers"]), circle(v["x"], v["y"], v["outer_diameter"]), v["outer_diameter"] / 2,
                       drill=v["hole_diameter"], desc="via", center=(v["x"], v["y"]))
            )
        for t in self.of("pcb_trace"):
            route = t["route"]
            for p, q in zip(route, route[1:]):
                if p["route_type"] == "wire" and q["route_type"] == "wire" and p["layer"] == q["layer"]:
                    self.copper.append(
                        Copper("trace", (p["layer"],), [((p["x"], p["y"]), (q["x"], q["y"]))], p["width"] / 2,
                               desc=f"trace {t.get('connection_name', t.get('pcb_trace_id', ''))}")
                    )
        for h in self.of("pcb_hole"):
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

        for i in range(n):
            for j in range(i + 1, n):
                a, b = self.copper[i], self.copper[j]
                if set(a.layers) & set(b.layers) and gap(a, b) <= 1e-6:
                    parent[find(i)] = find(j)
        self.copper_net = [find(i) for i in range(n)]
        for i, c in enumerate(self.copper):
            if c.port in self.ports:
                self.ports[c.port].net = self.copper_net[i]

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
