"""Ratings of common parts. Each value says where it came from; values without a source
are reported as assumptions so they get verified before they are trusted."""

from __future__ import annotations

from .electrical import GPIO, Pin, Rating

RP2350_DATASHEET = "https://datasheets.raspberrypi.com/rp2350/rp2350-datasheet.pdf"

# RP2350 bank-0 GPIO at IOVDD = 3.3 V.
# Fault-tolerant pins: -0.5..5.5 V while IOVDD = 3.3 V, 3.63 V while IOVDD = 0 V (absolute maximum ratings).
# ADC-capable pins (GPIO40-47 on RP2350B, GPIO26-29 on RP2350A) are NOT 5 V tolerant: use RP2350_ADC_GPIO.
# Default pad drive strength is 4 mA; pads come out of reset with the pull-down enabled.
RP2350_GPIO = Pin(
    GPIO,
    v_min=-0.5,
    v_max=5.5,
    v_max_off=3.63,
    drive_v=3.3,
    max_ma=Rating(4.0, RP2350_DATASHEET, "RP2350 GPIO default drive strength (mA)"),
    reset="pulldown",
)
RP2350_ADC_GPIO = Pin(
    GPIO,
    v_min=-0.5,
    v_max=3.63,
    v_max_off=3.63,
    drive_v=3.3,
    max_ma=Rating(4.0, RP2350_DATASHEET, "RP2350 GPIO default drive strength (mA)"),
    reset="pulldown",
)
# Sum of all current sourced by GPIOs (IIOVDD_MAX) and sunk by GPIOs (IIOVSS_MAX): 100 mA each,
# datasheet section 14.9 (IO electrical characteristics). QSPI pins have their own 20 mA.
RP2350_IOVDD_TOTAL = Rating(100.0, RP2350_DATASHEET + " (14.9, IIOVDD_MAX / IIOVSS_MAX)", "RP2350 total GPIO current (mA)")
# Internal pull resistors at IOVDD = 3.3 V (same table): pull-up 32-86 kΩ, pull-down 36-113 kΩ.
RP2350_PULL_UP_KOHM = (32.0, 86.0)
RP2350_PULL_DOWN_KOHM = (36.0, 113.0)

# UNI-ROYAL 0603WAF series (JLCPCB basic parts, e.g. C21190 = 1 kΩ): ±1 %, 1/10 W, 75 V.
UNIROYAL_0603WAF = {
    "tolerance": 0.01,
    "power": Rating(0.1, "https://www.lcsc.com/product-detail/C21190.html", "0603WAF power (W)"),
    "voltage": Rating(75.0, "https://www.lcsc.com/product-detail/C21190.html", "0603WAF voltage (V)"),
}

# Hubei KENTO KT-0603R red LED (JLCPCB C2286): Vf 1.8-2.4 V at 20 mA, 25 mA continuous.
# At a few mA the forward voltage is lower, so 1.6 V is used as the worst-case minimum.
KENTO_KT0603R = {
    "vf_min": 1.6,
    "vf_max": 2.4,
    "max_ma": Rating(25.0, "https://www.lcsc.com/product-detail/C2286.html", "KT-0603R continuous current (mA)"),
}
