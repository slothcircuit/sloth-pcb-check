"""Sanity checks on the exported fabrication zip (what actually goes to the factory)."""

from __future__ import annotations

import zipfile
from pathlib import Path

from .fab import FabRules
from .report import Report

REQUIRED = ("F_Cu.gbr", "B_Cu.gbr", "F_Mask.gbr", "B_Mask.gbr", "Edge_Cuts.gbr")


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


def check_gerber_zip(name: str, zip_path: str | Path, rules: FabRules, r: Report, assembly: bool = False):
    sec = f"{name} / gerbers"
    zip_path = Path(zip_path)
    if not r.check(zip_path.exists(), sec, f"{zip_path.name} exists"):
        return
    with zipfile.ZipFile(zip_path) as z:
        files = set(z.namelist())
    missing = [f for f in REQUIRED if f not in files]
    r.check(not missing, sec, "copper, mask and outline layers present" + (f"; missing {missing}" if missing else ""))
    if assembly:
        need = [f for f in ("bom.csv", "pick_and_place.csv") if f not in files]
        r.check(not need, sec, "assembly files present (bom.csv, pick_and_place.csv)" + (f"; missing {need}" if need else ""))
    sizes = drill_sizes(zip_path)
    r.check(bool(sizes) and min(sizes) >= rules.via_drill and max(sizes) <= rules.max_drill, sec,
            f"drill sizes {sorted(set(sizes))} within {rules.via_drill}..{rules.max_drill} mm")
