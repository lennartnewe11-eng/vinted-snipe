"""Mitteilung auf dem Rechner (z. B. „Vinted blockiert den Scanner“), ohne zusätzliche Programme.

macOS: Mitteilungszentrale über osascript. Linux: notify-send, falls vorhanden. Windows: Hinweis im
Fenster der Eingabeaufforderung ist nicht sichtbar (Hintergrunddienst) – dort zeigt die Oberfläche
den Zustand. Fehler beim Anzeigen werden ignoriert: eine Mitteilung darf den Scanner nie aufhalten."""

from __future__ import annotations

import shutil
import subprocess
import sys


def _q(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def desktop(title: str, text: str, run=subprocess.run) -> bool:
    try:
        if sys.platform == "darwin":
            run(["osascript", "-e", f'display notification "{_q(text)}" with title "{_q(title)}"'],
                capture_output=True, timeout=10)
            return True
        if sys.platform.startswith("linux") and shutil.which("notify-send"):
            run(["notify-send", title, text], capture_output=True, timeout=10)
            return True
    except Exception:
        pass
    return False
