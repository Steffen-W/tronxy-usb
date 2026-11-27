---
name: Printer report
about: Report how tronxy-usb works with your printer (also if everything works!)
title: "[printer] <model>"
labels: printer-report
---

**Printer model**
e.g. Tronxy X5SA-500

**Mainboard** (label on the board, if known)
e.g. CXY-V6-191017

**Firmware reply to M115** (shown in the console after connecting)
```
ok CBD make it.Date:...
```

**Operating system and tronxy-usb version**
e.g. Ubuntu 24.04, tronxy-usb 0.1.0 (version is in the window title)

**Build volume you use** (if different from the profile)

**What happened?**
- [ ] Everything works (homing, moving, temperatures, a complete print)
- [ ] Problem: describe what you did and what you expected

**Diagnostic log excerpt**
Tick *Diagnostic log* before connecting, reproduce the problem, then click *Logs …* and open the
newest `tronxy-usb-*.log`. Please paste only the **part around the problem** (some lines before
and after) – the full log contains every G-code line you sent, i.e. the geometry of your model.
Check the excerpt for anything private before posting.

```
paste the excerpt here
```
