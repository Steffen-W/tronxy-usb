"""Minimal USB print control for Tronxy printers with Chitu firmware (PySide6 GUI)."""

import signal
import sys
import time
from collections.abc import Callable
from pathlib import Path

import serial
from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QCloseEvent, QDesktopServices, QDragEnterEvent, QDropEvent, QFont, QMouseEvent, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from . import PROJECT_URL, __version__, config, profiles
from .i18n import _
from .link import CH340_VID, PrinterLink, clean_gcode, find_ports, fix_for_chitu, list_ports
from .sysutil import SleepInhibitor

GCODE_EXT = (".gcode", ".gco", ".g")
ISSUES_URL = PROJECT_URL + "/issues"
KEEP_LOGS = 10


class Bridge(QObject):
    """Passes callbacks from the serial thread to the GUI thread (queued signals)."""

    log = Signal(str, str)
    temp = Signal(float, float, float, float)
    pos = Signal(float, float, float)
    progress = Signal(int, int, object)
    state = Signal(bool, bool, bool)


class DropLabel(QLabel):
    """Drop zone that also opens the file dialog when clicked."""

    clicked = Signal()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        self.clicked.emit()


def new_log_path() -> Path:
    """Fresh diagnostic log file; keeps only the newest KEEP_LOGS files."""
    config.LOG_DIR.mkdir(parents=True, exist_ok=True)
    old = sorted(config.LOG_DIR.glob("tronxy-usb-*.log"))
    for f in old[: max(0, len(old) - (KEEP_LOGS - 1))]:
        try:
            f.unlink()
        except OSError:
            pass
    return config.LOG_DIR / time.strftime("tronxy-usb-%Y%m%d-%H%M%S.log")


class Main(QWidget):
    def __init__(self, cfg: config.Config, notes: list[str] | None = None):
        super().__init__()
        self.cfg = cfg
        self.state = config.load_state()
        self.setAcceptDrops(True)
        self.bridge = Bridge()
        self.link = PrinterLink(
            self.cfg,
            on_log=self.bridge.log.emit,
            on_temp=self.bridge.temp.emit,
            on_pos=self.bridge.pos.emit,
            on_progress=self.bridge.progress.emit,
            on_state=self.bridge.state.emit,
        )
        self.gcode: list[str] = []
        self.gcode_name = ""
        self.est_s: int | None = None
        self.t_start: float | None = None
        self.nozzle_now = 0.0
        self.inhibitor = SleepInhibitor()
        # target position {"X":..,"Y":..,"Z":..}; M114 only reports the live position
        self.tpos: dict[str, float] | None = None
        self._z: float | None = None
        self._was_connected = False
        self._disconnecting = False
        self._identity_asked = False

        self._build_ui()
        self._update_title()
        self.bridge.log.connect(self.on_log)
        self.bridge.temp.connect(self.on_temp)
        self.bridge.pos.connect(self.on_pos)
        self.bridge.progress.connect(self.on_progress)
        self.bridge.state.connect(self.on_state)
        self.on_state(False, False, False)
        for n in notes or []:
            self.on_log(n, "info")

        self.clock = QTimer(self)
        self.clock.timeout.connect(self.update_times)
        self.clock.start(1000)

    # ================= UI =================
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)

        # --- printer model + connection
        row = QHBoxLayout()
        self.profile_cb = QComboBox()
        for p in profiles.PROFILES.values():
            self.profile_cb.addItem(p.name + ("" if p.tested else "  " + _("(untested)")), p.key)
        self.profile_cb.setCurrentIndex(max(0, self.profile_cb.findData(self.cfg.profile)))
        self.profile_cb.currentIndexChanged.connect(self.change_profile)
        self.port_cb = QComboBox()
        self.port_cb.setMinimumWidth(240)
        self.baud_cb = QComboBox()
        self.baud_cb.addItems(["115200", "250000", "57600"])
        self.baud_cb.setCurrentText(str(self.cfg.baudrate))
        btn_ref = QPushButton("↻")
        btn_ref.setFixedWidth(32)
        btn_ref.setToolTip(_("Refresh port list"))
        btn_ref.clicked.connect(self.refresh_ports)
        self.btn_conn = QPushButton(_("Connect"))
        self.btn_conn.clicked.connect(self.toggle_connect)
        self.lbl_state = QLabel()
        for w in (
            QLabel(_("Printer")),
            self.profile_cb,
            QLabel(_("Port")),
            self.port_cb,
            btn_ref,
            QLabel(_("Baud")),
            self.baud_cb,
            self.btn_conn,
            self.lbl_state,
        ):
            row.addWidget(w)
        row.addStretch()
        root.addLayout(row)

        mid = QHBoxLayout()
        root.addLayout(mid)

        # --- temperatures
        g = QGroupBox(_("Temperature"))
        tl = QGridLayout(g)
        big = QFont()
        big.setPointSize(13)
        big.setBold(True)
        self.lbl_noz = QLabel("–")
        self.lbl_bed = QLabel("–")
        for lb in (self.lbl_noz, self.lbl_bed):
            lb.setFont(big)
            lb.setMinimumWidth(120)
        self.sp_noz = QSpinBox()
        self.sp_noz.setRange(0, 280)
        self.sp_bed = QSpinBox()
        self.sp_bed.setRange(0, 120)
        b_noz = QPushButton(_("Set"))
        b_noz.clicked.connect(lambda: self.link.send(f"M104 S{self.sp_noz.value()}"))
        b_bed = QPushButton(_("Set"))
        b_bed.clicked.connect(lambda: self.link.send(f"M140 S{self.sp_bed.value()}"))
        b_noz0 = QPushButton(_("Off"))
        b_noz0.clicked.connect(lambda: self.link.send("M104 S0"))
        b_bed0 = QPushButton(_("Off"))
        b_bed0.clicked.connect(lambda: self.link.send("M140 S0"))
        tl.addWidget(QLabel(_("Nozzle")), 0, 0)
        tl.addWidget(self.lbl_noz, 0, 1)
        tl.addWidget(self.sp_noz, 0, 2)
        tl.addWidget(b_noz, 0, 3)
        tl.addWidget(b_noz0, 0, 4)
        tl.addWidget(QLabel(_("Bed")), 1, 0)
        tl.addWidget(self.lbl_bed, 1, 1)
        tl.addWidget(self.sp_bed, 1, 2)
        tl.addWidget(b_bed, 1, 3)
        tl.addWidget(b_bed0, 1, 4)
        self.preset_cb = QComboBox()
        self.preset_cb.addItems(list(self.cfg.presets.keys()))
        b_pre = QPushButton(_("Preheat"))
        b_pre.clicked.connect(self.apply_preset)
        b_pre.setEnabled(bool(self.cfg.presets))  # nothing to preheat without presets
        b_all0 = QPushButton(_("All off"))
        b_all0.clicked.connect(lambda: self.link.send("M104 S0", "M140 S0"))
        tl.addWidget(self.preset_cb, 2, 0, 1, 2)
        tl.addWidget(b_pre, 2, 2, 1, 2)
        tl.addWidget(b_all0, 2, 4)
        self.cb_fan = QCheckBox(_("Fan"))
        self.cb_fan.toggled.connect(lambda on: self.link.send("M106 S255" if on else "M107"))
        tl.addWidget(self.cb_fan, 3, 0, 1, 2)
        self.temp_box = g
        mid.addWidget(g)

        # --- motion
        g = QGroupBox(_("Move"))
        ml = QGridLayout(g)

        def jb(text: str, fn: Callable[[], object], tip: str = "") -> QPushButton:
            b = QPushButton(text)
            b.setFixedSize(54, 40)
            b.clicked.connect(fn)
            if tip:
                b.setToolTip(tip)
            return b

        ml.addWidget(jb("Y+", lambda: self.jog("Y", 1)), 0, 1)
        ml.addWidget(jb("X−", lambda: self.jog("X", -1)), 1, 0)
        ml.addWidget(jb("⌂", lambda: self.home(""), _("Home all axes")), 1, 1)
        ml.addWidget(jb("X+", lambda: self.jog("X", 1)), 1, 2)
        ml.addWidget(jb("Y−", lambda: self.jog("Y", -1)), 2, 1)
        ml.addWidget(jb("Z+", lambda: self.jog("Z", 1)), 0, 4)
        ml.addWidget(jb("Z−", lambda: self.jog("Z", -1)), 2, 4)
        ml.addWidget(jb("E+", self.extrude_fn(1), _("Extrude")), 0, 5)
        ml.addWidget(jb("E−", self.extrude_fn(-1), _("Retract")), 2, 5)
        steps = QHBoxLayout()
        self.step_grp = QButtonGroup(self)
        for i, s in enumerate(self.cfg.jog_steps_mm):
            rb = QRadioButton(f"{s:g}")
            self.step_grp.addButton(rb, i)
            steps.addWidget(rb)
            if i == min(1, len(self.cfg.jog_steps_mm) - 1):
                rb.setChecked(True)
        steps.addWidget(QLabel("mm"))
        ml.addLayout(steps, 3, 0, 1, 6)
        hl = QHBoxLayout()

        def home_axis(axis: str) -> Callable[[], None]:
            return lambda: self.home(axis)

        for ax in ("X", "Y", "Z"):
            hl.addWidget(jb(f"⌂{ax}", home_axis(ax), _("Home {axis}").format(axis=ax)))
        bm = QPushButton(_("Motors off"))
        bm.clicked.connect(self.motors_off)
        hl.addWidget(bm)
        ml.addLayout(hl, 4, 0, 1, 6)
        self.lbl_pos = QLabel("X –  Y –  Z –")
        ml.addWidget(self.lbl_pos, 5, 0, 1, 6)
        self.move_box = g
        mid.addWidget(g)

        # --- print
        g = QGroupBox(_("Print"))
        pl = QVBoxLayout(g)
        self.drop = DropLabel(_("Drop G-code here\nor click to open"))
        self.drop.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.drop.setMinimumSize(300, 80)
        self.drop.setWordWrap(True)
        self.drop.setStyleSheet("border: 2px dashed #888; border-radius: 6px; padding: 8px;")
        self.drop.clicked.connect(self.open_dialog)
        pl.addWidget(self.drop)
        bl = QHBoxLayout()
        self.btn_start = QPushButton("▶ " + _("Start"))
        self.btn_start.clicked.connect(self.start_print)
        self.btn_pause = QPushButton("⏸ " + _("Pause"))
        self.btn_pause.clicked.connect(self.toggle_pause)
        self.btn_stop = QPushButton("■ " + _("Stop"))
        self.btn_stop.clicked.connect(self.stop_print)
        for b in (self.btn_start, self.btn_pause, self.btn_stop):
            b.setMinimumHeight(36)
            bl.addWidget(b)
        pl.addLayout(bl)
        self.prog = QProgressBar()
        pl.addWidget(self.prog)
        self.lbl_time = QLabel("")
        pl.addWidget(self.lbl_time)
        self.btn_estop = QPushButton(_("EMERGENCY STOP (M112)"))
        self.btn_estop.setStyleSheet(
            "QPushButton{background:#c62828; color:white; font-weight:bold;}"
            "QPushButton:disabled{background:#e0b4b4; color:#f5f5f5;}"
        )
        self.btn_estop.clicked.connect(self.link.emergency)
        pl.addWidget(self.btn_estop)
        mid.addWidget(g)

        # --- console
        self.console = QPlainTextEdit()
        self.console.setReadOnly(True)
        self.console.setMaximumBlockCount(1000)
        self.console.setFont(QFont("monospace", 9))
        root.addWidget(self.console, 1)
        cl = QHBoxLayout()
        self.cmd = QLineEdit()
        self.cmd.setPlaceholderText(_("Send G-code, e.g. M114"))
        self.cmd.returnPressed.connect(self.send_cmd)
        self.cb_verbose = QCheckBox(_("Show print lines"))
        self.cb_rawlog = QCheckBox(_("Diagnostic log"))
        self.cb_rawlog.setChecked(self.cfg.raw_log)
        self.cb_rawlog.setToolTip(_("Records all serial traffic of the next connection - helpful for bug reports"))
        b_logs = QPushButton(_("Logs …"))
        b_logs.setToolTip(str(config.LOG_DIR))
        b_logs.clicked.connect(self.open_logs)
        for extra in (self.cb_verbose, self.cb_rawlog, b_logs):
            cl.addWidget(extra)
        cl.insertWidget(0, self.cmd, 1)
        root.addLayout(cl)
        self.refresh_ports()

    def _update_title(self) -> None:
        p = profiles.get(self.cfg.profile)
        self.setWindowTitle(f"tronxy-usb {__version__} – {p.name}")

    # ================= printer model =================
    def change_profile(self) -> None:
        key = self.profile_cb.currentData()
        if not key or key == self.cfg.profile:
            return
        if self.link.printing:
            self.profile_cb.setCurrentIndex(self.profile_cb.findData(self.cfg.profile))
            return
        self.cfg.profile = key
        try:
            config.save_values(profile=key)
        except (OSError, config.ConfigError) as e:
            self.on_log(_("Could not save the setting: {error}").format(error=e), "err")
        self._update_title()
        self.tpos = None
        self.warn_untested()

    def warn_untested(self) -> None:
        p = profiles.get(self.cfg.profile)
        if p.tested or self.state.get("warned_profile") == p.key:
            return
        self.state["warned_profile"] = p.key
        config.save_state(self.state)
        QMessageBox.information(
            self,
            "tronxy-usb",
            _(
                'The profile "{name}" has not been tested on real hardware yet. Please check the build volume '
                "({x:g} × {y:g} × {z:g} mm) and report your experience:\n{url}"
            ).format(name=p.name, x=self.cfg.bed["x"], y=self.cfg.bed["y"], z=self.cfg.bed["z"], url=ISSUES_URL),
        )

    # ================= connection =================
    def refresh_ports(self) -> None:
        """Preselect a port only if it is unambiguous - otherwise the user chooses explicitly,
        so "Connect" never opens some other device by accident."""
        self.port_cb.clear()
        self.port_cb.addItem(_("– select port –"), None)
        for dev, desc in find_ports():
            self.port_cb.addItem(desc, dev)
        if self.cfg.port != "auto":
            i = self.port_cb.findData(self.cfg.port)
            if i < 0:
                self.on_log(
                    _("Configured port {port} not found - please select a port").format(port=self.cfg.port), "err"
                )
            self.port_cb.setCurrentIndex(max(i, 0))
            return
        ch340 = [dev for dev, ident in list_ports().items() if ident[0] == CH340_VID]
        self.port_cb.setCurrentIndex(self.port_cb.findData(ch340[0]) if len(ch340) == 1 else 0)

    def toggle_connect(self) -> None:
        if self.link.connected:
            if self.link.printing and not self.ask(_("A print is running. Really disconnect?")):
                return
            self.shutdown()
            return
        port = self.port_cb.currentData()
        if not port:
            self.on_log(_("No serial port found") if self.port_cb.count() <= 1 else _("Please select a port"), "err")
            return
        self._disconnecting = False
        log_path = new_log_path() if self.cb_rawlog.isChecked() else None
        try:
            self.link.connect(port, int(self.baud_cb.currentText()), log_path)
        except (serial.SerialException, OSError, RuntimeError, ValueError) as e:
            self.on_log(_("Connecting failed: {error}").format(error=e), "err")
            return
        self.on_log(_("Connected to {port}").format(port=port), "info")
        if log_path:
            self.on_log(_("Diagnostic log: {file}").format(file=log_path), "info")
        self.tpos = None
        self.link.send("G90", "M114")

    def shutdown(self) -> None:
        """Switch the heaters off with confirmation - also without a print (after preheating or a
        G-code without heater-off) - and disconnect."""
        self._disconnecting = True
        started = self.link.switch_heaters_off()  # stops a running print first
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            self.link.disconnect(drain_s=10.0 if started else 2.0)
        finally:
            QApplication.restoreOverrideCursor()
        if self.link.heat_state == "confirmed":
            self.on_log(_("Shutdown confirmed (nozzle and bed target = 0)"), "info")
        else:
            self.warn_heaters_unconfirmed()
        self.inhibitor.stop()

    def ask_identity(self) -> None:
        """Idle reconnect to an ambiguous adapter: same printer? Otherwise disconnect without
        sending anything (not even heater commands) to a possibly different printer."""
        if not self.link.connected or self.link.identity_ok:
            return
        if self.ask(
            _(
                "Several identical USB adapters are connected, so the printer could not be identified after "
                "reconnecting.\nIs the connected device the same printer ({port})?"
            ).format(port=self.link.port)
        ):
            self.link.confirm_identity()
            return
        self._disconnecting = True
        self.link.disconnect()
        if self.heaters_maybe_on():
            self.warn_heaters_unconfirmed()

    def heaters_maybe_on(self) -> bool:
        """A heating command was sent (or targets > 0 were reported) and no dedicated check has
        confirmed both targets = 0 since - the last reported value alone is not enough."""
        return self.link.heat_maybe_on

    def warn_heaters_unconfirmed(self) -> None:
        self.on_log(_("Shutdown NOT confirmed"), "err")
        QMessageBox.warning(
            self,
            "tronxy-usb",
            _("The printer did not confirm that nozzle and bed are off.\nPlease check at the printer!"),
        )

    def open_logs(self) -> None:
        config.LOG_DIR.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(config.LOG_DIR)))

    # ================= motion / temperature =================
    def step(self) -> float:
        return self.cfg.jog_steps_mm[max(0, self.step_grp.checkedId())]

    def jog(self, axis: str, sign: int) -> None:
        # Absolute instead of relative: Chitu loses bytes during moves, absolute commands
        # can safely be repeated.
        if self.tpos is None:
            self.on_log(_("Position not known yet - reading M114, please click again"), "err")
            self.link.send("G90", "M114")
            return
        lo = -5.0 if axis == "Z" else 0.0
        hi = float(self.cfg.bed[axis.lower()])
        target = min(hi, max(lo, self.tpos[axis] + sign * self.step()))
        if target == self.tpos[axis]:
            self.on_log(_("{axis} at the limit ({value:g} mm)").format(axis=axis, value=target), "err")
            return
        f = self.cfg.feedrate_mm_min["z" if axis == "Z" else "xy"]
        if self.link.move_to(axis, target, f):
            self.tpos[axis] = target
            self.show_target()

    def home(self, axes: str) -> None:
        # Chitu rejects "G28 X" ("sd cmd error") and expects "G28 X0".
        # Tronxy parks by itself after G28 (measured: X50 Y40 Z4.2) -> read the position with
        # M114 instead of assuming 0 (M114 only runs after the ok of G28).
        if self.link.send(f"G28 {axes}0" if axes else "G28", "G90", "M114"):
            self.tpos = None
            self.lbl_pos.setText(_("Homing …"))

    def motors_off(self) -> None:
        self.link.send("M84")
        self.tpos = None
        self.on_log(_("Motors off - position unknown, please home first (⌂)"), "info")
        self.lbl_pos.setText(_("Position unknown"))

    def show_target(self) -> None:
        p = self.tpos
        if p is None:
            return
        self.lbl_pos.setText(_("Target  X {x:.1f}   Y {y:.1f}   Z {z:.2f}").format(x=p["X"], y=p["Y"], z=p["Z"]))

    def extrude_fn(self, sign: int) -> Callable[[], None]:
        def fn() -> None:
            if self.nozzle_now < self.cfg.min_extrude_temp:
                self.on_log(_("Nozzle too cold to extrude (< {t} °C)").format(t=self.cfg.min_extrude_temp), "err")
                return
            mm = self.cfg.extrude_mm * sign
            # absolute after G92 E0 -> repeatable without double extrusion
            self.link.send("M82", "G92 E0", f"G1 E{mm:g} F{self.cfg.feedrate_mm_min['e']}")

        return fn

    def apply_preset(self) -> None:
        if self.preset_cb.currentText() not in self.cfg.presets:
            return
        p = self.cfg.presets[self.preset_cb.currentText()]
        self.sp_noz.setValue(p["nozzle"])
        self.sp_bed.setValue(p["bed"])
        self.link.send(f"M140 S{p['bed']}", f"M104 S{p['nozzle']}")

    def send_cmd(self) -> None:
        t = self.cmd.text().strip()
        if t and self.link.send_console(t):
            self.cmd.clear()

    # ================= print =================
    def dragEnterEvent(self, e: QDragEnterEvent) -> None:
        if e.mimeData().hasUrls() and any(u.toLocalFile().lower().endswith(GCODE_EXT) for u in e.mimeData().urls()):
            e.acceptProposedAction()

    def dropEvent(self, e: QDropEvent) -> None:
        for u in e.mimeData().urls():
            p = u.toLocalFile()
            if p.lower().endswith(GCODE_EXT):
                self.load_file(p)
                break

    def open_dialog(self) -> None:
        if self.link.printing:
            return
        p, _filter = QFileDialog.getOpenFileName(
            self,
            _("Open G-code"),
            self.state.get("last_dir") or str(Path.home()),
            _("G-code (*.gcode *.gco *.g);;All files (*)"),
        )
        if p:
            self.load_file(p)

    def load_file(self, path: str) -> None:
        if self.link.printing:
            self.on_log(_("No file can be loaded while printing"), "err")
            return
        try:
            text = Path(path).read_text(errors="replace")
        except OSError as e:
            self.on_log(_("Cannot read file: {error}").format(error=e), "err")
            QMessageBox.warning(self, "tronxy-usb", _("Cannot read file:\n{error}").format(error=e))
            return
        gcode, notes = fix_for_chitu(clean_gcode(text))
        if not gcode:
            self.on_log(_("No G-code commands in {file}").format(file=path), "err")
            return
        self.gcode = gcode
        for n in notes:
            self.on_log(n, "err")
        self.gcode_name = Path(path).name
        self.est_s = None
        for line in text.splitlines()[:50]:
            if line.startswith(";TIME:"):
                try:
                    self.est_s = int(float(line[6:]))
                except ValueError:
                    pass
        est = _(", estimated {t}").format(t=fmt(self.est_s)) if self.est_s else ""
        name = self.gcode_name if len(self.gcode_name) <= 28 else self.gcode_name[:12] + "…" + self.gcode_name[-15:]
        self.drop.setText(_("{name}\n{n} commands{est}").format(name=name, n=len(self.gcode), est=est))
        self.drop.setToolTip(path)
        self.prog.setValue(0)
        self.state["last_dir"] = str(Path(path).parent)
        config.save_state(self.state)
        self.on_log(_("Loaded: {file}").format(file=path), "info")
        self.on_state(self.link.connected, self.link.printing, self.link.paused)

    def start_print(self) -> None:
        if not self.gcode:
            return
        if self.link.start_print(self.gcode):
            self.t_start = time.time()
            self.prog.setMaximum(len(self.gcode))
            if self.cfg.inhibit_sleep_while_printing:
                self.inhibitor.start(_("3D print running"))

    def toggle_pause(self) -> None:
        if not self.link.paused:
            self.link.pause()
        elif self.link.pause_reason == "identity":
            if self.ask(
                _(
                    "Several identical USB adapters are connected, so the printer could not be identified after "
                    "reconnecting.\nIs the connected device the same printer ({port})?"
                ).format(port=self.link.port)
            ):
                self.link.resume(confirm_identity=True)
        else:
            self.link.resume()

    def stop_print(self) -> None:
        if self.ask(_("Abort the print? Heaters will be switched off.")):
            self.link.stop()

    # ================= signals =================
    def on_log(self, text: str, kind: str) -> None:
        if kind == "tx" and self.link.printing and not self.cb_verbose.isChecked() and text.startswith("N"):
            return
        prefix = {"tx": "> ", "rx": "< ", "info": "• ", "err": "! "}.get(kind, "")
        self.console.appendPlainText(time.strftime("%H:%M:%S ") + prefix + text)
        self.console.moveCursor(QTextCursor.MoveOperation.End)

    def on_temp(self, t: float, ts: float, b: float, bs: float) -> None:
        self.nozzle_now = t
        self.lbl_noz.setText(f"{t:.0f} / {ts:.0f} °C")
        self.lbl_bed.setText(f"{b:.0f} / {bs:.0f} °C")

    def on_pos(self, x: float, y: float, z: float) -> None:
        if self.tpos is None and not self.link.printing:
            self.tpos = {"X": x, "Y": y, "Z": z}
        self.lbl_pos.setText(f"X {x:.1f}   Y {y:.1f}   Z {z:.2f}")

    def on_progress(self, i: int, n: int, z: float | None) -> None:
        self.prog.setMaximum(max(1, n))
        self.prog.setValue(i)
        self._z = z

    def update_times(self) -> None:
        if not (self.link.printing and self.t_start):
            return
        el = time.time() - self.t_start
        n = max(1, self.prog.maximum())
        frac = self.prog.value() / n
        if self.est_s:
            rest = max(0, self.est_s * (1 - frac))
        elif frac > 0.02:
            rest = el / frac - el
        else:
            rest = None
        ztxt = f"   Z {self._z:.2f}" if self._z is not None else ""
        self.lbl_time.setText(
            _("{pct:.1f} %   elapsed {el}   remaining ~{rest}").format(pct=frac * 100, el=fmt(el), rest=fmt(rest))
            + ztxt
        )

    def on_state(self, conn: bool, printing: bool, paused: bool) -> None:
        link = self.link
        self.btn_conn.setText(_("Disconnect") if conn else _("Connect"))
        self.port_cb.setEnabled(not conn)
        self.baud_cb.setEnabled(not conn)
        self.cb_rawlog.setEnabled(not conn)
        self.profile_cb.setEnabled(not printing)
        reason = {
            "link": _(" (connection)"),
            "sync": _(" (check line counter)"),
            "rejected": _(" (line rejected - please stop)"),
            "identity": _(" (confirm printer)"),
        }.get(link.pause_reason, "")
        if not conn:
            st, col = _("disconnected"), "#888"
        elif link.heat_state == "pending":
            st, col = _("switching off …"), "#e69100"
        elif link.estopped:
            st = (
                _("EMERGENCY STOP sent - switch printer off/on, reconnect")
                if link.estop_sent
                else _("EMERGENCY STOP NOT sent - switch the printer off at the mains!")
            )
            col = "#c62828"
        elif link.reconnecting:
            st = _("reconnecting … – heaters may be on!") if self.heaters_maybe_on() else _("reconnecting …")
            col = "#c62828"
        elif not link.identity_ok and not printing:
            st, col = _("confirm printer"), "#c62828"
        elif printing:
            st, col = (_("paused") + reason, "#e69100") if paused else (_("printing"), "#2e7d32")
        elif not link.firmware:
            st, col = _("detecting firmware …"), "#1565c0"
        elif not link.print_allowed():
            st, col = _("ready (printing disabled: {fw} firmware)").format(fw=link.firmware), "#e69100"
        else:
            st, col = _("ready"), "#1565c0"
        self.lbl_state.setText(f"● {st}")
        self.lbl_state.setStyleSheet(f"color:{col}; font-weight:bold;")
        usable = conn and not link.estopped and not link.reconnecting and link.identity_ok
        if self._was_connected and not conn and not self._disconnecting and self.heaters_maybe_on():
            # connection lost for good (not by the user): the heaters cannot be confirmed off
            self._was_connected = False
            self.warn_heaters_unconfirmed()
        self._was_connected = conn
        if conn and not link.identity_ok and not printing and not self._identity_asked:
            self._identity_asked = True
            QTimer.singleShot(0, self.ask_identity)  # not inside the state update
        if link.identity_ok:
            self._identity_asked = False
        self.temp_box.setEnabled(usable)
        self.move_box.setEnabled(usable and (not printing))
        self.cmd.setEnabled(usable)
        self.btn_start.setEnabled(bool(self.gcode) and link.can_start())
        self.btn_start.setToolTip(
            "" if link.print_allowed() or not conn else _("Printing is only enabled for the verified Chitu firmware")
        )
        self.btn_pause.setEnabled(printing and not link.reconnecting)
        self.btn_pause.setText("▶ " + _("Resume") if paused else "⏸ " + _("Pause"))
        self.btn_stop.setEnabled(printing)
        self.btn_estop.setEnabled(conn)
        if printing:
            self.tpos = None
        else:
            self.inhibitor.stop()
            if self.t_start and conn:
                self.update_times()
            self.t_start = None

    # ================= helpers =================
    def ask(self, q: str) -> bool:
        return QMessageBox.question(self, "tronxy-usb", q) == QMessageBox.StandardButton.Yes

    def closeEvent(self, e: QCloseEvent) -> None:
        if self.link.printing and not self.ask(_("A print is running - closing the window aborts it. Close anyway?")):
            e.ignore()
            return
        if self.link.connected:
            self.shutdown()
        elif self.heaters_maybe_on():
            self.warn_heaters_unconfirmed()  # connection already lost
        self.inhibitor.stop()
        e.accept()


def fmt(s: float | None) -> str:
    if s is None:
        return "–"
    s = int(s)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def choose_profile(parent: QWidget | None = None) -> str | None:
    """First start: ask for the printer model."""
    items = [p.name + ("" if p.tested else "  " + _("(untested)")) for p in profiles.PROFILES.values()]
    keys = list(profiles.PROFILES)
    item, ok = QInputDialog.getItem(
        parent, "tronxy-usb", _("Which printer do you have?"), items, keys.index(profiles.DEFAULT_PROFILE), False
    )
    return keys[items.index(item)] if ok else None


def main(argv: list[str] | None = None) -> int:
    app = QApplication(sys.argv if argv is None else argv)
    try:
        notes = config.import_legacy()
        first_run = not config.exists()
        cfg = config.load()
    except config.ConfigError as e:
        QMessageBox.critical(None, "tronxy-usb", str(e))
        return 1
    if first_run:
        key = choose_profile()
        if key:
            cfg.profile = key
            config.save_values(profile=key)
    w = Main(cfg, notes)
    w.resize(1150, 650)
    w.show()
    w.warn_untested()
    # Ctrl+C in the terminal: close the window properly (shutdown, question while printing)
    # instead of a KeyboardInterrupt somewhere inside Qt.
    signal.signal(signal.SIGINT, lambda *_a: w.close())
    tick = QTimer()  # gives Python regular control so it notices SIGINT
    tick.start(300)
    tick.timeout.connect(lambda: None)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
