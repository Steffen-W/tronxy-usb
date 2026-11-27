# Troubleshooting

## The printer does not show up / "No serial port found"

**Linux**
- Check that the adapter is detected: `lsusb | grep 1a86` and `ls /dev/ttyUSB*`.
- Your user needs access to serial ports: `sudo usermod -aG dialout $USER`, then log out and in.
- On Ubuntu/Mint the braille daemon `brltty` grabs CH340 adapters: `sudo apt remove brltty`.
- Only one program can use the port at a time – close Cura, Pronterface, OctoPrint, serial monitors.
- Snap/Flatpak versions of slicers often cannot access serial ports at all.

**Windows** – install the CH340 driver if no COM port appears in the device manager.

**macOS** – recent macOS versions include a CH34x driver; the port is `/dev/cu.wchusbserial…`.

## "ready (printing disabled: … firmware)"

tronxy-usb only enables printing for the Chitu firmware whose protocol was verified
(see [chitu-protocol.md](chitu-protocol.md)).

- **Marlin** (newer Tronxy boards or after a firmware change): Marlin works well with standard
  hosts – use Pronterface, OctoPrint or your slicer's USB printing.
- **unknown**: please open an issue with the `M115` reply and a diagnostic log. If you know what
  you are doing you can set `"allow_untested_firmware": true` in the configuration file.

## The print stutters

USB printing on Chitu boards is limited to about 35–40 lines per second. Reduce the number of
lines in your slicer (*Maximum Resolution* 0.8–1.0 mm in Cura). Avoid USB hubs.

## Connection drops

See [USB hardware](chitu-protocol.md#usb-hardware). After a short drop-out tronxy-usb reconnects
and continues automatically; after more than `auto_resume_window_s` it stays paused.

## Settings and log files

| | Linux | Windows | macOS |
|---|---|---|---|
| Settings `config.json` | `~/.config/tronxy-usb/` | `%LOCALAPPDATA%\tronxy-usb\` | `~/Library/Application Support/tronxy-usb/` |
| Diagnostic logs | `~/.local/state/tronxy-usb/log/` | `%LOCALAPPDATA%\tronxy-usb\Logs\` | `~/Library/Logs/tronxy-usb/` |

The button **Logs …** in the program opens the log folder. Tick **Diagnostic log** before
connecting to record a session – this is the most useful attachment for bug reports.
