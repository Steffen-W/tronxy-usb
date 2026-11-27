"""Settings, printer profiles and the one-time import of pre-package settings."""

import json
from pathlib import Path

import pytest

from tronxy_usb import config, profiles


@pytest.fixture
def cfgdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path / "cfg")
    monkeypatch.setattr(config, "CFG_PATH", tmp_path / "cfg" / "config.json")
    monkeypatch.setattr(config, "STATE_PATH", tmp_path / "state" / "state.json")
    return tmp_path


def write(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data) if not isinstance(data, str) else data)


def test_defaults_are_the_tested_printer(cfgdir: Path) -> None:
    c = config.load()
    assert c.profile == "x5sa-400" and profiles.get(c.profile).tested
    assert c.bed == {"x": 400, "y": 400, "z": 400}
    assert c.raw_log is False


def test_profile_sets_bed_and_override_wins(cfgdir: Path) -> None:
    write(config.CFG_PATH, {"profile": "xy-2-pro", "bed_size_mm": {"z": 250}})
    c = config.load()
    assert c.bed == {"x": 255, "y": 255, "z": 250}


def test_every_profile_has_a_valid_volume() -> None:
    for p in profiles.PROFILES.values():
        assert len(p.bed_mm) == 3 and all(v > 0 for v in p.bed_mm)
    assert profiles.get(profiles.DEFAULT_PROFILE).tested


def test_unknown_profile_and_language_are_rejected(cfgdir: Path) -> None:
    write(config.CFG_PATH, {"profile": "ender3", "language": "fr"})
    with pytest.raises(config.ConfigError) as e:
        config.load()
    assert "profile" in str(e.value) and "language" in str(e.value)


def test_invalid_config_raises_and_keeps_file(cfgdir: Path) -> None:
    original = json.dumps({"print_ok_timeout_s": "fast"})
    write(config.CFG_PATH, original)
    with pytest.raises(config.ConfigError) as e:
        config.load()
    assert "print_ok_timeout_s" in str(e.value)
    assert config.CFG_PATH.read_text() == original


def test_rejects_nan_and_float_presets(cfgdir: Path) -> None:
    write(config.CFG_PATH, '{"print_ok_timeout_s": NaN}')
    with pytest.raises(config.ConfigError):
        config.load()
    write(config.CFG_PATH, {"presets": {"PLA": {"nozzle": 200.5, "bed": 60}}})
    with pytest.raises(config.ConfigError) as e:
        config.load()
    assert "presets.PLA" in str(e.value)


def test_save_values_keeps_other_entries(cfgdir: Path) -> None:
    write(config.CFG_PATH, {"auto_resume_window_s": 30})
    config.save_values(profile="x5sa")
    assert json.loads(config.CFG_PATH.read_text()) == {"auto_resume_window_s": 30, "profile": "x5sa"}


def test_legacy_settings_are_imported_once(cfgdir: Path) -> None:
    old = cfgdir / "work"
    write(old / "tronxy_gui.json", {"auto_resume_window_s": 30, "raw_log": "tronxy_raw.log", "last_dir": "/somewhere"})
    write(old / ".tronxy_gui_state.json", {"last_dir": "/home/x"})
    notes = config.import_legacy(old)
    assert notes and config.exists()
    data = json.loads(config.CFG_PATH.read_text())
    assert data == {"auto_resume_window_s": 30, "raw_log": True}
    assert config.load_state() == {"last_dir": "/home/x"}
    assert (old / "tronxy_gui.json").exists()  # old file is left untouched
    assert config.import_legacy(old) == []  # only once
