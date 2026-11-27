"""Operating-system helpers: keep the computer awake while printing."""

from __future__ import annotations

import contextlib
import shutil
import subprocess
import sys
from typing import Any


def _kernel32() -> Any:
    """Windows kernel32 (only called on Windows)."""
    import ctypes

    return getattr(ctypes, "windll").kernel32  # noqa: B009 - windll does not exist on other systems


class SleepInhibitor:
    """Prevents system sleep while active. Silently does nothing where unsupported."""

    ES_CONTINUOUS = 0x80000000
    ES_SYSTEM_REQUIRED = 0x00000001

    def __init__(self) -> None:
        self._proc: subprocess.Popen[bytes] | None = None
        self._win = False

    @property
    def active(self) -> bool:
        return self._proc is not None or self._win

    def start(self, why: str = "3D print running") -> None:
        if self.active:
            return
        try:
            if sys.platform.startswith("linux") and shutil.which("systemd-inhibit"):
                self._proc = subprocess.Popen(
                    ["systemd-inhibit", "--what=sleep:idle", "--who=tronxy-usb", f"--why={why}", "sleep", "infinity"]
                )
            elif sys.platform == "darwin" and shutil.which("caffeinate"):
                self._proc = subprocess.Popen(["caffeinate", "-i"])
            elif sys.platform == "win32":
                _kernel32().SetThreadExecutionState(self.ES_CONTINUOUS | self.ES_SYSTEM_REQUIRED)
                self._win = True
        except (OSError, AttributeError):
            self._proc, self._win = None, False  # not available: printing works anyway

    def stop(self) -> None:
        if self._proc is not None:
            self._proc.terminate()
            self._proc = None
        if self._win:
            self._win = False
            with contextlib.suppress(OSError, AttributeError):
                _kernel32().SetThreadExecutionState(self.ES_CONTINUOUS)
