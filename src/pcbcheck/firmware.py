"""Firmware <-> board consistency: read pin numbers from firmware sources and compare
them with the copper.

The board is the truth for what is wired; the firmware is the truth for what is driven.
A mismatch means firmware drives the wrong pin, which can short an output or never
reach the part it was meant for.
"""

from __future__ import annotations

import re
import runpy
import sys
import types
from collections.abc import Iterable
from pathlib import Path

from .board import Board
from .report import Report


def python_constants(path: str | Path, stub_modules: Iterable[str] = ("machine", "micropython", "rp2")) -> dict:
    """Run a MicroPython/CPython module's top level with hardware modules stubbed out and
    return its globals. Only use it on modules whose top level just defines constants."""

    class _Stub(types.ModuleType):
        def __getattr__(self, name):
            return _Anything()

    class _Anything:
        def __call__(self, *a, **k):
            return _Anything()

        def __getattr__(self, name):
            return _Anything()

        def __getitem__(self, key):
            return 0

        def __setitem__(self, key, value):
            pass

    saved = {m: sys.modules.get(m) for m in stub_modules}
    try:
        for m in stub_modules:
            sys.modules[m] = _Stub(m)
        return runpy.run_path(str(path), run_name="pcbcheck_firmware")
    finally:
        for m, mod in saved.items():
            if mod is None:
                sys.modules.pop(m, None)
            else:
                sys.modules[m] = mod


_DEFINE = re.compile(r"^\s*#\s*define\s+([A-Za-z_]\w*)\s+\(?\s*(0x[0-9a-fA-F]+|\d+)u?\s*\)?\s*(?://.*|/\*.*)?$")


def c_defines(path: str | Path) -> dict[str, int]:
    """Integer ``#define NAME value`` lines of a C header (e.g. a pins.h)."""
    out = {}
    for line in Path(path).read_text().splitlines():
        m = _DEFINE.match(line)
        if m:
            out[m.group(1)] = int(m.group(2), 0)
    return out


def bits(mask: int) -> list[int]:
    return [i for i in range(64) if mask >> i & 1]


def check_pin_map(b: Board, r: Report, wiring: dict[str, str], section: str = "", source: str = "firmware"):
    """``wiring`` maps a connector/part pin label to the MCU pin label the firmware uses for it,
    e.g. {"J1.S4": "U1.GP27"}. Each pair must share copper."""
    sec = section or f"{b.name} / firmware"
    bad = []
    for pin, mcu in wiring.items():
        if mcu not in b.connected(pin):
            bad.append(f"{pin} -> {mcu} (board: {sorted(x for x in b.connected(pin) if x != pin)[:4]})")
    r.check(not bad, sec, f"{len(wiring)} pins in {source} match the copper" + (f"; mismatched: {bad[:4]}" if bad else ""))
