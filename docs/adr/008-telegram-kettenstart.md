# ADR-008: Telegram-Befehle `/kette` und `/kette_render` starten die WL-Verarbeitungskette fern

- **Status:** accepted
- **Datum:** 2026-12-10
- **Betrifft:** AI_orchestrator / `telegram_listener.py` (`_cmd_kette`, `_run_kette`), `config.py` (`KETTE_*`), `tests/test_telegram_kette.py`; Gegenstelle: WL-SocialMedia (Dev-Loop `wl-fernrender`, `start --fern`, `render-neu`)

## Kontext

Die Kette (Fotos → Bericht/Render) soll von unterwegs per Handy angestoßen werden können, ebenso ein erneuter Render-Schritt allein. Gleiche Lage wie bei ADR-007: Der Orchestrator besitzt Bot und Listener, soll aber keinen WL-Code kennen, und zwischen Befehl und Lauf soll kein Modell stehen.

## Entscheidung

Der Listener erkennt (nach Chat-ID-Prüfung und Befehlslimit) `/kette [Wörter]` und `/kette_render [trotzdem]` und startet in einem Daemon-Thread genau einen Subprozess aus drei `.env`-Werten (`ORCH_KETTE_PYTHON`, `_BEFEHL`, `_CWD`; absolute Pfade, sonst „nicht eingerichtet“): Argumentliste, `shell=False`, UTF-8-Umgebung, Timeout 600 s, höchstens ein Lauf gleichzeitig über beide Befehle (`_kette_lock`, getrennt von `/posten`). Weitergeleitete oder per Bot übermittelte Nachrichten werden abgelehnt; quittiert wird erst nach dem Thread-Start.

- `/kette`-Wörter (Groß/Klein egal, feste Allowlist, keine Rohargumente): `ja`/`nein` → `--vermerk`, ein Bereichswert → `--bereich`, `ohnedocx` → `--ohne-docx`, `gleicheskleid` → `--gleiches-kleid`. Widerspruch (`ja`+`nein`, zwei Bereiche) oder unbekanntes Wort → Hilfetext, nichts startet. Aufruf: `start --fern --bericht-telegram [Optionen]`.
- `/kette_render [trotzdem]` → `render-neu --bericht-telegram [--trotzdem]`.
- Die Bereichsliste (`_KETTE_BEREICHE`) ist eine feste Kopie von `wl_socialmedia/kette/bereich.py::BEREICHE`, kein Import; Änderungen dort müssen hier nachgezogen werden.
- Exit 0, 1, 3 meldet `start` selbst (`--bericht-telegram`), bei `render-neu` nur 0 und 3 (Exit 1 kommt dort auch bei Lese-/JSON-Fehlern ohne Bericht; Review R1 10.12.); bei jedem anderen Exit (z. B. 2 Aufruffehler, Absturz) sendet der Listener das geschwärzte Ende von stderr (15 Zeilen, höchstens 1500 Zeichen). Timeout und Startfehler meldet der Listener ebenfalls.

## Alternativen

- **Queue-Zeile mit KI-Agent** — verworfen wie in ADR-007: nicht deterministisch, hängt an Kontingent.
- **Rohargumente durchreichen** — verworfen: offene Eintrittsstelle; feste Wörter sind überprüfbar.
- **Bereichsliste importieren** — verworfen: der Orchestrator soll keinen WL-Code laden.

## Konsequenzen

- **+** Start von unterwegs ohne Modell dazwischen; Schutzregeln identisch zu `/posten`.
- **−** Der Orchestrator startet fremden Code (Eingrenzung: feste Befehlszeile aus `.env`, Wort-Allowlist, `shell=False`, nur der konfigurierte Chat).
- **−** Die Bereichsliste kann veralten; ein neuer Bereich lässt sich bis zur Nachführung nicht per Telegram wählen (Hilfetext, kein Fehlstart).
- **−** Single-Flight nur im Listener-Prozess und nicht persistent; der Timeout beendet nur das direkte Kind (`ORCH_KETTE_PYTHON` deshalb wie bei ADR-007 der Basis-Interpreter, nicht das venv-Startprogramm; unter Linux im Container `/usr/bin/python3`, nie `.venv/bin/python`, denn `Path.resolve()` folgt dort dem Symlink auf den Basis-Interpreter und das venv ginge verloren. Die Einstiegsdatei `befehl.py` braucht nur die Stdlib und setzt ihren Suchpfad selbst; extern R1 10.12.). Eine Meldung bei Timeout heißt „Stand unklar“.
- **−** Die drei Werte stehen (noch) nicht in `.env.example`.
