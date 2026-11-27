"""Tests for link.py against a simulated Chitu printer (pty).

Run:  python -m pytest -q

The simulator reproduces the quirks measured on a real Tronxy X5SA
(see docs/chitu-protocol.md): lost and fragmented acknowledgements, Resend
without ok, duplicates are executed, M27 reports the last received line.
"""

import contextlib
import os
import threading
import time
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any, cast

import pytest
import serial

pty = pytest.importorskip("pty", reason="printer simulator needs a pseudo terminal (pty)")
tty = pytest.importorskip("tty")

from tronxy_usb import link as printer_link
from tronxy_usb.config import Config
from tronxy_usb.link import PrinterLink, checksum, fix_for_chitu


class LoggedLink(PrinterLink):
    """PrinterLink that records its log messages as (kind, text)."""

    def __init__(self, cfg: Config) -> None:
        self.logs: list[tuple[str, str]] = []
        super().__init__(cfg, on_log=lambda text, kind: self.logs.append((kind, text)))


def null_serial() -> serial.Serial:
    """Stand-in for a serial port that swallows writes (tests without a port)."""
    return cast("serial.Serial", SimpleNamespace(write=lambda _data: None))


# ---------------------------------------------------------------- Simulator
class FakeChitu:
    def __init__(self) -> None:
        self.master, slave = pty.openpty()
        tty.setraw(slave)
        self.slave = slave
        self.path = os.ttyname(slave)
        self.last = 0
        self.received: list[str] = []  # executed print lines (text) or "DUP"
        self.commands: list[str] = []  # all unnumbered commands
        self.drop_ack: set[int] = set()  # the ack for these N gets lost
        self.lose_line: set[int] = set()  # these N never arrive (once)
        self.bad_checksum: set[int] = set()  # checksum error (once)
        self.glue: set[int] = set()  # ack as "Error:It's not printiok N:x"
        self.mute_until = 0.0  # until then nothing arrives, nothing goes out
        self.extra: list[str] = []  # extra output, once
        # how a received line is answered; tests replace it to simulate other firmware behaviour
        self.handle: Callable[[str], None] = self.respond
        self.line_delay = 0.005  # processing time per line (real Chitu: median ~20 ms)
        threading.Thread(target=self._run, daemon=True).start()

    def out(self, s: str) -> None:
        # after a test the fixture closes the pty; a late reply is then simply dropped
        with contextlib.suppress(OSError):
            os.write(self.master, s.encode())

    def _run(self) -> None:
        buf = b""
        while True:
            try:
                buf += os.read(self.master, 4096)
            except OSError:
                return
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                line = raw.decode().strip()
                if time.time() < self.mute_until:
                    continue
                for e in self.extra:
                    self.out(e)
                self.extra = []
                self.handle(line)

    def respond(self, line: str) -> None:
        """Default behaviour of the measured Chitu firmware."""
        if line.startswith("N"):
            body, cs = line.rsplit("*", 1)
            n = int(body.split()[0][1:])
            if n in self.lose_line:
                self.lose_line.discard(n)
                return
            if n in self.bad_checksum or int(cs) != checksum(body):
                self.bad_checksum.discard(n)
                self.out(f"Resend:{n}\r\n")
                return
            if n <= self.last:
                self.received.append("DUP")  # Chitu executes duplicates anyway
                self.out(f"ok duplicate line:{n}\r\nok N:{n}\r\n")
                return
            if n != self.last + 1:
                self.out(f"Resend:{self.last + 1}\r\n")
                return
            self.last = n
            self.received.append(body.split(" ", 1)[1])
            time.sleep(self.line_delay)
            if n in self.drop_ack:
                self.drop_ack.discard(n)
                return
            if n in self.glue:
                self.out(f"Error:It's not printiok N:{n}\r\n")
                return
            self.out(f"ok N:{n}\r\n")
            return
        self.commands.append(line)
        if line == "M115":
            self.out("ok CBD make it.Date:Nov 21 2019 Time:16:32:55\r\n")
        elif line == "M27":
            self.out(f"Error:It's not printing now!\r\nok N:{self.last}\r\n")
        elif line == "M105":
            self.out("ok T:25 /0 B:24 /0 @:0 B@:0\r\n")
        elif line == "M114":
            self.out("ok C: X:1.000000 Y:2.000000 Z:3.000000 E:0.000000\r\n")
        elif line.startswith("M110"):
            self.last = 0
            self.out("ok N:0\r\n")
        elif line == "M112":
            pass
        else:
            self.out(f"ok N:{self.last}\r\n")


def cfg(**kw: Any) -> Config:
    base: dict[str, Any] = {
        "poll_interval_s": 0.2,
        "poll_interval_printing_s": 0.3,
        "print_ok_timeout_s": 0.1,
        "probe_repeat_s": 0.2,
        "manual_ok_timeout_s": 0.5,
        "stall_after_s": 1.0,
        "auto_resume_window_s": 10,
        "reconnect_timeout_s": 10,
    }
    base.update(kw)
    return Config(**base)


_LINKS: list[PrinterLink] = []


@pytest.fixture
def fw(monkeypatch: pytest.MonkeyPatch) -> Iterator["FakeChitu"]:
    f = FakeChitu()
    monkeypatch.setattr(printer_link, "list_ports", lambda: {f.path: None})
    yield f
    # central cleanup - also when an assert fails
    while _LINKS:
        _LINKS.pop().disconnect()
    for fd in (f.master, f.slave):
        try:
            os.close(fd)  # also ends the simulator thread (os.read -> OSError)
        except OSError:
            pass


def make_link(fw: FakeChitu, **kw: Any) -> LoggedLink:
    link = LoggedLink(cfg(**kw))
    link.connect(fw.path, 115200)
    _LINKS.append(link)
    assert wait_for(lambda: link.firmware, 5)  # firmware detection (M115) before printing
    return link


def wait_for(cond: Callable[[], object], timeout: float = 15.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def job(n: int) -> list[str]:
    return [f"G1 X{i} Y{i} Z{i // 20 * 0.2:.1f}" for i in range(n)]


def replace_method(obj: object, name: str, fn: Callable[..., Any]) -> None:
    """Replace a method of one object to simulate a hardware fault."""
    setattr(obj, name, fn)  # deliberately patches a single instance


def port_of(link: PrinterLink) -> serial.Serial:
    assert link.ser is not None
    return link.ser


def cut_usb(link: PrinterLink) -> None:
    """USB drop-out as in the real log: the next read() raises SerialException."""
    ser = port_of(link)
    orig = ser.read

    def boom(*_a: Any) -> bytes:
        replace_method(ser, "read", orig)
        raise serial.SerialException("device reports readiness to read but returned no data")

    replace_method(ser, "read", boom)


# ---------------------------------------------------------------- printing
def test_print_in_order_despite_lost_and_mangled_acks(fw: FakeChitu) -> None:
    fw.drop_ack = {10, 40, 41}
    fw.glue = {20, 60}
    link = make_link(fw)
    lines = job(100)
    link.start_print(lines)
    assert wait_for(lambda: not link.printing)
    assert fw.received == lines  # complete, in order, no duplicate
    assert link.recovered >= 3
    link.disconnect()


def test_lost_line_is_resent_once_after_two_probes(fw: FakeChitu) -> None:
    fw.lose_line = {30}
    link = make_link(fw)
    lines = job(60)
    link.start_print(lines)
    assert wait_for(lambda: not link.printing)
    assert fw.received == lines
    assert any("N30 was missing" in t for _, t in link.logs)
    link.disconnect()


def test_checksum_error_triggers_resend(fw: FakeChitu) -> None:
    fw.bad_checksum = {15}
    link = make_link(fw)
    lines = job(40)
    link.start_print(lines)
    assert wait_for(lambda: not link.printing)
    assert fw.received == lines
    link.disconnect()


# ---------------------------------------------------------------- stop / emergency stop / disconnect
def test_stop_during_probe_sends_no_more_print_lines(fw: FakeChitu) -> None:
    fw.lose_line = {20}  # queries running for N20
    link = make_link(fw, probe_repeat_s=0.5)
    link.start_print(job(200))
    assert wait_for(lambda: link.pending is not None and link.pending.kind == "probe")
    link.stop()
    n_before = len(fw.received)
    time.sleep(2.0)
    assert len(fw.received) == n_before  # no print line after the stop
    assert "M104 S0" in fw.commands and "M140 S0" in fw.commands
    link.disconnect()


def test_disconnect_waits_until_heaters_off_are_acknowledged(fw: FakeChitu) -> None:
    link = make_link(fw)
    link.start_print(job(2000))
    time.sleep(0.3)
    link.stop()
    assert link.disconnect(drain_s=5) is True
    assert link.heat_state == "confirmed"
    assert fw.commands.index("M104 S0") < fw.commands.index("M140 S0")


def test_stop_then_disconnect_keeps_pending_shutdown(fw: FakeChitu) -> None:
    link = make_link(fw)
    link.start_print(job(2000))
    time.sleep(0.3)
    link.stop()
    link.stop()  # GUI: "Disconnect" calls stop() again
    assert link.disconnect(drain_s=5) is True
    assert "M104 S0" in fw.commands and "M140 S0" in fw.commands


def test_lost_heater_command_is_detected_and_resent(fw: FakeChitu) -> None:
    """M104 S0 gets lost, a late 'ok N:x' seems to ack it -> M105 shows target != 0."""
    link = make_link(fw)
    sent: list[str] = []
    orig = fw.handle

    def handle(line: str) -> None:
        sent.append(line)
        if line == "M104 S0" and sent.count("M104 S0") == 1:
            fw.out(f"ok N:{fw.last}\r\n")  # looks like an ack, but the command never arrived
            return
        if line == "M105":
            noz = 0 if sent.count("M104 S0") >= 2 else 200
            fw.out(f"ok T:190 /{noz} B:55 /0 @:0 B@:0\r\n")
            return
        orig(line)

    fw.handle = handle
    link.start_print(job(2000))
    time.sleep(0.3)
    link.stop()
    assert link.disconnect(drain_s=8) is True
    assert sent.count("M104 S0") == 2 and link.heat_state == "confirmed"


def test_unconfirmed_shutdown_is_reported(fw: FakeChitu) -> None:
    link = make_link(fw)
    orig = fw.handle
    fw.handle = lambda line: fw.out("ok T:190 /200 B:55 /60 @:0 B@:0\r\n") if line == "M105" else orig(line)
    link.start_print(job(2000))
    time.sleep(0.3)
    link.stop()
    assert link.disconnect(drain_s=8) is False
    assert link.heat_state == "unconfirmed"


def test_disconnect_reports_unconfirmed_when_printer_silent(fw: FakeChitu) -> None:
    link = make_link(fw)
    link.start_print(job(2000))
    time.sleep(0.3)
    fw.mute_until = time.time() + 10
    link.stop()
    assert link.disconnect(drain_s=1.0) is False


def test_emergency_sends_m112_and_nothing_afterwards(fw: FakeChitu) -> None:
    link = make_link(fw)
    link.start_print(job(2000))
    time.sleep(0.3)
    link.emergency()
    assert wait_for(lambda: "M112" in fw.commands, 3)
    n, c = len(fw.received), len(fw.commands)
    assert link.send_console("G1 X10") is False and link.move_to("X", 10, 3000) is False
    assert link.start_print(job(5)) is False and link.resume() is False
    time.sleep(1.5)  # no temperature queries either
    assert len(fw.received) == n and fw.commands[c - 1 :] == ["M112"]
    link.disconnect()


# ---------------------------------------------------------------- connection problems
def test_usb_cut_resumes_at_correct_line(fw: FakeChitu) -> None:
    link = make_link(fw)
    lines = job(300)
    link.start_print(lines)
    assert wait_for(lambda: len(fw.received) > 80)
    cut_usb(link)
    assert wait_for(lambda: not link.printing, 20)
    assert fw.received == lines
    assert any("print continues" in t for _, t in link.logs)
    link.disconnect()


def test_reconnect_with_ambiguous_adapters_stays_paused(fw: FakeChitu, monkeypatch: pytest.MonkeyPatch) -> None:
    link = make_link(fw)
    link.port_ident = (0x1A86, 0x7523, None, None)  # CH340 without serial number and USB path
    link.start_print(job(300))
    assert wait_for(lambda: len(fw.received) > 50)
    monkeypatch.setattr(
        printer_link,
        "list_ports",
        lambda: {fw.path: (0x1A86, 0x7523, None, None), "/dev/ttyUSB9": (0x1A86, 0x7523, None, None)},
    )
    cut_usb(link)
    assert wait_for(lambda: link.paused and link.pause_reason == "identity", 10)
    assert link.send("G1 X10") is False  # no commands until the printer is confirmed
    link.disconnect()


def test_usb_cut_longer_than_window_stays_paused(fw: FakeChitu, monkeypatch: pytest.MonkeyPatch) -> None:
    link = make_link(fw, auto_resume_window_s=1.0)
    link.start_print(job(300))
    assert wait_for(lambda: len(fw.received) > 50)
    gone_until = time.time() + 2.5  # port disappears for 2.5 s (> window of 1 s)
    monkeypatch.setattr(printer_link, "list_ports", lambda: {} if time.time() < gone_until else {fw.path: None})
    cut_usb(link)
    assert wait_for(lambda: link.paused and link.pause_reason == "link" and not link.reconnecting, 10)
    n = len(fw.received)
    time.sleep(1.0)
    assert len(fw.received) == n  # no automatic resume
    link.disconnect()


def test_firmware_reset_aborts_job_and_resume_is_refused(fw: FakeChitu) -> None:
    link = make_link(fw)
    link.start_print(job(300))
    assert wait_for(lambda: len(fw.received) > 80)
    fw.last = 0  # printer restarted
    cut_usb(link)
    assert wait_for(lambda: not link.printing, 10)
    assert any("firmware restarted" in t for _, t in link.logs)
    assert link.resume() is False
    link.disconnect()


def test_silence_within_window_continues_automatically(fw: FakeChitu) -> None:
    link = make_link(fw)
    lines = job(300)
    link.start_print(lines)
    assert wait_for(lambda: len(fw.received) > 50)
    fw.mute_until = time.time() + 2.0
    assert wait_for(lambda: not link.printing, 20)
    assert fw.received == lines
    link.disconnect()


def test_silence_beyond_window_pauses(fw: FakeChitu) -> None:
    link = make_link(fw, auto_resume_window_s=1.5)
    link.start_print(job(300))
    assert wait_for(lambda: len(fw.received) > 50)
    fw.mute_until = time.time() + 4.0
    assert wait_for(lambda: link.paused and link.pause_reason == "link", 10)
    time.sleep(3.5)
    assert link.paused  # stays paused even when the connection is back
    link.disconnect()


# ---------------------------------------------------------------- parser / state (no port)
def bare_link(**kw: Any) -> LoggedLink:
    return LoggedLink(cfg(**kw))


def test_garbage_does_not_kill_worker(fw: FakeChitu) -> None:
    fw.extra = ["T:.. B:25\r\n", "\xff\xfe garbage\r\n", "0 B:56 /55 @:0 B@:0\r\n"]
    link = make_link(fw)
    lines = job(30)
    link.start_print(lines)
    assert wait_for(lambda: not link.printing)
    assert fw.received == lines and link.running
    link.disconnect()


def test_late_print_ack_does_not_complete_temperature_poll() -> None:
    link = bare_link()
    link.pending = printer_link.Pending("M105", "poll")
    link._handle_rx("ok N:57")
    assert link.pending is not None
    link._handle_rx("ok T:25 /0 B:24 /0 @:0 B@:0")
    assert link.pending is None


def test_glued_ack_is_recognized_and_noise_hidden() -> None:
    link = bare_link()
    link.printing, link.lines, link.idx = True, job(2000), 1713
    link.pending = printer_link.Pending("G1 X1", "print", 1712)
    link._handle_rx("Error:It's not printiok N:1713")
    assert link.pending is None and link.last_acked == 1713
    assert not [t for k, t in link.logs if "not print" in t]


def test_implausible_resend_is_ignored() -> None:
    link = bare_link()
    link.printing, link.lines, link.idx, link.last_acked = True, job(100), 50, 49
    link._handle_rx("Resend:10")  # would execute confirmed lines twice
    assert link.idx == 50
    link._handle_rx("Resend:50")
    assert link.idx == 49


def test_ack_beyond_sent_line_is_sync_error() -> None:
    link = bare_link()
    link.printing, link.lines, link.idx = True, job(100), 10
    link.pending = printer_link.Pending("G1 X1", "print", 9)
    link._handle_rx("ok N:42")
    assert link.paused and link.pause_reason == "sync"


def test_pause_in_relative_mode_does_not_lift_and_restores_mode() -> None:
    link = bare_link()
    link.printing, link.cur_z = True, 2.0
    link._track_mode("G91")
    link.pause()
    link._plan_lift()
    assert link.prio.empty() and not link._lifted
    link.resume()
    assert link.prio.empty()  # nothing lifted -> nothing to lower
    link._track_mode("G90")
    link.cur_z = 2.0
    link.pause()
    link._plan_lift()
    link.resume()
    q = list(link.prio.queue)
    assert "G1 Z7.000 F600" in q and "G1 Z2.000 F600" in q


def run_lines(link: PrinterLink, lines: list[str]) -> None:
    """Send lines and confirm each (mode/Z only change on confirmation)."""
    link.printing, link.lines, link.idx = True, lines, 0
    link.ser = null_serial()
    for k in range(len(lines)):
        link.pending = None
        link._send_next(time.monotonic())
        link._ack(k)


def test_cur_z_follows_relative_moves() -> None:
    link = bare_link()
    run_lines(link, ["G91", "G1 Z0.2"])
    assert link.cur_z is None  # start unknown -> stays unknown
    link = bare_link()
    run_lines(link, ["G90", "G1 Z2", "G91", "G1 Z10", "G90"])
    assert link.cur_z == 12.0
    link.pause()
    link._plan_lift()
    link.resume()
    q = list(link.prio.queue)
    assert "G1 Z17.000 F600" in q and "G1 Z12.000 F600" in q
    link = bare_link()
    run_lines(link, ["G1 Z5", "G28"])
    assert link.cur_z is None  # Tronxy parks by itself after G28


def test_resume_after_sync_error_requires_plausible_counter() -> None:
    link = bare_link()
    link.printing, link.lines, link.idx, link.last_acked = True, job(100), 10, 9
    link._sync_error("Test")
    assert link.resume() is False and link.paused and link._resync_origin == "resume"
    link.pending = printer_link.Pending("M27", "resync", origin="resume")
    link._handle_rx("ok N:42")  # more than sent -> stays locked
    assert link.paused and link.pause_reason == "sync"
    link.resume()
    link.pending = printer_link.Pending("M27", "resync", origin="resume")
    link._handle_rx("ok N:10")  # plausible -> released, line 11 next
    assert not link.paused and link.idx == 10


def test_console_blocks_motion_while_printing() -> None:
    link = bare_link()
    link.printing = True
    assert link.send_console("G1 X10") is False
    assert link.send_console("G91") is False
    assert link.send_console("M104 S210") is True


def test_fix_for_chitu() -> None:
    lines, notes = fix_for_chitu(["M84 X Y Z E", "G28 X Y", "G28", "M84", "M84 X Y E", "M107"])
    assert lines == ["M84", "G28 X0 Y0", "G28", "M84", "M107"]  # M84 X Y E ausgelassen: Z bleibt bestromt
    assert notes[0].startswith("Adjusted") and notes[2].startswith("Left out")


def deadline_in(link: PrinterLink) -> float:
    """Seconds until the command in flight reaches its deadline."""
    assert link.pending is not None
    return link.pending.t + link._timeout_for(link.pending) - time.monotonic()


def test_wait_on_a_print_line_triggers_the_query_at_once() -> None:
    """Measured: 'wait' during a normal line means the ack got lost - holding off cost 5 s."""
    link = bare_link(long_cmd_timeout_s=5.0, print_ok_timeout_s=0.5)
    link.printing, link.lines, link.idx = True, job(10), 5
    link.pending = printer_link.Pending("G1 X1", "print", 4)
    link._handle_rx("wait")
    assert deadline_in(link) <= 0


def test_wait_during_homing_extends_the_deadline() -> None:
    link = bare_link(long_cmd_timeout_s=5.0)
    link.printing, link.lines, link.idx = True, ["G28"], 1
    link.pending = printer_link.Pending("G28", "print", 0, t=time.monotonic() - 4.0)
    link._handle_rx("wait")
    assert deadline_in(link) > 4.5


def test_lost_temperature_reply_does_not_hold_up_the_print() -> None:
    """Measured: a mangled M105 reply ('ok T:1057') caused 2.5 s stalls."""
    link = bare_link()
    link.printing = True
    link.pending = printer_link.Pending("M105", "poll")
    link._handle_rx("ok T:1057")  # mangled, not recognised as temperature
    assert link.pending is not None and deadline_in(link) <= printer_link.POLL_TIMEOUT_S


# ---------------------------------------------------------------- session reset, resync, shutdown, rejection
def test_emergency_then_reconnect_unlocks(fw: FakeChitu) -> None:
    link = make_link(fw)
    link.emergency()
    assert wait_for(lambda: "M112" in fw.commands, 3)
    link.disconnect()
    link.connect(fw.path, 115200)  # printer off/on, reconnect
    assert not link.estopped and link.send("M114")
    assert wait_for(lambda: "M114" in fw.commands, 3)


def test_emergency_blocks_requested_resync(fw: FakeChitu) -> None:
    link = make_link(fw)
    link.start_print(job(2000))
    time.sleep(0.3)
    link._resync_origin = "resume"  # e.g. "Resume" clicked just before
    link.emergency()
    assert wait_for(lambda: "M112" in fw.commands, 3)
    c = len(fw.commands)
    time.sleep(1.0)
    assert fw.commands[c - 1 :] == ["M112"]  # no M27 afterwards


def test_valid_m27_after_exhausted_probes_resumes() -> None:
    link = bare_link()
    link.printing, link.lines, link.idx, link.last_acked = True, job(20), 10, 9
    link.ser = null_serial()
    link.last_rx = time.monotonic()  # printer answers (no silence)
    link._on_timeout(printer_link.Pending("G1 X9", "probe", 9, tries=15))
    assert link.paused and link.pause_reason == "sync" and link.idx == 10
    link.resume()
    link.pending = printer_link.Pending("M27", "resync", origin=link._resync_origin)
    link._handle_rx("ok N:10")  # N10 had arrived after all
    assert not link.paused and link.idx == 10 and link.last_acked == 10


def test_resume_resync_clears_stale_link_loss() -> None:
    link = bare_link()
    link.printing, link.lines, link.idx, link.last_acked = True, job(20), 5, 5
    link.link_lost_at = time.monotonic() - 999  # old reconnect attempt without reply
    link.paused, link.pause_reason = True, "sync"
    link.pending = printer_link.Pending("M27", "resync", origin="resume")
    link._handle_rx("ok N:5")
    assert not link.paused and link.link_lost_at is None  # one click is enough


def test_stop_does_not_wait_behind_old_command(fw: FakeChitu) -> None:
    link = make_link(fw)
    link.start_print(job(2000))
    time.sleep(0.3)
    fw.mute_until = time.time() + 0.0
    link.pending = printer_link.Pending("G28", "manual")  # old command that was never answered
    t = time.time()
    link.stop()
    assert link.disconnect(drain_s=8) is True
    assert time.time() - t < 3


def test_lost_heatcheck_answer_ends_unconfirmed(fw: FakeChitu) -> None:
    link = make_link(fw, long_cmd_timeout_s=0.3)
    orig = fw.handle
    fw.handle = lambda line: None if line == "M105" else orig(line)
    link.start_print(job(2000))
    time.sleep(0.3)
    link.stop()
    assert link.disconnect(drain_s=8) is False
    assert link.heat_state == "unconfirmed"


def test_no_heating_or_start_while_shutdown_pending() -> None:
    link = bare_link()
    link.running, link.heat_state = True, "pending"
    assert link.send("M104 S200") is False and link.send("M140 S60") is False
    assert link.send("M104 S0") is True
    assert link.start_print(job(5)) is False


def test_rejected_print_line_pauses_and_is_not_repeated(fw: FakeChitu) -> None:
    link = make_link(fw)
    orig = fw.handle

    def handle(line: str) -> None:
        if line.startswith("N") and "M84 X Y E" in line:
            fw.out("//sd cmd error cnt:0 len:10 :M84 X Y E\r\nok\r\n")  # Chitu: rejected, not counted
            return
        orig(line)

    fw.handle = handle
    link.start_print(["G90", "G1 X1", "M84 X Y E", "G1 X2"])
    assert wait_for(lambda: link.paused and link.pause_reason == "rejected", 5)
    n = len(fw.received)
    time.sleep(1.0)
    assert len(fw.received) == n and link.resume() is False


def test_z_only_from_confirmed_lines() -> None:
    """Relative G1 Z10 gets lost and is resent: Z must only count once."""
    link = bare_link()
    link.printing, link.lines = True, ["G90", "G1 Z2", "G91", "G1 Z10", "G90"]
    link.ser = null_serial()
    for k in range(3):
        link.pending = None
        link._send_next(time.monotonic())
        link._ack(k)
    link.pending = None
    link._send_next(time.monotonic())  # G1 Z10 sent, ack missing
    assert link.cur_z == 2.0
    link.idx = 3  # M27: line was missing -> resend
    link.pending = None
    link._send_next(time.monotonic())
    link._ack(3)
    assert link.cur_z == 12.0


# ---------------------------------------------------------------- shutdown packet, pause lift, start reset, emergency stop
def test_unacknowledged_nozzle_off_does_not_block_bed_off(fw: FakeChitu) -> None:
    """Printer accepts M104 S0 but does not ack it: M140 S0 must still go out at once."""
    link = make_link(fw)
    orig = fw.handle

    def handle(line: str) -> None:
        if line == "M104 S0":
            fw.commands.append(line)
            return  # executed, but no ack
        if line == "M105":
            fw.out("ok T:190 /0 B:55 /0 @:0 B@:0\r\n")
            return
        orig(line)

    fw.handle = handle
    link.start_print(job(2000))
    time.sleep(0.3)
    t = time.time()
    link.stop()
    assert link.disconnect(drain_s=10) is True
    assert "M140 S0" in fw.commands and time.time() - t < 3


def test_pause_plans_lift_after_open_line_is_confirmed() -> None:
    link = bare_link()
    link.printing, link.lines = True, ["G90", "G1 Z2", "G1 Z12"]
    link.ser = null_serial()
    for k in range(2):
        link.pending = None
        link._send_next(time.monotonic())
        link._ack(k)
    link.pending = None
    link._send_next(time.monotonic())  # G1 Z12 in flight
    link.pause()
    assert link.prio.empty()  # nothing planned yet
    link._ack(2)  # printer confirms G1 Z12
    link._plan_lift()
    assert "G1 Z17.000 F600" in list(link.prio.queue)


def test_new_heating_invalidates_old_shutdown_confirmation() -> None:
    link = bare_link()
    link.running, link.heat_state = True, "confirmed"
    assert link.send("M140 S60")
    assert link.heat_state is None


def test_print_waits_for_confirmed_counter_reset(fw: FakeChitu) -> None:
    fw.last = 57  # old counter value in the firmware
    swallowed: list[str] = []
    orig = fw.handle

    def handle(line: str) -> None:
        if line == "M110 N0" and not swallowed:
            swallowed.append(line)  # first M110 gets lost
            fw.extra = ["ok N:57\r\n"]  # a late old ack arrives instead
            return
        orig(line)

    fw.handle = handle
    link = make_link(fw)
    lines = job(50)
    link.start_print(lines)
    assert wait_for(lambda: not link.printing, 15)
    assert fw.received == lines  # N1 only after confirmed N:0, no duplicates


def test_failed_emergency_write_stays_locked_and_retries(fw: FakeChitu) -> None:
    link = make_link(fw)
    real = port_of(link).write
    calls: list[bytes] = []

    def write(b: bytes) -> int | None:
        if b.startswith(b"M112") and not calls:
            calls.append(b)
            raise serial.SerialException("write failed")
        return real(b)

    replace_method(port_of(link), "write", write)
    link.emergency()
    assert wait_for(lambda: calls, 3)
    assert link.estopped and link.send("M114") is False
    assert wait_for(lambda: "M112" in fw.commands, 10)  # sent again after reconnecting
    assert link.estop_sent


# ---------------------------------------------------------------- reconnect during shutdown / start, lift height
def test_usb_cut_inside_heat_off_packet_is_resent(fw: FakeChitu) -> None:
    """USB drops between M104 S0 and M140 S0: the packet is sent again after reconnecting."""
    link = make_link(fw)
    link.start_print(job(2000))
    time.sleep(0.3)
    ser = port_of(link)
    real = ser.write
    state = {"cut": False}

    def write(b: bytes) -> int | None:
        if b.startswith(b"M140 S0") and not state["cut"]:
            state["cut"] = True
            raise serial.SerialException("USB gone")
        return real(b)

    replace_method(ser, "write", write)
    link.stop()
    assert link.disconnect(drain_s=10) is True
    assert fw.commands.count("M104 S0") >= 2 and "M140 S0" in fw.commands
    assert fw.commands.index("M140 S0") < fw.commands.index("M107")  # parking only after the shutdown


def test_wait_does_not_extend_heat_check(fw: FakeChitu) -> None:
    link = make_link(fw)
    orig = fw.handle
    fw.handle = lambda line: fw.out("wait\r\n") if line == "M105" else orig(line)  # only "wait", never targets
    link.start_print(job(2000))
    time.sleep(0.3)
    t = time.time()
    link.stop()
    assert link.disconnect(drain_s=10) is False
    assert link.heat_state == "unconfirmed" and time.time() - t < 9.5


def test_stop_lifts_from_highest_possible_z() -> None:
    """Z = 2 confirmed, G1 Z20 sent but unacked: lift to 30, not 12."""
    link = bare_link()
    link.running = True
    link.printing, link.lines = True, ["G90", "G1 Z2", "G1 Z20"]
    link.ser = null_serial()
    for k in range(2):
        link.pending = None
        link._send_next(time.monotonic())
        link._ack(k)
    link.pending = None
    link._send_next(time.monotonic())  # G1 Z20 offen
    link.stop()
    assert "G1 Z30.000 F600" in list(link.prio.queue)


def test_stop_without_lift_when_resync_open() -> None:
    link = bare_link()
    link.printing, link.lines, link.idx, link.last_acked, link.cur_z = True, ["G1 Z2"], 1, 1, 2.0
    link._resync_origin = "reconnect"
    link.stop()
    assert not any(c.startswith("G1 Z") for c in link.prio.queue)


def test_pause_lift_waits_for_resync() -> None:
    link = bare_link()
    link.printing, link.lines, link.idx, link.last_acked, link.cur_z = True, job(10), 5, 4, 0.0
    link.pause()
    assert not link.clarified()  # line 5 unresolved (e.g. after reconnect)
    link.pending = printer_link.Pending("M27", "resync", origin="reconnect")
    link._handle_rx("ok N:5")  # M27 clarifies the state
    assert link.clarified()
    link._plan_lift()
    assert any(c.startswith("G1 Z5") for c in link.prio.queue)


def test_reconnect_during_counter_reset_restarts_with_m110(fw: FakeChitu) -> None:
    fw.last = 57
    first: list[str] = []
    orig = fw.handle

    def handle(line: str) -> None:
        if line == "M110 N0" and not first:
            first.append(line)  # USB drops before M110 arrives
            return
        orig(line)

    fw.handle = handle
    link = make_link(fw)
    lines = job(30)
    link.start_print(lines)
    assert wait_for(lambda: first, 3)
    cut_usb(link)
    assert wait_for(lambda: not link.printing, 15)
    assert fw.received == lines and "M27" not in fw.commands
    assert not any("do not match" in t for _, t in link.logs)


# ---------------------------------------------------------------- firmware detection
def make_link_raw(fw: FakeChitu, **kw: Any) -> LoggedLink:
    link = LoggedLink(cfg(**kw))
    link.connect(fw.path, 115200)
    _LINKS.append(link)
    return link


def test_chitu_firmware_is_detected_and_printing_allowed(fw: FakeChitu) -> None:
    link = make_link(fw)
    assert link.firmware == "chitu" and link.print_allowed()


def test_marlin_firmware_blocks_printing(fw: FakeChitu) -> None:
    orig = fw.handle
    fw.handle = lambda line: fw.out("FIRMWARE_NAME:Marlin 2.1.2 (Github)\r\nok\r\n") if line == "M115" else orig(line)
    link = make_link(fw)
    assert link.firmware == "marlin"
    assert link.start_print(job(5)) is False and link.send("M105")
    assert any("Marlin" in t for _, t in link.logs)


def test_unknown_firmware_can_be_allowed_explicitly(fw: FakeChitu) -> None:
    orig = fw.handle
    fw.handle = lambda line: fw.out("ok\r\n") if line == "M115" else orig(line)
    link = make_link(fw)
    assert link.firmware == "unknown" and not link.print_allowed()
    link.cfg.allow_untested_firmware = True
    assert link.print_allowed()


def test_busy_printer_is_detected_later(fw: FakeChitu) -> None:
    """Printer busy (e.g. waiting for the bed) ignores M115 at first."""
    orig = fw.handle
    busy_until = time.time() + 4
    fw.handle = lambda line: None if line == "M115" and time.time() < busy_until else orig(line)
    link = make_link_raw(fw)
    assert wait_for(lambda: link.firmware == "chitu", 15)


# ---------------------------------------------------------------- heaters off without a job, identity, logging
def test_heaters_off_without_a_print(fw: FakeChitu) -> None:
    """Preheated, then disconnected: the confirmed shutdown also runs without a job."""
    link = make_link(fw)
    assert link.send("M140 S60", "M104 S200")
    assert wait_for(lambda: "M104 S200" in fw.commands, 3)
    assert link.switch_heaters_off()
    assert link.disconnect(drain_s=10) is True
    assert link.heat_state == "confirmed"
    assert fw.commands.index("M104 S0") > fw.commands.index("M104 S200")


def test_heaters_off_needs_a_connection() -> None:
    link = bare_link()
    assert link.switch_heaters_off() is False


def test_no_commands_while_reconnecting() -> None:
    link = bare_link()
    link.running, link.reconnecting = True, True
    assert link.send("G1 X10") is False and link.prio.empty()


def test_ambiguous_reconnect_needs_identity_confirmation() -> None:
    link = bare_link()
    link.printing, link.lines, link.idx, link.last_acked = True, job(20), 10, 10
    link.ambiguous_port = True
    link._link_recovered("test")
    assert link.paused and link.pause_reason == "identity"
    assert link.send("M104 S200") is False  # no commands for an unconfirmed printer
    assert link.resume() is False and link.pause_reason == "identity"
    assert link.resume(confirm_identity=True) is False  # confirmed -> counter check (M27) first
    assert link.pause_reason == "sync" and link._resync_origin == "resume"


def test_log_write_error_does_not_block_the_printer() -> None:
    """Disk full: the diagnostic log stops, the command still reaches the printer."""

    class FullDisk:
        def write(self, _text: str) -> int:
            raise OSError(28, "No space left on device")

        def close(self) -> None:
            pass

    sent: list[bytes] = []
    link = bare_link()
    link.ser = cast("serial.Serial", SimpleNamespace(write=sent.append))
    link.raw = cast("Any", FullDisk())
    link._write("M112")
    link._write("M104 S0")
    assert sent == [b"M112\n", b"M104 S0\n"]
    assert link.raw is None
    assert sum("Diagnostic log stopped" in text for _, text in link.logs) == 1


def test_heaters_off_drops_a_waiting_heating_command() -> None:
    """A preheat command still waiting in the queue must not be sent after the shutdown."""
    link = bare_link()
    link.running = True
    assert link.send("M140 S60", "M104 S200")
    assert link.switch_heaters_off()
    assert link.prio.empty() and link.heat_state == "pending"


def test_heaters_off_queued_heating_on_printer(fw: FakeChitu) -> None:
    """End to end: the printer never gets a heating command after the confirmed shutdown."""
    link = make_link(fw)
    link.pending = printer_link.Pending("G28", "manual")  # worker busy -> the heating command stays queued
    assert link.send("M104 S200")
    assert link.switch_heaters_off()
    assert link.disconnect(drain_s=10) is True
    assert "M104 S200" not in fw.commands


def test_ambiguous_reconnect_while_idle_blocks_and_drops_commands() -> None:
    link = bare_link()
    link.running = True
    assert link.send("G1 X10", "M104 S200")
    link.ambiguous_port = True
    link._after_reconnect()
    assert not link.identity_ok and link.prio.empty()  # old commands dropped
    assert link.send("G1 X20") is False and link.move_to("X", 5, 3000) is False
    link.confirm_identity()
    assert link.send("G1 X20")


def test_heaters_count_as_on_until_confirmed_off() -> None:
    """Not the last reported value decides, but what the host can vouch for."""
    link = bare_link()
    link.ser = null_serial()
    assert not link.heat_maybe_on
    link._write("M104 S200")
    assert link.heat_maybe_on
    link._handle_rx("T:25 E:0 B:24")  # Chitu while heating: no targets
    link._handle_rx("ok T:25 /0 B:24 /0 @:0 B@:0")  # targets 0 reported, but no dedicated check
    assert link.heat_maybe_on
    link.heat_state = "pending"
    link.pending = printer_link.Pending("M105", "heatcheck")
    link._handle_rx("ok T:25 /0 B:24 /0 @:0 B@:0")
    assert link.heat_state == "confirmed" and not link.heat_maybe_on


def test_heating_in_print_lines_counts() -> None:
    link = bare_link()
    link.ser = null_serial()
    link._write_numbered(4, "M190 S60")
    assert link.heat_maybe_on


# ---------------------------------------------------------------- identity gate, write errors, one miss per query
class RecordingSerial:
    """Serial stand-in that records writes and can fail on a chosen line."""

    def __init__(self, fail_on: str = "") -> None:
        self.sent: list[str] = []
        self.fail_on = fail_on

    def write(self, data: bytes) -> int:
        line = data.decode().strip()
        if self.fail_on and self.fail_on in line:
            self.fail_on = ""
            self.sent.append(line)  # the bytes may still have reached the printer
            raise serial.SerialException("USB gone during write")
        self.sent.append(line)
        return len(data)


def recording_link(fail_on: str = "") -> tuple[LoggedLink, RecordingSerial]:
    link = bare_link()
    rec = RecordingSerial(fail_on)
    link.ser = cast("serial.Serial", rec)
    return link, rec


def test_unconfirmed_printer_gets_only_queries() -> None:
    link, rec = recording_link()
    link.running, link.identity_ok = True, False
    link.heat_state, link._heat_send = "pending", True  # shutdown started before the drop-out
    link.printing, link.lines, link._need_reset = True, job(5), True
    link._send_next(0.0)
    assert rec.sent == ["M105"]  # read-only query only - no M104/M140, no M110, no print line
    assert not link.can_start() and link.switch_heaters_off() is False


def test_line_counted_as_sent_even_if_the_write_fails() -> None:
    """The printer may have received a line although the write raised: M27 may report it."""
    link, _rec = recording_link(fail_on="N3 ")
    link.printing, link.lines, link.idx, link.last_acked = True, job(10), 2, 2
    with pytest.raises(serial.SerialException):
        link._send_next(time.monotonic())
    assert link.idx == 3
    link.pending = printer_link.Pending("M27", "resync", origin="reconnect")
    link._handle_rx("ok N:3")  # line 3 did arrive
    assert not link.paused and link.last_acked == 3 and link.idx == 3


def test_two_old_replies_to_one_query_do_not_resend() -> None:
    link, rec = recording_link()
    link.printing, link.lines, link.idx, link.last_acked = True, job(10), 5, 4
    link.pending = printer_link.Pending("G1 X4", "probe", 4)
    link._write("M27")
    rec.sent.clear()
    link._handle_rx("ok N:4")  # "line 5 missing"
    link._handle_rx("ok N:4")  # same reply again, no new M27 in between
    assert not any(s.startswith("N5 ") for s in rec.sent)
    link._write("M27")  # a new query ...
    link._handle_rx("ok N:4")  # ... still says missing -> now resend
    assert any(s.startswith("N5 ") for s in rec.sent)
