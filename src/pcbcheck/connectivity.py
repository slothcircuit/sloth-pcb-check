"""Shorts and opens: compare copper connectivity with the intended netlist."""

from __future__ import annotations

from collections.abc import Callable

from .board import Board, Port
from .report import Report


def check_connectivity(b: Board, r: Report, spare: Callable[[Port], bool] = lambda p: False):
    """FAIL on shorts (one copper net holds pins of several intended nets) and opens
    (one intended net split over several copper nets).

    ``spare(port)`` marks pins that are allowed to stay unconnected even though the
    source says they belong to a net, e.g. the extra GND pins of a dev board that are
    already connected to each other inside the module.
    """
    sec = f"{b.name} / connectivity"
    by_copper: dict[int, set[str]] = {}
    by_intended: dict[str, set[int]] = {}
    for p in b.ports.values():
        by_copper.setdefault(p.net, set()).add(p.intended)
        by_intended.setdefault(p.intended, set()).add(p.net)

    # Pins the source wants connected but that have no copper, or no place on the board at all
    members = {k: len(v) for k, v in by_intended.items()}
    for p in b.unplaced:
        members[p.intended] = members.get(p.intended, 0) + 1
    bare = sorted(p.label for p in b.bare if members[p.intended] > 1 and not spare(p))
    r.check(not bare, sec, "every pin in a net has copper" + (f"; no pad or trace: {bare[:6]}" if bare else ""))
    unplaced = sorted(p.label for p in b.unplaced if members[p.intended] > 1 and not spare(p))
    r.check(not unplaced, sec, "every pin in a net is placed on the board" + (f"; missing: {unplaced[:6]}" if unplaced else ""))

    shorts = [sorted(q.label for q in b.net_members(net)) for net, nets in by_copper.items() if len(nets) > 1]
    r.check(not shorts, sec, "no shorts between different nets" + (f"; shorted: {[s[:8] for s in shorts[:3]]}" if shorts else ""))

    opens = []
    for nets in by_intended.values():
        if len(nets) < 2:
            continue
        groups = [b.net_members(n) for n in nets]
        real = [g for g in groups if len(g) > 1 or not spare(g[0])]
        if len(real) > 1:
            opens.append([sorted(p.label for p in g)[:6] for g in real])
    r.check(not opens, sec, "no opens: every intended net is one piece of copper" + (f"; split: {opens[:3]}" if opens else ""))


def expect_connected(b: Board, r: Report, label: str, exactly: set[str], section: str = "", why: str = ""):
    """Assert the exact set of pins that share copper with ``label``."""
    got = b.connected(label)
    msg = f"{label} connects to exactly {sorted(exactly)[:8]}" + (f" ({why})" if why else "")
    if got != exactly:
        msg += f"; got {sorted(got)[:8]}"
    r.check(got == exactly, section or f"{b.name} / netlist", msg)
