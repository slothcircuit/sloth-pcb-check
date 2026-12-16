"""Freeze what was sent to the factory: a fingerprint of copper, drills, outline and parts.

Parts mean each component's type, value and supplier part number (the BOM). Silkscreen
is not included, so text changes don't count. If the fingerprint changes,
the design no longer matches the boards that were ordered.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .board import Board
from .report import Report


def fingerprint(b: Board) -> str:
    items = []
    for c in b.copper:
        pts = tuple((round(p[0], 3), round(p[1], 3)) for s in c.segs for p in s)
        items.append(str(("cu", c.kind, c.layers, pts, round(c.r, 3), round(c.drill, 3))))
    items += [str(("npth", round(x, 3), round(y, 3), round(d, 3))) for x, y, d in b.npth]
    items.append(str(("outline", tuple((round(x, 3), round(y, 3)) for x, y in b.outline))))
    for c in b.components.values():
        d = c.data
        items.append(str(("part", c.name, c.ftype, d.get("resistance"), d.get("capacitance"), d.get("color"),
                          json.dumps(d.get("supplier_part_numbers"), sort_keys=True))))
    board = b.board
    items.append(str(("board", board.get("thickness"), board.get("num_layers"))))
    return hashlib.sha256(json.dumps(sorted(items)).encode()).hexdigest()


def check_snapshot(boards: list[Board], path: str | Path, r: Report, update: bool = False,
                   pending: dict[str, str] | None = None):
    """Compare each board with the fingerprint saved when it was ordered.

    `pending` maps a board name to the reason it was changed on purpose and is waiting for the
    next order. Such a board only warns when it differs, so the other checks stay meaningful
    instead of the whole run being red until the re-order. A pending entry that matches again
    (re-ordered and snapshot updated) or names no board also warns, so it gets removed.
    """
    path = Path(path)
    pending = dict(pending or {})
    current = {b.name: fingerprint(b) for b in boards}
    for name in sorted(set(pending) - set(current)):
        r.warn(f"{name} / snapshot", "listed as pending re-order, but there is no board with this name")
    if update:
        saved = json.loads(path.read_text()) if path.exists() else {}
        saved.update(current)
        path.write_text(json.dumps(saved, indent=2, sort_keys=True) + "\n")
        r.warn("snapshot", f"saved fingerprints of {sorted(current)} to {path.name} (do this only after placing an order)")
        return
    if not path.exists():
        r.warn("snapshot", f"{path.name} not found; run with --update-snapshot after ordering")
        return
    saved = json.loads(path.read_text())
    for name, h in current.items():
        if name not in saved:
            r.warn(f"{name} / snapshot", "no ordered snapshot for this board yet")
        elif name in pending:
            if saved[name] == h:
                r.warn(f"{name} / snapshot",
                       "listed as pending re-order, but it matches the ordered design; remove it from the pending list")
            else:
                r.warn(f"{name} / snapshot", f"differs from the ordered boards, pending re-order: {pending[name]}")
        else:
            r.check(saved[name] == h, f"{name} / snapshot",
                    "copper, drills, outline and parts match the ordered design" if saved[name] == h
                    else "design differs from the ordered boards; re-order, then run with --update-snapshot")
