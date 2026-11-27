"""Printer models. Only profiles marked ``tested`` have been verified on real hardware.

Build volumes are the manufacturer's nominal values. If your printer differs, use the
"custom" profile and set ``bed_size_mm`` in the configuration file.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Profile:
    key: str
    name: str
    bed_mm: tuple[float, float, float]  # x, y, z
    firmware: str = "chitu"  # expected board firmware
    tested: bool = False
    notes: str = ""


PROFILES: dict[str, Profile] = {
    p.key: p
    for p in (
        Profile(
            "x5sa-400",
            "Tronxy X5SA-400 / X5SA Pro 400",
            (400, 400, 400),
            tested=True,
            notes="Chitu board, firmware 'CBD make it' 2019-11-21",
        ),
        Profile("x5sa", "Tronxy X5SA / X5SA Pro (330)", (330, 330, 400)),
        Profile("x5sa-500", "Tronxy X5SA-500 / X5SA Pro 500", (500, 500, 600)),
        Profile("xy-2-pro", "Tronxy XY-2 Pro", (255, 255, 260)),
        Profile("custom", "Custom", (200, 200, 200), notes="set bed_size_mm in the configuration file"),
    )
}

DEFAULT_PROFILE = "x5sa-400"


def get(key: str) -> Profile:
    return PROFILES[key]
