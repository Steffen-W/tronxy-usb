"""The GUI starts in English and German without a printer (offscreen)."""

import os
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from tronxy_usb import config, i18n
from tronxy_usb.gui import Main

MakeWindow = Callable[[str], Main]


@pytest.fixture(scope="module")
def app() -> QApplication:
    existing = QApplication.instance()
    return existing if isinstance(existing, QApplication) else QApplication([])


@pytest.fixture
def window(app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[MakeWindow]:
    monkeypatch.setattr(config, "STATE_PATH", tmp_path / "state.json")
    created: list[Main] = []

    def make(lang: str) -> Main:
        i18n.set_language(lang)
        w = Main(config.Config(language=lang))
        created.append(w)
        return w

    yield make
    for w in created:
        w.close()
    i18n.set_language("en")


@pytest.mark.parametrize(("lang", "connect", "start"), [("en", "Connect", "Start"), ("de", "Verbinden", "Start")])
def test_window_texts(window: MakeWindow, lang: str, connect: str, start: str) -> None:
    w = window(lang)
    assert w.btn_conn.text() == connect
    assert start in w.btn_start.text()
    assert not w.btn_start.isEnabled()  # no file, not connected


def test_load_gcode_adjusts_for_chitu(window: MakeWindow, tmp_path: Path) -> None:
    w = window("en")
    f = tmp_path / "part.gcode"
    f.write_text(";TIME:60\nG28\nG1 X10 Y10\nM84 X Y E\n")
    w.load_file(str(f))
    assert w.gcode == ["G28", "G1 X10 Y10"]
    assert "Left out" in w.console.toPlainText()
    assert "2 commands" in w.drop.text()


def test_missing_configured_port_is_not_replaced(window: MakeWindow, monkeypatch: pytest.MonkeyPatch) -> None:
    """A configured port that is missing must not silently become another device."""
    w = window("en")
    monkeypatch.setattr("tronxy_usb.gui.find_ports", lambda: [("/dev/ttyUSB7", "/dev/ttyUSB7  other device")])
    w.cfg.port = "/dev/ttyUSB0"
    w.refresh_ports()
    assert w.port_cb.currentData() is None
    w.toggle_connect()
    assert not w.link.connected
    assert "Please select a port" in w.console.toPlainText()
