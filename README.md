# tronxy-usb

**Print over USB on Tronxy 3D printers with Chitu firmware – without SD card.**

[Deutsche Version](README.de.md)

![tronxy-usb main window](docs/screenshot.png)

Slicers and common hosts (Cura, Pronterface, OctoPrint) often struggle with the Chitu board
used in many Tronxy printers: acknowledgements get lost or arrive in pieces, duplicate lines
are executed, prints stall or skip lines. tronxy-usb is a small desktop program that speaks
exactly the dialect this firmware understands – measured on a real printer and covered by
tests against a simulated one.

- Move the axes, home, extrude, set temperatures and presets
- Drag & drop a G-code file, start / pause / resume / stop
- Robust against lost and fragmented acknowledgements; never resends a line blindly
- Survives short USB drop-outs: reconnects and continues at the right line
- Stop switches the heaters off first and **confirms** it by reading the targets back
- Emergency stop (`M112`), sleep prevention while printing, diagnostic serial log
- English and German user interface (follows the system language)

## Supported printers

| Printer | Status |
|---|---|
| Tronxy X5SA-400 / X5SA Pro 400, Chitu board, firmware `CBD make it` 2019-11-21 | **tested** |
| Tronxy X5SA / X5SA Pro (330), X5SA-500, XY-2 Pro with Chitu board | profile available, **untested** |
| Other printers with Chitu firmware | choose *Custom* and set the build volume |
| Printers with Marlin firmware | detected; printing disabled – use Pronterface/OctoPrint |

On connect the program asks the firmware (`M115`) and only enables printing for the verified
Chitu protocol. Your report helps to mark more models as tested – see [Contributing](#contributing).

## Installation

Python 3.10 or newer is required.

```bash
pipx install git+https://github.com/Steffen-W/tronxy-usb
tronxy-usb
```

or in a virtual environment:

```bash
git clone https://github.com/Steffen-W/tronxy-usb
cd tronxy-usb
python3 -m venv .venv && .venv/bin/pip install -e .
.venv/bin/tronxy-usb          # or: python -m tronxy_usb
```

**Linux:** add yourself to the `dialout` group (`sudo usermod -aG dialout $USER`, log in again)
and remove `brltty` on Ubuntu/Mint (`sudo apt remove brltty`) – it grabs CH340 adapters.
More in [docs/troubleshooting.md](docs/troubleshooting.md).

## Usage

1. On first start choose your printer model.
2. Select the port (the CH340 adapter is preselected) and click **Connect**. The status shows
   the detected firmware.
3. **Move:** ⌂ homes all axes. The arrows move by the chosen step using absolute coordinates,
   so a repeated command never moves twice. E± only works above `min_extrude_temp`.
4. **Temperature:** set nozzle and bed individually or choose a preset and click **Preheat**.
5. **Print:** drop a `.gcode` file on the window (or click the field), then **Start**.
   **Pause** stops sending and lifts Z once the last line is confirmed, **Resume** lowers it
   again. **Stop** switches the heaters off (confirmed), then parks.
6. **EMERGENCY STOP** sends `M112`. Afterwards switch the printer off and on and reconnect.

Keep the program open while printing. **Disconnect** and closing the window always switch the heaters off
first and wait for the confirmation – also after preheating without a print. If that is not possible
(connection lost) the program warns you. Ctrl+C in the terminal closes it cleanly.

**Slicer tip:** USB printing on Chitu boards is limited to about 35–40 lines per second.
Set *Maximum Resolution* to 0.8–1.0 mm in Cura so curved parts do not stutter.
Do not end your G-code with `M84 X Y E` – see [docs/x5sa-400.md](docs/x5sa-400.md).

## Settings

Defaults live in [`src/tronxy_usb/config.py`](src/tronxy_usb/config.py) (with comments). To
change something, create `config.json` in the settings folder
(Linux `~/.config/tronxy-usb/`, see [troubleshooting](docs/troubleshooting.md#settings-and-log-files))
containing only the values you want to change, for example:

```json
{
  "profile": "x5sa-400",
  "language": "de",
  "auto_resume_window_s": 30,
  "presets": {"PLA": {"nozzle": 205, "bed": 60}, "PETG": {"nozzle": 235, "bed": 75}}
}
```

The file is validated on start; on errors the program shows the problem and leaves the file
untouched.

| Key | Meaning |
|---|---|
| `profile` | printer model: `x5sa-400`, `x5sa`, `x5sa-500`, `xy-2-pro`, `custom` |
| `bed_size_mm` | override the build volume, e.g. `{"z": 380}` |
| `language` | `auto`, `en` or `de` |
| `port`, `baudrate` | `auto` prefers the CH340 adapter; 115200 |
| `allow_untested_firmware` | allow printing on non-Chitu firmware (protocol not verified) |
| `presets`, `jog_steps_mm`, `feedrate_mm_min`, `extrude_mm`, `min_extrude_temp` | manual control |
| `pause_lift_z_mm` | Z lift when pausing |
| `stop_gcode` | commands **after** switching the heaters off; `{z+N}` = current height + N |
| `auto_resume_window_s` | resume automatically if the connection is back within this time |
| `raw_log` | always write a diagnostic log |
| `print_ok_timeout_s`, `probe_repeat_s`, … | protocol timing, see `config.py` |

## Safety

This software controls heaters and motors. It is provided **as is, without warranty** (MIT
license). Never leave a running printer unattended. The emergency stop depends on the USB
connection – the mains switch is the only reliable emergency stop.

## Development

```bash
.venv/bin/pip install -e ".[dev]"
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/mypy . --strict
.venv/bin/python -m pytest -q
```

`tests/test_link.py` contains a simulated Chitu printer on a pseudo terminal that reproduces
the measured quirks (lost and glued acknowledgements, resend without ok, duplicates executed,
rejected commands, USB drop-outs, firmware restart). The measured behaviour is documented in
[docs/chitu-protocol.md](docs/chitu-protocol.md).

| Module | Purpose |
|---|---|
| `link.py` | serial protocol, no GUI dependency |
| `gui.py` | PySide6 window |
| `config.py` | settings, validation, file locations |
| `profiles.py` | printer models |
| `i18n.py`, `i18n_de.py` | translations |
| `sysutil.py` | sleep prevention per operating system |

## Contributing

Reports from other printers are very welcome: open an issue with the template
*Printer report* and attach a diagnostic log (tick **Diagnostic log** before connecting, the
**Logs …** button opens the folder). Translations into more languages are welcome as well –
add a dictionary next to `i18n_de.py`.

## License

[MIT](LICENSE)
