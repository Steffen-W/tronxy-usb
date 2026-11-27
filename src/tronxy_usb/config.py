"""Settings - the only place with default values.

The user's ``config.json`` (in the platform's config directory) contains only the
values that differ from these defaults. It is validated on load and never rewritten
automatically, except to store choices made in the GUI (e.g. the printer model).
"""

import contextlib
import json
import math
import sys
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, TypeGuard, cast

import platformdirs

from . import profiles
from .i18n import LANGUAGES, _, set_language

APP = "tronxy-usb"
# appauthor=False: no extra vendor folder on Windows (%LOCALAPPDATA%\tronxy-usb)
CONFIG_DIR = platformdirs.user_config_path(APP, appauthor=False)
CFG_PATH = CONFIG_DIR / "config.json"
STATE_PATH = platformdirs.user_state_path(APP, appauthor=False) / "state.json"  # last folder etc.
LOG_DIR = platformdirs.user_log_path(APP, appauthor=False)  # diagnostic serial logs

# Files used before this was a package (working directory) - imported once
LEGACY_CFG = "tronxy_gui.json"
LEGACY_STATE = ".tronxy_gui_state.json"


@dataclass
class Config:
    # Printer
    profile: str = profiles.DEFAULT_PROFILE
    bed_size_mm: dict[str, float] = field(default_factory=dict)  # optional override of the profile, e.g. {"z": 380}
    language: str = "auto"  # "auto" | "en" | "de"

    # Connection
    port: str = "auto"  # "auto" = prefer CH340 (VID 1a86)
    baudrate: int = 115200
    allow_untested_firmware: bool = False  # allow printing on non-Chitu firmware (protocol not verified)

    # Manual control
    feedrate_mm_min: dict[str, float] = field(default_factory=lambda: {"xy": 3000, "z": 600, "e": 300})
    jog_steps_mm: list[float] = field(default_factory=lambda: [0.1, 1, 10, 50])
    extrude_mm: float = 5.0
    min_extrude_temp: int = 170
    presets: dict[str, dict[str, int]] = field(
        default_factory=lambda: {
            "PLA": {"nozzle": 200, "bed": 60},
            "PETG": {"nozzle": 235, "bed": 75},
            "ABS": {"nozzle": 240, "bed": 100},
        }
    )

    # Protocol (tuned for the Chitu firmware, see docs/chitu-protocol.md)
    poll_interval_s: float = 2.0  # temperature query while idle
    poll_interval_printing_s: float = 5.0  # temperature query while printing
    manual_ok_timeout_s: float = 2.5  # silence until a manual command is repeated
    # missing ack of a print line -> first M27 query. Measured on a long print: median ack 22 ms,
    # 96 % within 0.5 s; slower acks still arrive (full buffer), only 15 of 9000 were really lost.
    print_ok_timeout_s: float = 0.5
    probe_repeat_s: float = 0.4  # interval of further queries
    long_cmd_timeout_s: float = 5.0  # G28/M109/M190 ...: wait this long before querying
    reconnect_timeout_s: float = 300.0  # keep trying to reconnect after a USB drop-out
    # complete silence this long = link problem (only a message; pausing follows auto_resume_window_s).
    # Measured: with a full buffer during a long move Chitu stays silent for > 3 s.
    stall_after_s: float = 10.0
    auto_resume_window_s: float = 120.0  # link back within this time -> resume automatically
    raw_log: bool = False  # always write a diagnostic serial log (also switchable in the GUI)

    # Printing
    pause_lift_z_mm: float = 5.0
    # After a stop. The heaters are switched off first by the stop itself (M104 S0, M140 S0, checked with M105).
    # {z+N}: current height + N, dropped if the height is unknown.
    # Chitu rejects axis letters without value ("M84 X Y E", "G28 X") -> use "M84" / "G28 X0".
    stop_gcode: list[str] = field(default_factory=lambda: ["M107", "G90", "G1 Z{z+10} F600", "M84"])
    inhibit_sleep_while_printing: bool = True

    @property
    def bed(self) -> dict[str, float]:
        """Build volume in mm: profile values, overridden by bed_size_mm."""
        x, y, z = profiles.get(self.profile).bed_mm
        return {"x": x, "y": y, "z": z, **self.bed_size_mm}


class ConfigError(ValueError):
    pass


def _num(v: object) -> TypeGuard[float]:
    """Finite number (no bool, NaN or infinity)."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _valid_preset(preset: object) -> bool:
    if not isinstance(preset, dict):
        return False
    nozzle, bed = preset.get("nozzle"), preset.get("bed")
    if not isinstance(nozzle, int) or not isinstance(bed, int) or isinstance(nozzle, bool) or isinstance(bed, bool):
        return False
    return 0 <= nozzle <= 280 and 0 <= bed <= 120


def check(cfg: Config) -> list[str]:
    """Validate types and values the way the consumers need them. Returns error messages."""
    err: list[str] = []
    defaults = Config()
    for f in fields(Config):
        v, d = getattr(cfg, f.name), getattr(defaults, f.name)
        if isinstance(d, bool):
            ok, want = isinstance(v, bool), _("true/false")
        elif isinstance(d, int):
            ok, want = isinstance(v, int) and not isinstance(v, bool), _("whole number")
        elif isinstance(d, float):
            ok, want = _num(v), _("finite number")
        else:
            ok, want = isinstance(v, type(d)), type(d).__name__
        if not ok:
            err.append(_("{key}: expected {want}, found {value}").format(key=f.name, want=want, value=repr(v)))
    if err:
        return err
    if cfg.profile not in profiles.PROFILES:
        err.append(
            _("profile: unknown printer model {value} (known: {known})").format(
                value=repr(cfg.profile), known=", ".join(profiles.PROFILES)
            )
        )
    if cfg.language not in LANGUAGES:
        err.append(_("language: expected one of {known}").format(known=", ".join(LANGUAGES)))
    for k, size in cfg.bed_size_mm.items():
        if k not in ("x", "y", "z") or not _num(size) or size <= 0:
            err.append(_("bed_size_mm.{axis}: positive number expected for x, y or z").format(axis=k))
    for a in ("xy", "z", "e"):
        feed = cfg.feedrate_mm_min.get(a)
        if not _num(feed) or feed <= 0:
            err.append(
                _("feedrate_mm_min.{axis}: positive number expected, found {value}").format(axis=a, value=repr(feed))
            )
    for name, preset in cfg.presets.items():  # GUI spin boxes: whole numbers, nozzle 0-280, bed 0-120
        if not _valid_preset(preset):
            err.append(_("presets.{name}: expected whole numbers nozzle 0-280 and bed 0-120").format(name=name))
    if not cfg.jog_steps_mm or not all(_num(s) and s > 0 for s in cfg.jog_steps_mm):
        err.append(_("jog_steps_mm: list of positive numbers expected"))
    if not 0 <= cfg.min_extrude_temp <= 300:
        err.append(_("min_extrude_temp: 0-300 expected"))
    if not all(isinstance(c, str) for c in cfg.stop_gcode):
        err.append(_("stop_gcode: list of texts expected"))
    for name in (
        "poll_interval_s",
        "poll_interval_printing_s",
        "manual_ok_timeout_s",
        "print_ok_timeout_s",
        "probe_repeat_s",
        "long_cmd_timeout_s",
        "reconnect_timeout_s",
        "stall_after_s",
        "baudrate",
        "extrude_mm",
        "pause_lift_z_mm",
    ):
        if getattr(cfg, name) <= 0:
            err.append(_("{key}: must be greater than 0").format(key=name))
    if cfg.auto_resume_window_s < 0:
        err.append(_("auto_resume_window_s: must not be negative"))
    return err


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        raise ConfigError(_("{file} is not valid JSON: {error}").format(file=path, error=e)) from e
    if not isinstance(data, dict):
        raise ConfigError(_("{file}: expected an object {{ ... }}").format(file=path))
    return cast("dict[str, Any]", data)


def import_legacy(folder: Path | None = None) -> list[str]:
    """Take over settings from the time before the package (tronxy_gui.json in the working
    directory). Only if no config.json exists yet; the old files are left untouched."""
    folder = folder or Path.cwd()
    notes: list[str] = []
    old_cfg, old_state = folder / LEGACY_CFG, folder / LEGACY_STATE
    if old_cfg.exists() and not CFG_PATH.exists():
        data = _read_json(old_cfg)
        if "raw_log" in data and not isinstance(data["raw_log"], bool):
            data["raw_log"] = bool(data["raw_log"])  # was a file name, now on/off
        data.pop("last_dir", None)
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CFG_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        notes.append(_("Settings taken over from {old} to {new}").format(old=old_cfg, new=CFG_PATH))
    if old_state.exists() and not STATE_PATH.exists():
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATE_PATH.write_text(old_state.read_text(encoding="utf-8"), encoding="utf-8")
    return notes


def exists() -> bool:
    return CFG_PATH.exists()


def load() -> Config:
    """Defaults + values from config.json. On errors the file stays unchanged and
    ConfigError lists the problems."""
    cfg = Config()
    if not CFG_PATH.exists():
        set_language(cfg.language)
        return cfg
    data = _read_json(CFG_PATH)
    if data.get("language") in LANGUAGES:
        set_language(data["language"])  # error messages already in the chosen language
    names = {f.name for f in fields(Config)}
    for k in sorted(set(data) - names):
        print(_("Warning: unknown setting '{key}' in {file} is ignored").format(key=k, file=CFG_PATH), file=sys.stderr)
    for k in names & set(data):
        setattr(cfg, k, data[k])
    err = check(cfg)
    if err:
        raise ConfigError(_("Errors in {file}:").format(file=CFG_PATH) + "\n  " + "\n  ".join(err))
    set_language(cfg.language)
    return cfg


def save_values(**values: object) -> None:
    """Store single values (e.g. the chosen printer model) without touching other entries."""
    data = _read_json(CFG_PATH) if CFG_PATH.exists() else {}
    data.update(values)
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CFG_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def load_state() -> dict[str, Any]:
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return cast("dict[str, Any]", data) if isinstance(data, dict) else {}


def save_state(state: dict[str, Any]) -> None:
    """Best effort: the state (last folder etc.) is only a convenience."""
    with contextlib.suppress(OSError):
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATE_PATH.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
