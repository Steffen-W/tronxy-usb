# tronxy-usb

**Über USB drucken auf Tronxy-3D-Druckern mit Chitu-Firmware – ohne SD-Karte.**

[English version](README.md)

![Hauptfenster von tronxy-usb](docs/screenshot.png)

Slicer und übliche Druckprogramme (Cura, Pronterface, OctoPrint) kommen mit dem Chitu-Board
vieler Tronxy-Drucker oft schlecht zurecht: Quittungen gehen verloren oder kommen zerstückelt
an, doppelte Zeilen werden ausgeführt, Drucke stocken oder verlieren Zeilen. tronxy-usb ist
ein kleines Programm, das genau den Dialekt dieser Firmware spricht – gemessen an einem echten
Drucker und mit Tests gegen einen simulierten Drucker abgesichert.

- Achsen verfahren, referenzieren, extrudieren, Temperaturen und Presets setzen
- G-code per Drag & Drop laden, Start / Halten / Fortsetzen / Stopp
- Robust gegen verlorene und zerstückelte Quittungen; wiederholt nie blind eine Zeile
- Übersteht kurze USB-Abbrüche: verbindet neu und macht an der richtigen Zeile weiter
- Stopp schaltet zuerst die Heizungen ab und **bestätigt** das über die Sollwerte
- Not-Aus (`M112`), kein Standby während des Drucks, Diagnose-Mitschnitt
- Oberfläche auf Deutsch und Englisch (richtet sich nach der Systemsprache)

## Unterstützte Drucker

| Drucker | Stand |
|---|---|
| Tronxy X5SA-400 / X5SA Pro 400, Chitu-Board, Firmware `CBD make it` 2019-11-21 | **getestet** |
| Tronxy X5SA / X5SA Pro (330), X5SA-500, XY-2 Pro mit Chitu-Board | Profil vorhanden, **ungetestet** |
| Andere Drucker mit Chitu-Firmware | *Custom* wählen und Bauraum einstellen |
| Drucker mit Marlin-Firmware | wird erkannt; Drucken gesperrt – Pronterface/OctoPrint nutzen |

Beim Verbinden fragt das Programm die Firmware ab (`M115`) und gibt das Drucken nur für das
geprüfte Chitu-Protokoll frei. Dein Bericht hilft, weitere Modelle als getestet zu markieren –
siehe [Mitmachen](#mitmachen).

## Installation

Benötigt wird Python 3.10 oder neuer.

```bash
pipx install git+https://github.com/Steffen-W/tronxy-usb
tronxy-usb
```

oder in einer virtuellen Umgebung:

```bash
git clone https://github.com/Steffen-W/tronxy-usb
cd tronxy-usb
python3 -m venv .venv && .venv/bin/pip install -e .
.venv/bin/tronxy-usb          # oder: python -m tronxy_usb
```

**Linux:** Benutzer zur Gruppe `dialout` hinzufügen (`sudo usermod -aG dialout $USER`, neu
anmelden) und unter Ubuntu/Mint `brltty` entfernen (`sudo apt remove brltty`) – es belegt
CH340-Adapter. Mehr in [docs/troubleshooting.md](docs/troubleshooting.md) (englisch).

## Bedienung

1. Beim ersten Start das Druckermodell wählen.
2. Port wählen (der CH340-Adapter ist vorausgewählt) und **Verbinden** klicken. Der Status
   zeigt die erkannte Firmware.
3. **Bewegen:** ⌂ referenziert alle Achsen. Die Pfeile fahren um die gewählte Schrittweite mit
   absoluten Koordinaten – ein wiederholter Befehl fährt nie doppelt. E± geht erst ab
   `min_extrude_temp`.
4. **Temperatur:** Düse und Bett einzeln setzen oder ein Preset wählen und **Vorheizen** klicken.
5. **Druck:** `.gcode`-Datei auf das Fenster ziehen (oder auf das Feld klicken), dann **Start**.
   **Halten** stoppt den Versand und hebt Z an, sobald die letzte Zeile bestätigt ist;
   **Fortsetzen** senkt wieder ab. **Stopp** schaltet die Heizungen ab (bestätigt) und parkt.
6. **NOT-AUS** sendet `M112`. Danach den Drucker aus- und einschalten und neu verbinden.

Das Programm muss während des Drucks offen bleiben. **Trennen** und Fenster schließen schalten immer zuerst
die Heizungen ab und warten auf die Bestätigung – auch nach dem Vorheizen ohne Druck. Geht das nicht
(Verbindung verloren), warnt das Programm. Strg+C im Terminal schließt es sauber.

**Slicer-Tipp:** Drucken über USB schafft auf Chitu-Boards etwa 35–40 Zeilen pro Sekunde.
In Cura *Maximale Auflösung* auf 0,8–1,0 mm setzen, damit runde Teile nicht stocken.
G-code nicht mit `M84 X Y E` beenden – siehe [docs/x5sa-400.md](docs/x5sa-400.md).

## Einstellungen

Die Standardwerte stehen in [`src/tronxy_usb/config.py`](src/tronxy_usb/config.py) (mit
Kommentaren). Um etwas zu ändern, lege im Einstellungsordner (Linux `~/.config/tronxy-usb/`)
eine `config.json` an, die nur die abweichenden Werte enthält, z. B.:

```json
{
  "profile": "x5sa-400",
  "language": "de",
  "auto_resume_window_s": 30,
  "presets": {"PLA": {"nozzle": 205, "bed": 60}, "PETG": {"nozzle": 235, "bed": 75}}
}
```

Die Datei wird beim Start geprüft; bei Fehlern zeigt das Programm das Problem und lässt die
Datei unverändert. Die Bedeutung aller Schlüssel steht in der [englischen README](README.md#settings).

## Sicherheit

Diese Software steuert Heizungen und Motoren. Sie wird **ohne Gewähr** bereitgestellt
(MIT-Lizenz). Einen laufenden Drucker nie unbeaufsichtigt lassen. Der Not-Aus hängt an der
USB-Verbindung – der einzige zuverlässige Not-Aus ist der Netzschalter.

## Entwicklung

```bash
.venv/bin/pip install -e ".[dev]"
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/mypy . --strict
.venv/bin/python -m pytest -q
```

`tests/test_link.py` enthält einen simulierten Chitu-Drucker auf einem Pseudo-Terminal, der die
gemessenen Eigenheiten nachbildet. Das gemessene Verhalten ist in
[docs/chitu-protocol.md](docs/chitu-protocol.md) beschrieben.

## Mitmachen

Berichte von anderen Druckern sind sehr willkommen: ein Issue mit der Vorlage *Printer report*
anlegen und einen Diagnose-Mitschnitt anhängen (**Diagnose-Mitschnitt** vor dem Verbinden
ankreuzen, **Mitschnitte …** öffnet den Ordner). Übersetzungen in weitere Sprachen ebenfalls –
einfach ein Wörterbuch neben `i18n_de.py` anlegen.

## Lizenz

[MIT](LICENSE)
