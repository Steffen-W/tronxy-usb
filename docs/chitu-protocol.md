# Chitu firmware over USB – measured behaviour

Everything here was measured on a **Tronxy X5SA-400** with a Chitu board, firmware reply to
`M115`: `ok CBD make it.Date:Nov 21 2019 Time:16:32:55`, connected through a CH340 USB-serial
adapter (VID `1a86`, PID `7523`) at **115200 baud**. Other Chitu versions may differ – please
open an issue with a diagnostic log if you see something else.

## Quirks and how tronxy-usb handles them

| Behaviour | Example | Handling in `link.py` |
|---|---|---|
| Replies arrive in pieces, often the first byte alone | `b'o'` then `b'k N:12'` | Lines are assembled up to `\n` (no `readline()` timeout) |
| Bytes get lost while the motors move, in both directions | `ok N:330` arrives as ` N:330` or `:330`; a command after a move start gets no reply | Acks are recognised by their line number, also mangled (`:359`, `okError:…`) |
| Acks are usually fast but sometimes late; only a few are lost completely | long print, 9027 lines: median 22 ms, 96 % within 0.5 s, 15 really lost | After `print_ok_timeout_s` (0.5 s) the host asks with `M27`; the reply `ok N:<last received line>` shows whether the line arrived. An earlier 0.15 s caused >1200 needless queries |
| `M27` reports the last received line number | `Error:It's not printing now!` + `ok N:57` | Used for every recovery (lost ack, reconnect, resume after a counter mismatch) |
| **Duplicate lines are executed anyway** | `ok duplicate line:2` followed by the result | A line is only resent after **two** `M27` replies confirmed it is missing |
| Gap or checksum error | `Resend:4` – **without** `ok` | Resend from that line, only if plausible (not already confirmed, not beyond what was sent) |
| `wait` when the firmware has not received anything for about 2 s | `wait` | During `G28`/`M109`/`M190` a sign of life (deadline extended, hard upper limit). During a normal print line it means the printer is **waiting for us** – the ack got lost – so `M27` is sent at once (holding off cost 5 s stalls) |
| With a full buffer during a long move the firmware can stay **completely silent** for several seconds (measured 3.2 s, no `wait`) | – | Silence only counts as a link problem after `stall_after_s` (10 s) |
| Lines are acknowledged on receipt and buffered | – | Progress shows confirmed lines; pause/stop act after the buffered moves |
| Axis letters without value are rejected and **not counted** | `//sd cmd error cnt:0 len:10 :M84 X Y E` | `G28 X Y` → `G28 X0 Y0`, `M84 X Y Z E` → `M84`, `M84 X Y E` is left out when loading; a rejected print line halts the job instead of an endless resend loop |
| While waiting for temperatures (`M190`/`M109`) temperatures are reported without targets and commands are not processed | `T:29 E:0 B:38` | Both temperature formats are parsed; firmware detection retries every 5 s |
| Temperature replies can be mangled too | `ok T:1057` + `0 B:56 /55 @:45 B@:0` | A temperature query never holds up the print for more than 0.5 s |
| After `G28` the printer parks by itself | `X:50 Y:40 Z:4.2` | The GUI reads the real position with `M114` instead of assuming 0/0/0 |
| `M110 N0` resets the line counter and is answered with the new value | `M110 N0` → `ok N:0` | A print only starts (`N1`) after exactly `ok N:0`; a late `ok N:57` does not count |
| The first command after opening the port is sometimes not answered | – | Normal timeouts/retries |

## Limits

- **Throughput:** about **35–40 lines per second**, regardless of how the host sends.
  Sending two lines at once gave 40 instead of 35 lines/s; three lines in flight broke the
  stream (resends, errors). tronxy-usb therefore keeps strictly one command in flight.
- Curves sliced into very short segments need more than that. A circle with 0.4 mm segments
  ran at about **49 %** of the requested speed, with 1.0 mm segments at **79 %**. The printer
  briefly stalls and leaves blobs.
- **Tip:** in Cura set *Mesh Fixes → Maximum Resolution* to 0.8–1.0 mm and
  *Maximum Deviation* to 0.05 mm. This roughly halves the number of lines for curved parts.

## USB hardware

Many problems are electrical, not protocol issues. One measured case: 28 000 USB protocol
errors (`error -71`, *"Maybe the USB cable is bad?"*) when the printer was behind two cascaded
hubs together with a webcam – the whole hub reset during the print. Recommendations:

1. Connect the printer **directly** to a USB port of the computer (rear ports).
2. Use a short, shielded cable, ideally with a ferrite core.
3. Optional: cover the 5 V pin of the printer-side plug with a strip of Kapton tape, so the
   board is not back-powered from the computer.

tronxy-usb survives short drop-outs: it reconnects to the same adapter (identified by its USB
path because the CH340 has no serial number), asks with `M27` where the printer stopped and
continues automatically within `auto_resume_window_s` (default 120 s).
