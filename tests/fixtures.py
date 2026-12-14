"""Build small synthetic circuit.json boards for the tests (no tscircuit needed)."""

from __future__ import annotations

from pcbcheck import Board


class Builder:
    def __init__(self, width=40.0, height=30.0, outline=None):
        self.els: list[dict] = [{
            "type": "pcb_board", "pcb_board_id": "b0", "center": {"x": 0, "y": 0},
            "width": width, "height": height, "thickness": 1.6, "num_layers": 2,
            **({"outline": [{"x": x, "y": y} for x, y in outline]} if outline else {}),
        }]
        self.n = 0
        self.ports: dict[str, str] = {}  # label -> pcb_port_id
        self.net_of: dict[str, str] = {}

    def _id(self, prefix):
        self.n += 1
        return f"{prefix}_{self.n}"

    def component(self, name, pins, ftype="simple_chip", **data):
        """pins: {pin name: (x, y)}; every pin gets a 1 x 1 mm top pad."""
        cid = self._id("sc")
        self.els.append({"type": "source_component", "source_component_id": cid, "name": name, "ftype": ftype, **data})
        for pname, (x, y) in pins.items():
            sid, pid = self._id("sp"), self._id("pp")
            self.els.append({"type": "source_port", "source_port_id": sid, "source_component_id": cid, "name": pname, "port_hints": [pname]})
            self.els.append({"type": "pcb_port", "pcb_port_id": pid, "source_port_id": sid, "x": x, "y": y})
            self.els.append({"type": "pcb_smtpad", "pcb_smtpad_id": self._id("pad"), "pcb_port_id": pid, "layer": "top",
                             "shape": "rect", "width": 1.0, "height": 1.0, "x": x, "y": y})
            self.ports[f"{name}.{pname}"] = sid
        return self

    def resistor(self, name, ohms, a, b):
        return self.component(name, {"pin1": a, "pin2": b}, "simple_resistor", resistance=ohms)

    def led(self, name, anode, cathode):
        return self.component(name, {"pin1": anode, "pin2": cathode}, "simple_led")

    def net(self, name, *labels):
        """Intended connection (what the designer asked for)."""
        for label in labels:
            for e in self.els:
                if e["type"] == "source_port" and e["source_port_id"] == self.ports[label]:
                    e["subcircuit_connectivity_map_key"] = name
        return self

    def trace(self, *points, width=0.25, layer="top"):
        self.els.append({"type": "pcb_trace", "pcb_trace_id": self._id("t"), "route": [
            {"route_type": "wire", "x": x, "y": y, "width": width, "layer": layer} for x, y in points]})
        return self

    def via(self, x, y, drill=0.3, diameter=0.6):
        self.els.append({"type": "pcb_via", "pcb_via_id": self._id("v"), "x": x, "y": y,
                         "hole_diameter": drill, "outer_diameter": diameter, "layers": ["top", "bottom"]})
        return self

    def build(self, name="test") -> Board:
        return Board.from_elements(self.els, name)
