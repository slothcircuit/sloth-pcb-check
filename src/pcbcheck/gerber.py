"""Checks on the exported fabrication zip (what actually goes to the factory).

Without a board it checks that the layers are there and the drill sizes are sane. With
the board it reads the copper layers, drills and outline back and compares them, object
by object, with the circuit.json copper: every pad, via, hole and trace segment must be
in the gerber with the same shape, size and position, and the gerber must hold nothing
else. A converter bug or a stale zip then fails instead of going to the factory.
"""

from __future__ import annotations

import re
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .board import Board
from .fab import FabRules
from .geometry import Copper
from .report import Report

REQUIRED = ("F_Cu.gbr", "B_Cu.gbr", "F_Mask.gbr", "B_Mask.gbr", "Edge_Cuts.gbr")
COPPER_FILES = {"top": "F_Cu.gbr", "bottom": "B_Cu.gbr"}
TOL = 0.002  # mm; gerbers carry 6 decimals, circuit.json floats


# ---------- shapes compared on both sides ----------
# ("cap", x1, y1, x2, y2, r): a capsule (trace, round pad, via, pill). Endpoints sorted.
# ("poly", x1, y1, ..., xn, yn): a filled polygon (rect pads, regions). Points sorted.

def _cap(p, q, r) -> tuple:
    a, b = sorted([tuple(p), tuple(q)])
    return ("cap", *a, *b, r)


def _poly(points) -> tuple:
    return ("poly", *[v for pt in sorted(points) for v in pt])


def _rect(cx, cy, w, h) -> tuple:
    return _poly([(cx - w / 2, cy - h / 2), (cx + w / 2, cy - h / 2), (cx + w / 2, cy + h / 2), (cx - w / 2, cy + h / 2)])


def copper_shape(c: Copper) -> tuple:
    if c.poly:
        return _poly(c.poly)
    (p, q), = c.segs
    return _cap(p, q, c.r)


def _close(a, b) -> bool:
    return len(a) == len(b) and all(abs(x - y) <= TOL for x, y in zip(a, b))


def _same(a: tuple, b: tuple) -> bool:
    if a[0] != b[0]:
        return False
    if a[0] == "cap":  # either direction
        return abs(a[5] - b[5]) <= TOL and (_close(a[1:5], b[1:5]) or _close(a[1:5], b[3:5] + b[1:3]))
    return _close(a[1:], b[1:])


def _key(t: tuple) -> tuple:
    if t[0] == "cap":
        return ("cap", *sorted([(round(t[1], 2), round(t[2], 2)), (round(t[3], 2), round(t[4], 2))]), round(t[5], 2))
    return (t[0], *[round(v, 2) for v in t[1:]])


def _match(expected: list[tuple], got: list[tuple]) -> tuple[list[tuple], list[tuple]]:
    """Pair shapes one to one. Returns (missing from got, extra in got)."""
    key = _key
    left = Counter(key(t) for t in got)
    pool: dict[tuple, list[tuple]] = {}
    for t in got:
        pool.setdefault(key(t), []).append(t)
    missing = []
    for t in expected:
        k = key(t)
        if left[k] and any(_same(t, x) for x in pool[k]):
            x = next(x for x in pool[k] if _same(t, x))
            pool[k].remove(x)
            left[k] -= 1
        else:
            missing.append(t)
    extra = [t for ts in pool.values() for t in ts]
    # rounding can put two equal shapes on either side of a bucket edge: pair the rest by tolerance
    for t in list(missing):
        x = next((x for x in extra if _same(t, x)), None)
        if x is not None:
            missing.remove(t)
            extra.remove(x)
    return missing, extra


def _fmt(t: tuple) -> str:
    v = [f"{x:.3f}" for x in t[1:]]
    if t[0] == "cap":
        return f"round r={v[4]} ({v[0]}, {v[1]})" + ("" if t[1:3] == t[3:5] else f"-({v[2]}, {v[3]})")
    return f"polygon ({', '.join(f'({v[i]}, {v[i + 1]})' for i in range(0, min(len(v), 8), 2))}{', ...' if len(v) > 8 else ''})"


# ---------- RS-274X ----------

@dataclass
class GerberLayer:
    shapes: list[tuple] = field(default_factory=list)
    unsupported: list[str] = field(default_factory=list)


def _macro_shape(name: str, params: list[float], x: float, y: float) -> tuple | None:
    if name == "HORZPILL":  # width, height, diameter, center offset
        return _cap((x - params[3], y), (x + params[3], y), params[2] / 2)
    if name == "VERTPILL":
        return _cap((x, y - params[3]), (x, y + params[3]), params[2] / 2)
    if name == "ROTATEDPILL":  # diameter, endpoint offset x, y
        return _cap((x - params[1], y - params[2]), (x + params[1], y + params[2]), params[0] / 2)
    if name == "ROUNDRECT":  # corner radius, then the 4 corner circle centers
        rad, xs, ys = params[0], params[1:9:2], params[2:9:2]
        return _poly([(x + min(xs) - rad, y + min(ys) - rad), (x + max(xs) + rad, y + min(ys) - rad),
                      (x + max(xs) + rad, y + max(ys) + rad), (x + min(xs) - rad, y + max(ys) + rad)])
    return None


def parse_gerber(text: str) -> GerberLayer:
    """The copper of one RS-274X layer as shapes. Anything it cannot turn into a shape exactly
    (arcs, clear polarity, step-repeat, unknown apertures...) is listed in ``unsupported``."""
    out = GerberLayer()
    decimals, scale = 6, 1.0
    apertures: dict[int, tuple] = {}
    macros: set[str] = set()
    cur_ap, pos, region = None, (0.0, 0.0), None
    for block in re.findall(r"%[^%]*%|[^%*]+\*", text):
        if block.startswith("%"):
            body = block.strip("%").strip()
            if body.startswith("AM"):
                macros.add(body[2:].split("*", 1)[0])
                continue
            for cmd in filter(None, (c.strip() for c in body.split("*"))):
                if m := re.fullmatch(r"FSLAX(\d)(\d)Y(\d)(\d)", cmd):
                    decimals = int(m.group(2))
                elif cmd == "MOMM":
                    scale = 1.0
                elif cmd == "MOIN":
                    scale = 25.4
                elif m := re.fullmatch(r"ADD(\d+)([A-Za-z_][\w.]*),?(.*)", cmd):
                    params = [float(v) * scale for v in m.group(3).split("X") if v]
                    apertures[int(m.group(1))] = (m.group(2), params)
                elif cmd.startswith(("TF", "TA", "TO", "TD", "LPD")):
                    pass
                else:
                    out.unsupported.append(f"command %{cmd}%")
            continue
        cmd = block.rstrip("*").strip()
        if not cmd or cmd.startswith("G04") or cmd in ("G01", "G75", "M02"):
            continue
        if cmd == "G36":
            region = []
            continue
        if cmd == "G37":
            if region and len(region) >= 3:
                out.shapes.append(_poly(region[:-1] if region[0] == region[-1] else region))
            region = None
            continue
        if m := re.fullmatch(r"(?:G54)?D(\d+)", cmd):
            if int(m.group(1)) >= 10:
                cur_ap = int(m.group(1))
                continue
        m = re.fullmatch(r"(?:G01)?(?:X([+-]?\d+))?(?:Y([+-]?\d+))?D0?([123])", cmd)
        if not m:
            out.unsupported.append(f"statement {cmd}")
            continue
        x = int(m.group(1)) / 10**decimals * scale if m.group(1) is not None else pos[0]
        y = int(m.group(2)) / 10**decimals * scale if m.group(2) is not None else pos[1]
        op, ap = m.group(3), apertures.get(cur_ap)
        if region is not None:
            if op == "2":
                region = [(x, y)] if not region else region
                if region and region[-1] != (x, y):
                    out.unsupported.append("region with several contours")
            elif op == "1":
                region = (region or [pos]) + [(x, y)]
            pos = (x, y)
            continue
        if op == "1":
            if ap and ap[0] == "C":
                out.shapes.append(_cap(pos, (x, y), ap[1][0] / 2))
            else:
                out.unsupported.append(f"draw with aperture D{cur_ap} {ap and ap[0]}")
        elif op == "3":
            shape = None
            if ap is None:
                pass
            elif ap[0] == "C":
                shape = _cap((x, y), (x, y), ap[1][0] / 2)
            elif ap[0] == "R" and len(ap[1]) == 2:
                shape = _rect(x, y, *ap[1])
            elif ap[0] == "O" and len(ap[1]) == 2:
                w, h = ap[1]
                half = abs(w - h) / 2
                shape = _cap((x - half, y), (x + half, y), h / 2) if w >= h else _cap((x, y - half), (x, y + half), w / 2)
            elif ap[0] in macros:
                shape = _macro_shape(ap[0], ap[1], x, y)
            if shape is None:
                out.unsupported.append(f"flash with aperture D{cur_ap} {ap and ap[0]} {ap and ap[1]}")
            else:
                out.shapes.append(shape)
        pos = (x, y)
    return out


# ---------- Excellon ----------

def parse_drill(text: str) -> tuple[list[tuple[float, float, float]], list[str]]:
    """Hits (x, y, diameter) of an Excellon file with decimal coordinates."""
    tools: dict[str, float] = {}
    hits, unsupported = [], []
    scale, tool, header = 1.0, None, True
    for line in (ln.strip() for ln in text.splitlines()):
        if not line or line.startswith(";"):
            continue
        if line.startswith(("METRIC", "M71")):
            scale = 1.0
        elif line.startswith(("INCH", "M72")):
            scale = 25.4
        elif m := re.fullmatch(r"(T\d+)C([\d.]+)", line):
            tools[m.group(1)] = float(m.group(2)) * scale
        elif line in ("%", "M95"):
            header = False
        elif re.fullmatch(r"T\d+", line) and not header:
            tool = line if line != "T0" else None
        elif m := re.fullmatch(r"X([+-]?[\d.]+)Y([+-]?[\d.]+)", line):
            if "." not in m.group(1) or "." not in m.group(2):
                unsupported.append(f"drill coordinate without a decimal point: {line}")
            elif tool not in tools:
                unsupported.append(f"drill hit with no tool selected: {line}")
            else:
                hits.append((float(m.group(1)) * scale, float(m.group(2)) * scale, tools[tool]))
        elif line in ("M48", "G90", "G05", "M30", "FMAT,2") or line.startswith(("FMAT", "ICI,OFF")):
            pass
        else:
            unsupported.append(f"drill statement {line}")
    return hits, unsupported


def drill_sizes(zip_path: str | Path) -> list[float]:
    sizes = []
    with zipfile.ZipFile(zip_path) as z:
        for f in z.namelist():
            if f.lower().endswith(".drl"):
                for line in z.read(f).decode(errors="replace").splitlines():
                    if line.startswith("T") and "C" in line:
                        try:
                            sizes.append(float(line.split("C", 1)[1]))
                        except ValueError:
                            pass
    return sizes


def check_gerber_zip(name: str, zip_path: str | Path, rules: FabRules, r: Report, assembly: bool = False,
                     board: Board | None = None):
    """Pass ``board`` to compare the copper, drills and outline in the zip with the board."""
    sec = f"{name} / gerbers"
    zip_path = Path(zip_path)
    if not r.check(zip_path.exists(), sec, f"{zip_path.name} exists"):
        return
    with zipfile.ZipFile(zip_path) as z:
        files = set(z.namelist())
        if board is not None:
            _compare(board, {f: z.read(f).decode(errors="replace") for f in files}, sec, r)
    missing = [f for f in REQUIRED if f not in files]
    r.check(not missing, sec, "copper, mask and outline layers present" + (f"; missing {missing}" if missing else ""))
    if assembly:
        need = [f for f in ("bom.csv", "pick_and_place.csv") if f not in files]
        r.check(not need, sec, "assembly files present (bom.csv, pick_and_place.csv)" + (f"; missing {need}" if need else ""))
    sizes = drill_sizes(zip_path)
    r.check(bool(sizes) and min(sizes) >= rules.via_drill and max(sizes) <= rules.max_drill, sec,
            f"drill sizes {sorted(set(sizes))} within {rules.via_drill}..{rules.max_drill} mm")


def _report(r: Report, sec: str, what: str, n: int, missing: list, extra: list, unsupported: list[str]):
    ok = not (missing or extra or unsupported)
    msg = f"{what}: all {n} objects match the board one to one" if ok else f"{what}: {n - len(missing)} of {n} objects match the board"
    if missing:
        msg += f"; on the board but not in the gerber: {[_fmt(t) for t in missing[:3]]}" + (f" (+{len(missing) - 3})" if len(missing) > 3 else "")
    if extra:
        msg += f"; in the gerber but not on the board: {[_fmt(t) for t in extra[:3]]}" + (f" (+{len(extra) - 3})" if len(extra) > 3 else "")
    if unsupported:
        msg += f"; could not read {unsupported[:3]}"
    r.check(ok, sec, msg)


def _compare(b: Board, files: dict[str, str], sec: str, r: Report):
    for layer, fname in COPPER_FILES.items():
        if fname not in files:
            continue
        g = parse_gerber(files[fname])
        expected = [copper_shape(c) for c in b.copper if layer in c.layers]
        missing, extra = _match(expected, g.shapes)
        _report(r, sec, f"{fname} copper", len(expected), missing, extra, g.unsupported)

    plated = [(c.center[0], c.center[1], c.drill) for c in b.copper if c.kind in ("via", "hole")]
    want = {"plated": plated, "unplated": list(b.npth)}
    got: dict[str, list] = {"plated": [], "unplated": []}
    unsupported = []
    for f, text in files.items():
        if f.lower().endswith(".drl"):
            hits, bad = parse_drill(text)
            kind = "unplated" if re.search(r"NonPlated|NPTH", text) or "npth" in f.lower() else "plated"
            got[kind] += hits
            unsupported += bad
    for kind in ("plated", "unplated"):
        missing, extra = _match([("cap", x, y, x, y, d) for x, y, d in want[kind]], [("cap", x, y, x, y, d) for x, y, d in got[kind]])
        _report(r, sec, f"{kind} drills", len(want[kind]), missing, extra, unsupported if kind == "plated" else [])

    if "Edge_Cuts.gbr" in files:
        g = parse_gerber(files["Edge_Cuts.gbr"])
        n = len(b.outline)
        edges = [_cap(b.outline[i], b.outline[(i + 1) % n], 0.0) for i in range(n)]
        drawn = [t[:5] + (0.0,) for t in g.shapes if t[0] == "cap" and t[1:3] != t[3:5]]
        others = [t for t in g.shapes if t[0] != "cap"]
        missing, extra = _match(edges, drawn)
        _report(r, sec, "Edge_Cuts outline", n, missing, extra + others, g.unsupported)
