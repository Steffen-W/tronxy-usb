"""Serial link to Tronxy printers with Chitu firmware - no GUI dependency.

Protocol: strictly one command in flight (ping-pong). Print lines are sent with line
number and checksum (``N<n> <cmd>*<xor>``), manual commands and temperature queries
without number in between. The command in flight is a ``Pending``; replies are only
accepted if they fit its kind.

Chitu quirks (measured, see docs/chitu-protocol.md): acknowledgements get lost or arrive
fragmented ("Error:It's not printiok N:1713", ":359"), duplicate lines are executed anyway,
"wait" means "busy", M27 reports the last received line number ("ok N:<n>"), rejected
commands ("//sd cmd error") are not counted.

Rules:
  * Session state (emergency stop, resync, shutdown) is reset by connect().
  * Z height and coordinate mode of the job only change with lines the printer confirmed.
  * The line index is only moved back after a plausible counter value (M27).
  * Stop displaces the command in flight: heaters off -> target check -> park.
"""

import contextlib
import queue
import re
import threading
import time
import traceback
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

import serial
import serial.tools.list_ports

from .config import Config
from .i18n import _

# (vid, pid, serial number, USB path) of a serial port
PortIdent = tuple[int | None, int | None, str | None, str | None]
Callback = Callable[..., None]

_NUM = r"-?\d+(?:\.\d+)?"
# "ok T:29 /0 B:38 /0 @:0 B@:0" (M105) or "T:29 E:0 B:38" (unsolicited while heating, without targets)
RE_TEMP = re.compile(rf"T:\s*({_NUM})(?:\s*/\s*({_NUM}))?.*?\bB:\s*({_NUM})(?:\s*/\s*({_NUM}))?")
RE_POS = re.compile(rf"X:\s*({_NUM})\s+Y:\s*({_NUM})\s+Z:\s*({_NUM})")
RE_RESEND = re.compile(r"(?:Resend|rs)[:\s]+N?(\d+)", re.IGNORECASE)
RE_Z = re.compile(rf"^G[01]\b.*?\bZ({_NUM})")
RE_G92_Z = re.compile(rf"\bZ({_NUM})")
RE_ACKN = re.compile(r"(?:^|ok\s*)N:\s*(-?\d+)\s*$")
RE_ACKFRAG = re.compile(r"[okN\s]*:\s*(\d+)")  # mangled, e.g. ":359" or "k N:359"
RE_REJECT = re.compile(r"sd cmd error.*?:([^:]*)$")  # "//sd cmd error cnt:2 len:10 :M84 X Y E"
KNOWN_NOISE = ("Error:It's not printing now!", "SD printing byte")
# Reply to M27 - also truncated ("Error:It's not printiok N:1713") - cut out of every line
RE_NOISE = re.compile(r"Error:It's not printi?n?g? ?n?o?w?!?|SD printing byte \d+/\d*")
# Starts of real messages; anything else is a fragment and not shown
KNOWN_START = ("ok", "T:", "wait", "Error", "error", "//", "Resend", "echo", "C:", "X:", "start", "Done", "File")

LONG_CMDS = ("G28", "G29", "M109", "M190", "M400", "G4")
HEAT_OFF = ("M104 S0", "M140 S0")  # only here; stop_gcode contains what comes afterwards
HEATING = ("M104", "M109", "M140", "M190")
HEAT_TRY_S = 2.5  # deadline per shutdown packet (3 tries = 7.5 s < GUI wait of 10 s)
HEAT_CHECK_TRIES = 3
POLL_TIMEOUT_S = 0.5  # temperature query: reply lost or mangled -> continue after this (measured: 2.5 s stalls)
# Manual commands that may safely be repeated when the reply is missing (idempotent)
RESEND_SAFE = ("G90", "G91", "G92", "M82", "M83", "M84", "M104", "M140", "M106", "M107", "M114", "M105", "M110", "M18")
# Allowed in the console while printing (no motion, no mode changes)
ALLOWED_WHILE_PRINTING = ("M104", "M140", "M106", "M107", "M105", "M114", "M220", "M221", "M27")
BUSY_MAX_S = 120.0  # "wait" extends a print line at most this long
MANUAL_MAX_S = 30.0  # ... a manual command
LONG_MAX_S = 900.0  # ... G28/M190/M109 ...
IDENT_TRIES = 3  # M115 attempts for firmware detection


def checksum(s: str) -> int:
    c = 0
    for ch in s.encode():
        c ^= ch
    return c


def clean_gcode(text: str) -> list[str]:
    """Remove comments and empty lines."""
    out = []
    for line in text.splitlines():
        line = line.split(";", 1)[0].strip()
        if line:
            out.append(line)
    return out


RE_BARE_AXES = re.compile(r"^(M84|M18|G28)((?:\s+[XYZE])+)\s*$", re.IGNORECASE)


def fix_for_chitu(lines: list[str]) -> tuple[list[str], list[str]]:
    """Chitu rejects axis letters without value ("sd cmd error") and then does not count
    the line. Returns (lines, notes):
      G28 X Y      -> G28 X0 Y0      (equivalent)
      M84 X Y Z E  -> M84            (equivalent: all axes)
      M84 X Y E    -> left out       (Chitu cannot switch off single motors; without the
                                      line all stay powered, Z holds as intended)"""
    out, notes = [], []
    for k, line in enumerate(lines):
        m = RE_BARE_AXES.match(line)
        if m:
            cmd = m.group(1).upper()
            axes = set(m.group(2).upper().split())
            if cmd == "G28":
                new = "G28 " + " ".join(a + "0" for a in m.group(2).split())
                notes.append(
                    _(
                        "Adjusted: line {n} '{old}' → '{new}' (equivalent, Chitu does not accept axes without value)"
                    ).format(n=k + 1, old=line, new=new)
                )
                line = new
            elif axes >= {"X", "Y", "Z", "E"}:
                notes.append(
                    _("Adjusted: line {n} '{old}' → 'M84' (equivalent: all motors off)").format(n=k + 1, old=line)
                )
                line = "M84"
            else:
                notes.append(
                    _(
                        "Left out: line {n} '{old}' - Chitu cannot switch off only {axes} and would "
                        "reject the line. Without it all motors stay powered (Z holds). Use 'M84' or "
                        "nothing in your slicer's end G-code."
                    ).format(n=k + 1, old=line, axes=", ".join(sorted(axes)))
                )
                continue
        out.append(line)
    return out, notes


def first_cmd(cmd: str) -> str:
    return cmd.split()[0].upper() if cmd.strip() else ""


def list_ports() -> dict[str, PortIdent]:
    """device -> (vid, pid, serial_number, location) of all serial ports.
    location is the physical USB path (e.g. "8-2.4.2") - needed for adapters without serial number."""
    return {p.device: (p.vid, p.pid, p.serial_number, p.location) for p in serial.tools.list_ports.comports()}


CH340_VID = 0x1A86  # USB serial adapter on Tronxy/Chitu boards


def find_ports() -> list[tuple[str, str]]:
    """(device, description), CH340 (VID 1a86) first."""
    ports = list(serial.tools.list_ports.comports())
    ports.sort(key=lambda p: (p.vid != CH340_VID, p.device))
    return [(p.device, f"{p.device}  {p.description}") for p in ports]


def classify_firmware(reply: str) -> str:
    """M115 reply -> "chitu" | "marlin" | "unknown"."""
    if "CBD make it" in reply:
        return "chitu"
    if "FIRMWARE_NAME:Marlin" in reply or "Marlin" in reply:
        return "marlin"
    return "unknown"


@dataclass
class Pending:
    """The one command whose reply is awaited."""

    cmd: str
    kind: str  # "ident" | "print" | "probe" | "resync" | "reset" | "manual" | "poll" | "heatcheck"
    idx: int = -1  # index of the print line (N = idx + 1)
    t: float = field(default_factory=time.monotonic)  # deadline start ("wait" extends)
    first: float = field(default_factory=time.monotonic)  # first sent (hard upper limit)
    tries: int = 0
    origin: str = ""  # resync: "reconnect" | "resume"


def _ignore(*_args: Any) -> None:
    """Default callback."""


class PrinterLink:
    """Callbacks (called from the worker thread):
    on_log(text, kind) kind in {'tx','rx','info','err'}
    on_temp(t_actual, t_target, b_actual, b_target)
    on_pos(x, y, z)
    on_progress(confirmed_lines, total, z)
    on_state(connected, printing, paused)  - details: firmware, estopped, reconnecting, pause_reason, heat_state
    """

    MAX_QUEUE = 12

    def __init__(self, cfg: Config, **callbacks: Callback) -> None:
        self.cfg = cfg
        self.cb: dict[str, Callback] = {
            k: callbacks.get(k, _ignore) for k in ("on_log", "on_temp", "on_pos", "on_progress", "on_state")
        }
        self.lock = threading.Lock()
        self.prio: queue.Queue[str] = queue.Queue()
        self.ser: serial.Serial | None = None
        self.raw: TextIO | None = None
        self.log_path: Path | None = None
        self.t0 = 0.0
        self.thread: threading.Thread | None = None
        self.running = False
        self.port, self.baud = "", 115200
        self.port_ident: PortIdent | None = None
        self.targets = [0.0, 0.0]
        self._reset_session()
        self._reset_job()

    # ================= State =================
    def _reset_session(self) -> None:
        """Everything that only applies to one connection."""
        self.pending: Pending | None = None
        self.firmware = ""  # "" (not yet known) | "chitu" | "marlin" | "unknown"
        self.firmware_info = ""  # M115 reply
        self._ident = True  # firmware detection pending (first action of the worker)
        self._ident_retry_at = 0.0  # no reply yet (printer busy, e.g. heating): try again later
        self.reconnecting = False
        self.link_lost_at: float | None = None
        self.ambiguous_port = False
        # device trust for the whole connection: False after reconnecting to an adapter that cannot
        # be told apart from others -> no user commands until the user confirms the printer
        self.identity_ok = True
        # what the host can vouch for: a heating command was sent and since then no dedicated
        # check confirmed both targets = 0 (reported targets > 0 also count)
        self.heat_maybe_on = False
        self.estopped = False  # locked after EMERGENCY STOP until the next connection
        self._estop = False  # M112 waiting to be sent (stays set until it is written)
        self.estop_sent = False
        self._abandon = False  # stop: displace the command in flight
        self._resync_origin = ""  # requested M27 check ("reconnect" | "resume")
        self.heat_state: str | None = None  # None | "pending" | "confirmed" | "unconfirmed"
        self._heat_send = False  # shutdown packet (M104 S0, M140 S0, M105) to be (re)sent
        self._heat_tries = 0
        self.last_rx = time.monotonic()
        self._m27_sent = 0  # every M27 written; a second "missing" needs a newer query
        self.relative = False  # G91 (firmware state as far as confirmed)
        self.e_relative = False  # M83
        with self.prio.mutex:
            self.prio.queue.clear()

    def _reset_job(self) -> None:
        self.lines: list[str] = []
        self.idx = 0  # number of print lines sent (next one has N = idx + 1)
        self.last_acked = 0  # highest line number confirmed by the printer
        self.printing = False
        self.paused = False
        self.pause_reason = ""  # "user" | "link" | "sync" | "identity" | "rejected"
        self.cur_z: float | None = None  # Z after the last confirmed line (None = unknown)
        self._lifted = False
        self._lift_requested = False  # pause: plan the lift once the line in flight is resolved
        self._saved_e_relative = False
        self._need_reset = False  # print start: M110 N0 confirmed first, then N1
        self._miss_seen = -1
        self._miss_at_probe = 0  # M27 count when the first "line missing" was seen
        self.recovered = 0

    # ================= Connection =================
    def connect(self, port: str, baud: int, log_path: Path | None = None) -> None:
        """Open the port and start the worker. log_path: optional diagnostic serial log."""
        if self.thread is not None and self.thread.is_alive():
            raise RuntimeError(_("Previous connection is still closing - please wait a moment"))
        self._reset_session()
        self._reset_job()
        self.port, self.baud, self.log_path = port, baud, log_path
        self.port_ident = list_ports().get(port)
        ser = serial.Serial(port, baud, timeout=0.1, write_timeout=2)
        raw: TextIO | None = None
        try:
            if log_path is not None:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                raw = open(log_path, "w", buffering=1, encoding="utf-8")  # noqa: SIM115 - open for the whole session
            time.sleep(1.0)
            ser.reset_input_buffer()
        except Exception:
            ser.close()
            if raw is not None:
                raw.close()
            raise
        self.ser, self.raw, self.t0 = ser, raw, time.monotonic()
        self.last_rx = time.monotonic()
        self.running = True
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        self._state()

    def disconnect(self, drain_s: float = 0.0) -> bool:
        """Disconnect. With drain_s > 0, first wait up to drain_s until all queued commands
        are done and a running shutdown is resolved.
        Returns: shutdown confirmed (if one was running), otherwise: everything done."""
        if drain_s > 0 and self.running:
            self.wait_idle(drain_s)
        self.running = False
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=3)
        # after the thread ended an unresolved shutdown counts as unconfirmed
        return self.heat_state == "confirmed" if self.heat_state else self.idle

    @property
    def connected(self) -> bool:
        return self.running  # stays True during automatic reconnection

    @property
    def idle(self) -> bool:
        return self.pending is None and self.prio.empty()

    def wait_idle(self, timeout: float) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.idle and not self.reconnecting and self.heat_state != "pending":
                return True
            time.sleep(0.05)
        return False

    # ================= Commands =================
    def send(self, *cmds: str) -> bool:
        """Queue commands. False if locked or too many are piling up."""
        if self.estopped:
            self._log(_("EMERGENCY STOP active - switch the printer off and on and reconnect"), "err")
            return False
        if self.reconnecting or not self.identity_ok:
            # no commands may pile up for a printer that is not (or not surely) connected
            self._log(_("Not connected to a confirmed printer - command not sent"), "err")
            return False
        cmds = tuple(c.split(";", 1)[0].strip() for c in cmds)
        cmds = tuple(c for c in cmds if c)
        if any(self._heats(c) for c in cmds):
            if self.heat_state == "pending":
                self._log(_("Shutdown still running - no heating"), "err")
                return False
            self.heat_state = None  # an earlier shutdown confirmation no longer applies
        if self.prio.qsize() + len(cmds) > self.MAX_QUEUE and not self.printing:
            self._log(_("Printer is lagging behind - command dropped"), "err")
            return False
        for c in cmds:
            self.prio.put(c)
        return True

    @staticmethod
    def _heats(cmd: str) -> bool:
        if first_cmd(cmd) not in HEATING:
            return False
        m = re.search(r"\bS(\d+(?:\.\d+)?)", cmd)
        return m is not None and float(m.group(1)) > 0

    def send_console(self, cmd: str) -> bool:
        """Free input: while printing only commands without motion/mode change."""
        if self.printing and first_cmd(cmd) not in ALLOWED_WHILE_PRINTING:
            self._log(
                _("'{cmd}' is blocked while printing (allowed: {allowed})").format(
                    cmd=cmd, allowed=", ".join(ALLOWED_WHILE_PRINTING)
                ),
                "err",
            )
            return False
        return self.send(cmd)

    def move_to(self, axis: str, target: float, feed: float) -> bool:
        """Absolute move of one axis. A not yet sent move of the same axis is replaced by the
        new target (only the last target matters) - no pile-up when clicking fast."""
        if self.printing or self.estopped:
            return False
        cmd = f"G1 {axis}{target:.3f} F{feed:g}"
        with self.prio.mutex:
            q = self.prio.queue
            for k, c in enumerate(q):
                if c.startswith(f"G1 {axis}") and len(c.split()) == 3:
                    q[k] = cmd
                    return True
        return self.send("G90", cmd)

    def print_allowed(self) -> bool:
        """Printing is only released for the verified Chitu protocol (unless configured)."""
        if self.firmware == "chitu":
            return True
        return self.cfg.allow_untested_firmware and self.firmware != ""

    def can_start(self) -> bool:
        return (
            self.running
            and self.print_allowed()
            and self.identity_ok
            and not (self.estopped or self.printing or self.reconnecting or self.heat_state == "pending")
        )

    def start_print(self, lines: list[str]) -> bool:
        if not self.can_start():
            return False
        with self.lock:
            self._reset_job()
            self.lines = lines
            self.heat_state = None
            self._need_reset = True  # worker: M110 N0; N1 only after a confirmed "N:0"
            self.printing = True
        self._log(_("Print started: {n} lines").format(n=len(lines)), "info")
        self._state()
        return True

    def pause(self) -> None:
        if not (self.printing and not self.paused):
            return
        self.paused, self.pause_reason = True, "user"
        self._lifted = False
        self._lift_requested = True  # worker plans the lift from the then confirmed state
        self._log(_("Paused - no further print lines"), "info")
        self._state()

    def _plan_lift(self) -> None:
        """In the worker, once no print line is unresolved: Z and mode are confirmed."""
        self._lift_requested = False
        if not (self.printing and self.paused and self.pause_reason == "user"):
            return
        self._saved_e_relative = self.e_relative
        if self.relative or self.cur_z is None:
            self._log(_("Z not lifted: height unknown or relative mode"), "info")
            return
        z = min(self.cur_z + self.cfg.pause_lift_z_mm, self.cfg.bed["z"])
        self.prio.put("G90")
        self.prio.put(f"G1 Z{z:.3f} F{self.cfg.feedrate_mm_min['z']}")
        self._lifted = True
        self._log(_("Z lifted to {z:.2f} mm").format(z=z), "info")

    def resume(self, confirm_identity: bool = False) -> bool:
        """Continue a paused print. After a reconnect to an ambiguous adapter the user must
        confirm that it is the same printer (confirm_identity); the line counter is then checked."""
        if not (self.printing and self.paused) or self.reconnecting or self.estopped:
            return False
        if self.pause_reason == "identity":
            if not confirm_identity:
                self._log(_("Please confirm that the connected device is the same printer"), "err")
                return False
            self.identity_ok = True
            self.pause_reason = "sync"
        if self.pause_reason == "rejected":
            self._log(_("The printer rejected a line - resuming is not possible, please stop"), "err")
            return False
        if self.pause_reason == "sync":
            # clarify the counter with M27 first; released in _on_resync if plausible
            self._resync_origin = "resume"
            self._log(_("Checking the line counter (M27) before resuming ..."), "info")
            return False
        self._lift_requested = False  # not lifted yet -> nothing to lower
        if self._lifted and self.cur_z is not None:
            self.send("G90", f"G1 Z{self.cur_z:.3f} F{self.cfg.feedrate_mm_min['z']}")
            if self._saved_e_relative:
                self.send("M83")  # on some firmwares G90 also switches E to absolute
        self._lifted = False
        self.paused, self.pause_reason = False, ""
        self._log(_("Resumed"), "info")
        self._state()
        return True

    def stop(self) -> None:
        """End the job. Order: heaters off (M104 S0 + M140 S0 back to back, then M105 as
        check - one packet) -> stop_gcode (park, motors).
        The command in flight is displaced, waiting user commands are dropped.
        Without a running print: do nothing (a running shutdown stays untouched)."""
        with self.lock:
            if not self.printing:
                return
            z = self._z_upper_bound()  # unresolved move: highest possible Z -> lift is always upwards
            self.printing = self.paused = False
            self._resync_origin = ""
            with self.prio.mutex:
                self.prio.queue.clear()
                self.prio.queue.extend(self.expand(self.cfg.stop_gcode, z))  # only after the shutdown
            self.lines = []
            self._begin_heat_off()
        self._log(_("Print stopped - switching heaters off"), "info")
        self._state()

    def confirm_identity(self) -> None:
        """The user confirmed that the reconnected device is the same printer (idle case)."""
        self.identity_ok = True
        self._log(_("Printer confirmed"), "info")
        self._state()

    def switch_heaters_off(self) -> bool:
        """Heaters off with the same confirmed path as a stop - also without a print, e.g. after
        preheating or when a G-code did not switch them off. False if this is not possible
        (not connected, reconnecting, emergency stop, printer not confirmed)."""
        if not self.running or self.reconnecting or self.estopped or not self.identity_ok:
            return False
        if self.printing:
            self.stop()
            return True
        with self.lock:
            with self.prio.mutex:
                self.prio.queue.clear()  # a waiting heating command must not undo the shutdown
            self._begin_heat_off()
        self._state()
        return True

    def _begin_heat_off(self) -> None:
        """Start the shutdown packet (caller holds the lock). The command in flight is displaced."""
        self.heat_state, self._heat_tries, self._heat_send = "pending", 0, True
        self._abandon = True

    def clarified(self) -> bool:
        """Print state resolved: every sent line confirmed, no resynchronisation pending."""
        return (
            self.idx == self.last_acked
            and not self._resync_origin
            and not self.reconnecting
            and (self.pending is None or self.pending.kind not in ("print", "probe", "resync"))
        )

    def _z_upper_bound(self) -> float | None:
        """Highest Z the printer may have right now: confirmed height or the height after the
        sent but unconfirmed lines (ping-pong: at most one). None = unknown or resync pending."""
        if (
            self._resync_origin
            or self.reconnecting
            or self.cur_z is None
            or (self.pending is not None and self.pending.kind == "resync")
        ):
            return None
        z, rel, cand = self.cur_z, self.relative, [self.cur_z]
        for cmd in self.lines[self.last_acked : self.idx]:
            c = first_cmd(cmd)
            rel = True if c == "G91" else False if c == "G90" else rel
            m = RE_Z.match(cmd)
            if m:
                z = z + float(m.group(1)) if rel else float(m.group(1))
                cand.append(z)
            elif c in ("G28", "G92"):
                return None
        return None if rel else max(cand)

    def expand(self, cmds: Iterable[str], z: float | None = None) -> list[str]:
        """Replace the placeholder {z+N} by height z + N (line dropped if z is unknown)."""
        out = []
        zmax = self.cfg.bed["z"]
        for c in cmds:
            m = re.search(r"\{z\+([\d.]+)\}", c)
            if m:
                if z is None:
                    continue
                c = c.replace(m.group(0), f"{min(z + float(m.group(1)), zmax):.3f}")
            out.append(c)
        return out

    def emergency(self) -> None:
        """EMERGENCY STOP: the worker sends M112 before anything else; afterwards no commands,
        queries or resynchronisation until the next connection."""
        with self.lock:
            self.printing = self.paused = False
            self.lines = []
            with self.prio.mutex:
                self.prio.queue.clear()
            self._resync_origin = ""
            self.heat_state = None
            self.estopped = True
            self._estop = True
        self._state()

    # ================= Internals =================
    def _log(self, t: str, kind: str) -> None:
        self.cb["on_log"](t, kind)

    def _state(self) -> None:
        self.cb["on_state"](self.connected, self.printing, self.paused)

    def _track_mode(self, cmd: str) -> None:
        c = first_cmd(cmd)
        if c == "G91":
            self.relative = True
        elif c == "G90":
            self.relative = False
        elif c == "M83":
            self.e_relative = True
        elif c == "M82":
            self.e_relative = False

    def _track_z(self, cmd: str) -> None:
        """Z after a confirmed line. Relative: add up; unknown stays unknown."""
        c = first_cmd(cmd)
        m = RE_Z.match(cmd)
        if m:
            v = float(m.group(1))
            if not self.relative:
                self.cur_z = v
            elif self.cur_z is not None:
                self.cur_z += v
        elif c == "G28":
            self.cur_z = None  # Tronxy parks by itself after G28 - height unknown
        elif c == "G92":
            mz = RE_G92_Z.search(cmd)
            if mz:
                self.cur_z = float(mz.group(1))

    def _resend_safe(self, cmd: str) -> bool:
        c = first_cmd(cmd)
        if c in ("G0", "G1"):
            if self.relative:
                return False
            return not (self.e_relative and re.search(r"\bE", cmd[2:]))
        return c in RESEND_SAFE

    def _write(self, line: str) -> None:
        assert self.ser is not None
        if line == "M27":
            self._m27_sent += 1
        if self._heats(line.split(" ", 1)[1] if line.startswith("N") and " " in line else line):
            self.heat_maybe_on = True  # set before writing: also counts if the write fails half-way
        self.ser.write((line + "\n").encode())  # the printer first, the log afterwards
        self._rawlog("TX", repr(line))

    def _rawlog(self, direction: str, text: str) -> None:
        """Diagnostic log. A write error (e.g. disk full) ends logging for this session with one
        warning - it must never stop commands like M112 or the heater shutdown."""
        if self.raw is None:
            return
        try:
            self.raw.write(f"{time.monotonic() - self.t0:9.3f} {direction} {text}\n")
        except (OSError, ValueError) as e:
            with contextlib.suppress(OSError, ValueError):
                self.raw.close()
            self.raw = None
            self._log(_("Diagnostic log stopped: {error}").format(error=e), "err")

    def _write_numbered(self, i: int, cmd: str) -> None:
        body = f"N{i + 1} {cmd}"
        self._write(f"{body}*{checksum(body)}")

    # ---------------- Worker ----------------
    def _run(self) -> None:
        try:
            while self.running:
                try:
                    self._pump()
                except (serial.SerialException, OSError) as e:
                    if not self.running:
                        break
                    self._log(_("Connection lost: {error}").format(error=e), "err")
                    if self.link_lost_at is None:
                        self.link_lost_at = self.last_rx
                    self.pending = None
                    if not self._reconnect():
                        break
                    self._after_reconnect()
        except Exception:  # noqa: BLE001 - last line of defence: report, then clean up below
            self._log(_("Internal error in the connection thread:") + "\n" + traceback.format_exc(), "err")
        finally:
            with contextlib.suppress(OSError, serial.SerialException):
                if self.ser is not None:
                    self.ser.close()
            with contextlib.suppress(OSError):
                if self.raw is not None:
                    self.raw.close()
            self.ser, self.raw = None, None
            self.pending = None
            self.running = False
            self.reconnecting = False
            self.printing = self.paused = False
            if self.heat_state == "pending":
                self.heat_state = "unconfirmed"
            self._state()

    def _pump(self) -> None:
        last_poll = 0.0
        rxbuf, nchunks = b"", 0
        while self.running and self.ser is not None:
            if self._estop:
                self.pending = None
                try:
                    self._write("M112")
                except (serial.SerialException, OSError):
                    self._log(
                        _(
                            "EMERGENCY STOP could NOT be sent - switch the printer off at the mains! "
                            "(will be retried after reconnecting)"
                        ),
                        "err",
                    )
                    self._state()
                    raise
                self._estop = False
                self.estop_sent = True
                self._log(_("EMERGENCY STOP (M112) sent - switch the printer off and on and reconnect"), "err")
                self._state()
            if self._abandon:
                self._abandon = False
                if self.pending is not None and self.pending.kind != "heatcheck":
                    self.pending = None  # stop: do not wait for an old command

            # Chitu sends lines in pieces -> buffer until \n ourselves
            chunk = self.ser.read(self.ser.in_waiting or 1)
            if chunk:
                self.last_rx = time.monotonic()
                rxbuf += chunk
                nchunks += 1
                while b"\n" in rxbuf:
                    raw, rxbuf = rxbuf.split(b"\n", 1)
                    if self.raw is not None:
                        pieces = f"  [{nchunks} chunks]" if nchunks > 1 else ""
                        shown = raw.rstrip(b"\r")  # no backslash inside f-string expressions (Python < 3.12)
                        self._rawlog("RX", f"{shown!r}{pieces}")
                    nchunks = 1 if rxbuf else 0
                    line = raw.decode(errors="replace").strip()
                    if line:
                        try:
                            self._handle_rx(line)
                        except (ValueError, IndexError) as e:
                            self._log(
                                _("unreadable reply dropped: {line} ({error})").format(line=repr(line), error=e), "err"
                            )

            if self.estopped:
                continue  # nothing more after EMERGENCY STOP
            if (
                not self.firmware
                and not self._ident
                and self._ident_retry_at
                and time.monotonic() > self._ident_retry_at
                and self.pending is None
            ):
                self._ident = True
            if self._lift_requested and self.clarified():
                self._plan_lift()
            if self.pending is None:
                if self._ident:
                    self._ident = False
                    self.pending = Pending("M115", "ident")
                    self._write("M115")
                elif self._resync_origin and self.printing:
                    self.pending = Pending("M27", "resync", origin=self._resync_origin)
                    self._resync_origin = ""
                    self._write("M27")
                else:
                    self._resync_origin = ""
                    if self._send_next(last_poll):
                        last_poll = time.monotonic()
            elif time.monotonic() - self.pending.t > self._timeout_for(self.pending):
                self._on_timeout(self.pending)

    def _after_reconnect(self) -> None:
        """Decide what may happen after the port is open again."""
        if self.heat_state == "pending":
            self._heat_send = True  # shutdown packet may be incomplete
        if self.ambiguous_port:
            # possibly a different printer: drop waiting user commands, no release until confirmed
            self.identity_ok = False
            with self.prio.mutex:
                self.prio.queue.clear()
            if not self.printing:
                self._log(
                    _("Reconnected, but several identical USB adapters are present - please confirm the printer"),
                    "err",
                )
                self._state()
        if self.printing and not self.estopped and not self._need_reset:
            # print stream already running: clarify with M27. Start reset still open:
            # simply begin with M110 N0 again (done by the normal flow).
            self._resync_origin = "reconnect"

    def _reconnect(self) -> bool:
        """Reopen the port after a USB drop-out - only the same printer: same device name with
        the same identity (VID/PID/serial number/USB path), or under a new name if a serial
        number or USB path identifies it. Never an arbitrary other port."""
        with contextlib.suppress(OSError, serial.SerialException):
            if self.ser is not None:
                self.ser.close()
        self.ser = None
        self.reconnecting = True
        self._state()
        deadline = time.monotonic() + self.cfg.reconnect_timeout_s
        self._log(_("Trying to reconnect (max. {s:g} s) ...").format(s=self.cfg.reconnect_timeout_s), "info")
        ident = self.port_ident
        unique = ident is not None and (ident[2] is not None or ident[3] is not None)
        try:
            while self.running and time.monotonic() < deadline:
                ports = list_ports()
                same = [d for d, i in ports.items() if ident is not None and i == ident]
                cands = [self.port] if self.port in ports and (ident is None or ports[self.port] == ident) else []
                if unique:
                    cands += [d for d in same if d not in cands]
                # without serial number and USB path identical adapters cannot be told apart
                self.ambiguous_port = (
                    not unique and ident is not None and sum(1 for i in ports.values() if i[:2] == ident[:2]) > 1
                )
                for port in cands:
                    try:
                        ser = serial.Serial(port, self.baud, timeout=0.1, write_timeout=2)
                    except (serial.SerialException, OSError):
                        continue
                    try:
                        time.sleep(1.0)
                        ser.reset_input_buffer()
                    except (serial.SerialException, OSError):
                        ser.close()
                        continue
                    self.ser, self.port = ser, port
                    self.last_rx = time.monotonic()
                    self._log(_("Reconnected to {port}").format(port=port), "info")
                    return True
                time.sleep(1.0)
            if self.running:
                self._log(_("Reconnecting failed - print aborted"), "err")
            return False
        finally:
            self.reconnecting = False
            self._state()

    def _send_next(self, last_poll: float) -> bool:
        """Send the next command. Returns True if it was a temperature query."""
        if not self.identity_ok:
            # possibly a different printer: nothing that changes state (not even the heater
            # shutdown) - only read-only queries until the user confirms the printer
            if time.monotonic() - last_poll > self.cfg.poll_interval_s:
                self.pending = Pending("M105", "poll")
                self._write("M105")
                return True
            return False
        if self.heat_state == "pending":
            if self._heat_send:
                # as one packet, not waiting for single acks: a swallowed ok must not keep the bed
                # on. Clear _heat_send only once everything is written (USB drop-out!).
                for c in HEAT_OFF:
                    self._write(c)
                self._write("M105")
                self._heat_send = False
                self.pending = Pending("M105", "heatcheck")
                return True
            return False  # parking etc. only after the shutdown is resolved
        if not self.prio.empty():
            cmd = self.prio.get_nowait()
            self._track_mode(cmd)
            self.pending = Pending(cmd, "poll" if cmd == "M105" else "manual")
            self._write(cmd)
            if cmd != "M105":
                self._log(cmd, "tx")
            return cmd == "M105"
        if self.printing and time.monotonic() - last_poll > self.cfg.poll_interval_printing_s:
            self.pending = Pending("M105", "poll")
            self._write("M105")
            return True
        with self.lock:
            if self.printing and self._need_reset:
                self.pending = Pending("M110 N0", "reset")
                self._write("M110 N0")
                return False
            if self.printing and not self.paused:
                if self.idx >= len(self.lines):
                    if self.last_acked >= len(self.lines):
                        self.printing = False
                        self._log(
                            _("Print finished ({n} lost acknowledgements recovered)").format(n=self.recovered), "info"
                        )
                        self._state()
                    return False
                i = self.idx
                self.pending = Pending(self.lines[i], "print", i)
                # count it as sent *before* writing: if the write fails half-way the printer may
                # still have the line, and the M27 check after reconnecting must allow for that
                self.idx += 1
                self._write_numbered(i, self.lines[i])
                return False
        if not self.printing and time.monotonic() - last_poll > self.cfg.poll_interval_s:
            self.pending = Pending("M105", "poll")
            self._write("M105")
            return True
        return False

    def _timeout_for(self, p: Pending) -> float:
        long_cmd = first_cmd(p.cmd) in LONG_CMDS
        if p.kind in ("resync", "ident"):
            return 1.0
        if p.kind == "heatcheck":
            return HEAT_TRY_S
        if p.kind == "print":
            return self.cfg.long_cmd_timeout_s if long_cmd else self.cfg.print_ok_timeout_s
        if p.kind == "probe":
            if long_cmd:
                return self.cfg.long_cmd_timeout_s
            # unanswered queries: double the interval (0.4 - 0.8 - 1.6 - max. 2 s)
            return float(min(self.cfg.probe_repeat_s * 2 ** min(max(p.tries - 1, 0), 3), 2.0))
        if p.kind == "poll":
            return POLL_TIMEOUT_S  # a lost temperature reply must not hold up the print
        return self.cfg.long_cmd_timeout_s if long_cmd else self.cfg.manual_ok_timeout_s

    def _confirm_upto(self, n: int) -> None:
        """Print lines up to and including N = n have arrived: only now take over
        coordinate mode and Z height."""
        for k in range(self.last_acked, min(n, len(self.lines))):
            self._track_mode(self.lines[k])
            self._track_z(self.lines[k])
        self.last_acked = max(self.last_acked, n)
        self.cb["on_progress"](self.last_acked, len(self.lines), self.cur_z)

    def _ack(self, i: int) -> None:
        self.pending = None
        self._miss_seen = -1
        self._confirm_upto(i + 1)
        if self.link_lost_at is not None:
            self._link_recovered(_("line N{n} had arrived").format(n=i + 1))

    def _sync_error(self, msg: str) -> None:
        """Contradicting line counters: do not guess, pause. Resume checks with M27."""
        self._log(_("Line counters do not match - {reason}. Print paused.").format(reason=msg), "err")
        self.pending = None
        self.link_lost_at = None
        if self.printing:
            self.paused, self.pause_reason = True, "sync"
        self._state()

    def _abort_job(self, msg: str) -> None:
        self._log(msg, "err")
        with self.lock:
            self.printing = self.paused = False
            self.lines = []
        self.pending = None
        self.link_lost_at = None
        self._state()

    # ---------------- Replies ----------------
    def _handle_rx(self, line: str) -> None:
        line = RE_NOISE.sub("", line).strip()
        if not line:
            return
        p = self.pending

        mt = RE_TEMP.search(line)
        if mt:
            t, ts, b, bs = mt.groups()
            if ts is not None:
                self.targets[0] = float(ts)
            if bs is not None:
                self.targets[1] = float(bs)
            if any(v > 0 for v in self.targets):
                self.heat_maybe_on = True
            self.cb["on_temp"](float(t), self.targets[0], float(b), self.targets[1])
        mp = RE_POS.search(line)
        if mp and "E:" in line:
            self.cb["on_pos"](*map(float, mp.groups()))

        if p is not None and p.kind == "ident":
            if line.startswith("ok") or "FIRMWARE_NAME" in line or "CBD" in line:
                self._on_ident(line)
            return
        if not self.firmware and ("CBD make it" in line or "FIRMWARE_NAME" in line):
            self._on_ident(line)  # late reply to an earlier M115
            return

        rj = RE_REJECT.search(line)
        if rj:
            self._on_rejected(p, rj.group(1).strip(), line)
            return

        r = RE_RESEND.search(line)
        if r:
            n = int(r.group(1))
            if self.printing and self.last_acked < n <= self.idx:
                with self.lock:
                    self.idx = n - 1
                self._log(_("Resend from line {n}").format(n=n), "err")
                self.pending = None
                time.sleep(0.05)
                if self.ser is not None:
                    self.ser.reset_input_buffer()
            else:
                self._log(
                    _("implausible Resend:{n} ignored (confirmed {acked}, sent {sent})").format(
                        n=n, acked=self.last_acked, sent=self.idx
                    ),
                    "err",
                )
            return

        is_ok = line.startswith("ok")
        a = RE_ACKN.search(line)
        frag = RE_ACKFRAG.fullmatch(line) if a is None else None
        ack_n = int(a.group(1)) if a else int(frag.group(1)) if frag else None
        ack_only = (a is not None and RE_ACKN.fullmatch(line) is not None) or frag is not None
        text = line[2:].strip() if is_ok else line  # "okError:..." -> "Error:..."

        if text.startswith("duplicate"):
            return
        if text == "wait":
            self._on_wait(p)
            return

        if p is not None:
            if p.kind == "resync":
                if ack_n is not None:
                    self._on_resync(ack_n, p.origin)
            elif p.kind in ("print", "probe"):
                self._on_print_answer(p, ack_n)
            elif p.kind == "reset":
                if ack_n == 0:  # only a confirmed counter of 0 releases N1
                    self.pending = None
                    self._need_reset = False
            elif p.kind in ("poll", "heatcheck"):
                if is_ok and mt:
                    self.pending = None
                    if p.kind == "heatcheck":
                        if mt.group(2) is not None and mt.group(4) is not None:
                            self._check_heat_off()
                        else:
                            self._heat_retry(_("targets not readable"))
            elif p.kind == "manual":
                c = first_cmd(p.cmd)
                if c == "M114":
                    done = is_ok and mp is not None
                elif c == "M105":
                    done = is_ok and mt is not None
                else:
                    done = is_ok or ack_only
                if done:
                    self.pending = None

        noise = any(len(text) >= 3 and (k.endswith(text) or k.startswith(text)) for k in KNOWN_NOISE)
        fragment = not line.startswith(KNOWN_START) and not ack_only
        routine = ack_only or line == "ok" or mt is not None
        if text and not (routine or noise or fragment) and not (is_ok and RE_ACKN.fullmatch(text)):
            low = text.lower()
            self._log(text, "err" if ("error" in low or text.startswith("//")) else "rx")

    def _on_ident(self, reply: str) -> None:
        """Reply to M115: decide which protocol is safe to use for printing."""
        if self.pending is not None and self.pending.kind == "ident":
            self.pending = None
        self.firmware, self.firmware_info = classify_firmware(reply), reply
        if self.firmware == "chitu":
            self._log(_("Firmware: Chitu ({info}) - protocol verified").format(info=reply), "info")
        elif self.firmware == "marlin":
            self._log(
                _(
                    "Firmware: Marlin ({info}). This program is tuned for Chitu boards; printing is "
                    "disabled. For Marlin use Pronterface, OctoPrint or your slicer."
                ).format(info=reply),
                "err",
            )
        else:
            self._log(
                _(
                    "Firmware unknown ({info}). Printing is disabled because the protocol is not "
                    "verified (allow_untested_firmware in the settings)."
                ).format(info=reply),
                "err",
            )
        self._state()

    def _on_wait(self, p: Pending | None) -> None:
        """Chitu sends 'wait' when it has not received anything for about 2 s. During G28/M109/
        M190 that is normal (sign of life: extend the deadline, up to a hard limit). For a normal
        print line it means the printer is waiting for us - its ack got lost: ask at once.
        Measured: holding off here caused 5 s stalls."""
        if p is None or p.kind in ("resync", "heatcheck", "ident", "poll"):
            return  # fixed deadlines: shutdown has to fit into the disconnect window
        long_cmd = first_cmd(p.cmd) in LONG_CMDS
        if p.kind in ("print", "probe") and not long_cmd:
            p.t = time.monotonic() - self._timeout_for(p)  # deadline reached -> M27 in this loop
            return
        cap = LONG_MAX_S if long_cmd else MANUAL_MAX_S
        if time.monotonic() - p.first < cap:
            p.t = time.monotonic()
            if p.kind == "probe":
                p.tries = 0

    def _on_rejected(self, p: Pending | None, what: str, line: str) -> None:
        """Chitu rejected a command and does not count it. Never repeat."""
        if p is not None and p.kind in ("print", "probe") and self.printing:
            self.pending = None
            self.paused, self.pause_reason = True, "rejected"
            self._log(
                _(
                    "Printer rejects line N{n}: '{cmd}' ({reply}). Print halted - please stop and adjust the G-code."
                ).format(n=p.idx + 1, cmd=p.cmd, reply=line),
                "err",
            )
            self._state()
            return
        if p is not None and p.kind == "manual":
            self.pending = None
        self._log(_("Printer rejects command: '{cmd}' ({reply})").format(cmd=what, reply=line), "err")

    def _check_heat_off(self) -> None:
        """Reply to the dedicated M105 after M104 S0/M140 S0."""
        if self.targets[0] == 0 and self.targets[1] == 0:
            self.heat_state = "confirmed"
            self.heat_maybe_on = False
            self._log(_("Shutdown confirmed: nozzle and bed target = 0"), "info")
            self._state()
            return
        self._heat_retry(_("targets still {noz:.0f}/{bed:.0f}").format(noz=self.targets[0], bed=self.targets[1]))

    def _heat_retry(self, why: str) -> None:
        self._heat_tries += 1
        if self._heat_tries >= HEAT_CHECK_TRIES:
            self.heat_state = "unconfirmed"
            self._log(_("Shutdown NOT confirmed ({why}) - check the heaters at the printer!").format(why=why), "err")
            self._state()
            return
        self._log(_("{why} - sending shutdown again").format(why=why), "err")
        self._heat_send = True

    def _on_print_answer(self, p: Pending, ack_n: int | None) -> None:
        if ack_n is None:
            return
        i = p.idx
        if not self.printing:
            self.pending = None  # job ended: repeat nothing
            return
        if ack_n == i + 1:
            if p.kind == "probe":
                self.recovered += 1  # ack lost, line had arrived (normal on Chitu)
            self._ack(i)
        elif ack_n > i + 1:
            self._sync_error(_("printer reports line {got}, only {sent} was sent").format(got=ack_n, sent=i + 1))
        elif p.kind == "probe" and ack_n == i:
            # line missing at the printer. Resend only after a second confirmation (duplicates are executed!)
            if self._miss_seen != i:
                self._miss_seen, self._miss_at_probe = i, self._m27_sent
                p.t = time.monotonic()
            elif self._m27_sent > self._miss_at_probe:
                # second "missing" from a newer M27 -> really missing (duplicates would be executed!)
                self._miss_seen = -1
                self._log(_("Line N{n} was missing - sending again").format(n=i + 1), "err")
                self.pending = Pending(p.cmd, "print", i, tries=p.tries)
                self._write_numbered(i, p.cmd)
            # else: one more reply to the same query - does not count twice
        elif p.kind == "probe" and ack_n < i:
            self._sync_error(
                _("printer reports line {got}, {acked} was already confirmed").format(got=ack_n, acked=self.last_acked)
            )
        # ack_n < i + 1 on "print": late ack of an earlier line -> ignore

    def _on_resync(self, ack_n: int, origin: str) -> None:
        """Reply to M27 after reconnecting ("reconnect") or before resuming ("resume")."""
        self.pending = None
        if not self.printing:
            return
        if ack_n < self.last_acked:
            self._abort_job(
                _(
                    "Print aborted - firmware restarted (printer reports line {got}, {acked} was "
                    "confirmed). Position and mode are unknown."
                ).format(got=ack_n, acked=self.last_acked)
            )
            return
        if ack_n > self.idx:
            self._sync_error(_("printer reports line {got}, only {sent} were sent").format(got=ack_n, sent=self.idx))
            return
        with self.lock:
            self._confirm_upto(ack_n)  # arrived up to ack_n (acks possibly lost)
            self.idx = ack_n  # the printer does not have the lines after that -> resend
        if origin == "resume":
            self.paused, self.pause_reason = False, ""
            self.link_lost_at = None
            self._log(_("Line counter clarified (printer had up to line {n}) - resumed").format(n=ack_n), "info")
            self._state()
        else:
            self._link_recovered(_("printer had up to line {n}").format(n=ack_n))

    def _link_recovered(self, info: str) -> None:
        """After a link problem: resume automatically only within the time window and with an
        unambiguous device."""
        lost = time.monotonic() - self.link_lost_at if self.link_lost_at is not None else 0.0
        self.link_lost_at = None
        window = self.cfg.auto_resume_window_s
        if self.ambiguous_port:
            self.identity_ok = False
            if self.printing:
                self.paused, self.pause_reason = True, "identity"
            self._log(
                _(
                    "Connection back - {info}; several identical USB adapters, printer not unique. "
                    "Print stays paused until you confirm the printer (Resume), then the line counter is checked"
                ).format(info=info),
                "err",
            )
        elif lost > window:
            if self.printing and not self.paused:
                self.paused, self.pause_reason = True, "link"
            self._log(
                _("Connection back after {s:.0f} s - {info}; disturbed longer than {w:g} s, print stays paused").format(
                    s=lost, info=info, w=window
                ),
                "err",
            )
        elif self.paused and self.pause_reason == "link":
            self.paused, self.pause_reason = False, ""
            self._log(
                _("Connection back after {s:.0f} s - {info}, resumed automatically").format(s=lost, info=info), "info"
            )
        elif self.paused:
            self._log(
                _("Connection back after {s:.0f} s - {info}; print stays paused").format(s=lost, info=info), "info"
            )
        else:
            self._log(_("Connection back after {s:.0f} s - {info}, print continues").format(s=lost, info=info), "info")
        self._state()

    # ---------------- Deadlines ----------------
    def _on_timeout(self, p: Pending) -> None:
        if p.kind == "poll":
            self.pending = None
            return
        if p.kind == "ident":
            if p.tries + 1 < IDENT_TRIES:
                p.tries += 1
                p.t = time.monotonic()
                self._write("M115")
            else:
                # busy (e.g. waiting for the bed to heat) - keep "not yet known", try again in 5 s
                self.pending = None
                self._ident_retry_at = time.monotonic() + 5.0
                self._log(_("No reply to M115 yet (printer busy?) - trying again"), "info")
            return
        if p.kind == "heatcheck":
            self.pending = None
            self._heat_retry(_("no reply to the target query"))
            return
        if p.kind == "reset":
            if p.tries < 5:
                p.tries += 1
                p.t = time.monotonic()
                self._write("M110 N0")
            else:
                self._abort_job(_("Print not started - the printer does not confirm the line counter reset (M110 N0)"))
            return
        if p.kind == "resync":
            if p.tries < 10:
                p.tries += 1
                p.t = time.monotonic()
                self._write("M27")
            else:
                where = _("after reconnecting") if p.origin == "reconnect" else _("before resuming")
                self._sync_error(_("no reply to M27 {where}").format(where=where))
            return
        if p.kind in ("print", "probe"):
            if not self.printing:
                self.pending = None  # job ended: no more queries/repeats
                return
            silent = time.monotonic() - self.last_rx
            if silent > self.cfg.stall_after_s:
                # no reply at all: USB problem. Wait, resume automatically within the window.
                if self.link_lost_at is None:
                    self.link_lost_at = self.last_rx
                    self._log(
                        _(
                            "No reply from the printer for {s:.0f} s - waiting for the connection "
                            "(resumes automatically within {w:g} s)"
                        ).format(s=silent, w=self.cfg.auto_resume_window_s),
                        "err",
                    )
                if silent > self.cfg.auto_resume_window_s and not self.paused:
                    self._log(_("Connection disturbed for too long - print paused"), "err")
                    self.paused, self.pause_reason = True, "link"
                    self._state()
                self.pending = Pending(p.cmd, "probe", p.idx, t=time.monotonic() + 1.6, first=p.first, tries=p.tries)
                self._write("M27")
                return
            if p.tries >= 15:
                # idx stays (= sent lines); the M27 check on resume clarifies the state
                self._sync_error(_("line N{n} cannot be clarified").format(n=p.idx + 1))
                return
            # ack lost/mangled: ask which line arrived last
            self.pending = Pending(p.cmd, "probe", p.idx, first=p.first, tries=p.tries + 1)
            self._write("M27")
            return
        # manual
        if p.tries < 4 and self._resend_safe(p.cmd):
            p.tries += 1
            p.t = time.monotonic()
            self._write(p.cmd)
            return
        if p.tries < 4:
            if p.tries == 0:
                self._log(_("no reply to '{cmd}' - waiting (not repeatable)").format(cmd=p.cmd), "err")
            p.tries += 1
            p.t = time.monotonic()
            return
        self._log(_("no reply to '{cmd}' - continuing").format(cmd=p.cmd), "err")
        self.pending = None
