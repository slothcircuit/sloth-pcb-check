"""pcbcheck: independent safety checks for tscircuit boards.

Rebuilds connectivity from the copper geometry of a circuit.json and checks it against
fab rules, the intended netlist, a DC electrical model and the snapshot of what was ordered.
"""

from .board import Board, Port
from .connectivity import check_connectivity, expect_connected
from .electrical import (
    BIDIR,
    GPIO,
    GROUND,
    INPUT,
    NC,
    OUTPUT,
    PASSIVE,
    POWER_IN,
    POWER_OUT,
    Model,
    Pin,
    Rating,
    ipc2221_external_amps,
)
from .fab import JLCPCB_2LAYER, FabRules, check_manufacturing
from .firmware import bits, c_defines, check_pin_map, python_constants
from .gerber import check_gerber_zip
from .report import Report
from .snapshot import check_snapshot, fingerprint

__version__ = "0.3.1"

__all__ = [
    "Board", "Port", "Report", "Model", "Pin", "Rating", "FabRules", "JLCPCB_2LAYER",
    "check_manufacturing", "check_connectivity", "expect_connected", "check_gerber_zip",
    "check_snapshot", "fingerprint", "ipc2221_external_amps",
    "python_constants", "c_defines", "check_pin_map", "bits",
    "POWER_OUT", "GROUND", "GPIO", "POWER_IN", "INPUT", "OUTPUT", "BIDIR", "PASSIVE", "NC",
]
