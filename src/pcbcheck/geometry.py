"""2D geometry for copper shapes.

Every copper shape is a set of line segments inflated by a radius (a "capsule"),
optionally with a filled polygon (rectangular pads). Circles are zero-length segments.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

Point = tuple[float, float]
Segment = tuple[Point, Point]


@dataclass
class Copper:
    kind: str  # "pad" | "hole" | "via" | "trace"
    layers: tuple[str, ...]
    segs: list[Segment]
    r: float
    poly: list[Point] | None = None
    port: str | None = None  # pcb_port_id, if this copper belongs to a component pin
    desc: str = ""
    drill: float = 0.0
    center: Point | None = None


def point_segment_distance(p: Point, s: Point, e: Point) -> float:
    sx, sy = e[0] - s[0], e[1] - s[1]
    length2 = sx * sx + sy * sy
    t = 0.0 if length2 == 0 else max(0.0, min(1.0, ((p[0] - s[0]) * sx + (p[1] - s[1]) * sy) / length2))
    return math.hypot(p[0] - s[0] - t * sx, p[1] - s[1] - t * sy)


def segment_distance(a: Point, b: Point, c: Point, d: Point) -> float:
    def cross(o, p, q):
        return (p[0] - o[0]) * (q[1] - o[1]) - (p[1] - o[1]) * (q[0] - o[0])

    d1, d2, d3, d4 = cross(c, d, a), cross(c, d, b), cross(a, b, c), cross(a, b, d)
    if d1 * d2 < 0 and d3 * d4 < 0:
        return 0.0
    return min(
        point_segment_distance(a, c, d),
        point_segment_distance(b, c, d),
        point_segment_distance(c, a, b),
        point_segment_distance(d, a, b),
    )


def point_in_polygon(p: Point, poly: list[Point]) -> bool:
    x, y = p
    inside = False
    for i in range(len(poly)):
        (x1, y1), (x2, y2) = poly[i], poly[(i + 1) % len(poly)]
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def gap(a: Copper, b: Copper) -> float:
    """Edge-to-edge distance between two shapes. <= 0 means they touch or overlap."""
    for x, y in ((a, b), (b, a)):
        if x.poly and any(point_in_polygon(p, x.poly) for s in y.segs for p in s):
            return -1.0
    core = min(segment_distance(p, q, s, t) for p, q in a.segs for s, t in b.segs)
    return core - a.r - b.r


def rect(cx: float, cy: float, w: float, h: float) -> tuple[list[Segment], list[Point]]:
    pts = [(cx - w / 2, cy - h / 2), (cx + w / 2, cy - h / 2), (cx + w / 2, cy + h / 2), (cx - w / 2, cy + h / 2)]
    return [(pts[i], pts[(i + 1) % 4]) for i in range(4)], pts


def circle(cx: float, cy: float, diameter: float) -> list[Segment]:
    return [((cx, cy), (cx, cy))]
