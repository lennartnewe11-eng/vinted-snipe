"""Dauerbetrieb auf dem Mac (Windows: ``dienst_win``): Der Scanner läuft im Hintergrund, bis du ihn abschaltest.

    python3 -m vinted_snipe dienst start    # einrichten und starten (auch nach einem Update)
    python3 -m vinted_snipe dienst status   # läuft er? schläft der Mac zugeklappt?
    python3 -m vinted_snipe dienst stop     # beenden, der Mac schläft wieder normal
    python3 -m vinted_snipe dienst entfernen  # wie stop, dazu Programmkopie und Freigabe löschen

Wie es funktioniert
-------------------
* **Hintergrunddienst (launchd):** ``dienst start`` legt einen LaunchAgent an. macOS startet den
  Scanner dann selbst – nach dem Schließen des Terminals, nach einem Absturz und nach einem
  Neustart, sobald du angemeldet bist. Die Oberfläche bleibt unter http://localhost:8000.
* **Programmkopie:** Der Dienst läuft aus einer Kopie in ``~/.vinted-snipe/programm``. Ordner wie
  „Dokumente“ oder „Downloads“ sind unter macOS geschützt; ein Hintergrundprogramm darf dort ohne
  Nachfrage nicht lesen. Nach einem Update einfach ``dienst start`` erneut ausführen.
* **Wach bleiben:** Solange der Scanner läuft, hält er den Mac mit ``caffeinate`` wach (der
  Bildschirm darf trotzdem ausgehen).
* **Zugeklappt:** Beim Zuklappen schläft ein MacBook normalerweise sofort ein – dagegen hilft
  ``caffeinate`` nicht. Dafür gibt es ``pmset disablesleep``, das Administratorrechte braucht.
  ``dienst start`` richtet deshalb (nach Rückfrage, einmal mit deinem Mac-Passwort) eine Freigabe
  ein, die dem Scanner genau zwei Befehle ohne Passwort erlaubt: ``pmset -a disablesleep 1`` und
  ``pmset -a disablesleep 0``. Der Scanner schaltet den Ruhezustand damit nur aus, solange er läuft
  und der Mac am Netzteil hängt (auf Wunsch auch mit Akku bis zu einer Mindestladung), und beim
  Beenden wieder ein. Ohne Netzteil schläft der zugeklappte Mac also wie gewohnt – wichtig, falls er
  in eine Tasche wandert.
"""

from __future__ import annotations

import getpass
import json
import os
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

LABEL = "local.vinted-snipe.scanner"
SUDOERS = "/etc/sudoers.d/vinted-snipe"
PMSET = "/usr/bin/pmset"
CAFFEINATE = "/usr/bin/caffeinate"
IOREG = "/usr/sbin/ioreg"
SUDO = "/usr/bin/sudo"
LAUNCHCTL = "/bin/launchctl"
OSASCRIPT = "/usr/bin/osascript"
VISUDO = "/usr/sbin/visudo"
INSTALL = "/usr/bin/install"
OPEN = "/usr/bin/open"

DEFAULTS = {"zugeklappt": False, "mit_akku": False, "akku_min": 30, "netz": False, "boot": False}
LOG_MAX = 5_000_000          # Protokoll ab dieser Größe neu beginnen (die alte Datei bleibt als .1)


# ---------- Pfade und Einstellungen ----------
def data_dir() -> Path:
    db = os.environ.get("VINTED_SNIPE_DB")
    return Path(db).parent if db else Path.home() / ".vinted-snipe"


def settings_path() -> Path:
    return data_dir() / "dienst.json"


def program_dir() -> Path:
    return data_dir() / "programm"


def log_path() -> Path:
    return data_dir() / "dienst.log"


def start_log_path() -> Path:
    return data_dir() / "dienst-start.log"


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def load_settings() -> dict:
    try:
        return {**DEFAULTS, **json.loads(settings_path().read_text("utf-8"))}
    except (OSError, ValueError):
        return dict(DEFAULTS)


def save_settings(s: dict) -> None:
    settings_path().parent.mkdir(parents=True, exist_ok=True)
    settings_path().write_text(json.dumps({**DEFAULTS, **s}, indent=2), "utf-8")


def rule_installed() -> bool:
    return os.path.exists(SUDOERS)


def _run(cmd: list[str], timeout: float = 15) -> tuple[int, str]:
    """Befehl ausführen, Ausgabe einsammeln (nie interaktiv)."""
    try:
        # unter Windows ohne aufblitzendes Fenster (der Dienst läuft mit pythonw.exe, ohne eigenes Fenster)
        extra = {"creationflags": 0x08000000} if sys.platform == "win32" else {}
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                           errors="replace", **extra)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except (OSError, subprocess.SubprocessError) as e:
        return 127, str(e)


# ---------- Systemzustand lesen ----------
def parse_batt(out: str) -> dict:
    """``pmset -g batt`` → Netzteil ja/nein, Ladestand in Prozent (None ohne Akku, z. B. Mac mini)."""
    ac = None
    if "'AC Power'" in out:
        ac = True
    elif "'Battery Power'" in out:
        ac = False
    m = re.search(r"InternalBattery[^\t]*\t\s*(\d{1,3})%", out) or re.search(r"(\d{1,3})%;", out)
    pct = int(m.group(1)) if m else None
    return {"ac": ac if pct is not None or ac is not None else None, "pct": pct, "has_battery": pct is not None}


def parse_clamshell(out: str) -> bool | None:
    """``ioreg -r -k AppleClamshellState`` → Deckel zu? (None: kein Deckel, z. B. iMac)."""
    m = re.search(r'"AppleClamshellState"\s*=\s*(Yes|No)', out)
    return None if not m else m.group(1) == "Yes"


def parse_sleep_disabled(out: str) -> bool | None:
    """``pmset -g`` → ist der Ruhezustand per ``disablesleep`` ausgeschaltet?"""
    m = re.search(r"SleepDisabled\s+(\d)", out)
    return None if not m else m.group(1) == "1"


# ---------- Wach halten, solange der Scanner läuft ----------
class Wachhalter:
    """Hält den Mac wach, solange der Scanner läuft, und kümmert sich um den zugeklappten Betrieb.

    Alle 10 Sekunden: Netzteil/Akku und Deckel prüfen, ``disablesleep`` passend schalten, beim
    Zuklappen den Bildschirm ausschalten. Läuft nur auf macOS; anderswo tut er nichts."""

    POLL = 10.0

    def __init__(self, run=_run, popen=subprocess.Popen, platform: str = sys.platform, settings=load_settings,
                 rule=rule_installed, service: bool = False, enabled: bool = True, notify: bool = True):
        self.mac = platform == "darwin"
        self.run, self.popen, self.settings, self.rule = run, popen, settings, rule
        self.service = service
        self.enabled = enabled and self.mac
        self.notify_on = notify
        self.caff = None
        self.sd_by_us = False          # wir haben disablesleep eingeschaltet
        self.lid_since = 0.0           # Deckel zu seit
        self.display_off_done = False
        self.low_noted = False
        self.sd_retry_at = 0.0         # nach einem gescheiterten Umschalten nicht ständig neu versuchen
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.state: dict = {"mac": self.mac, "dienst": service, "aktiv": self.enabled}

    # -- Prozesse --
    def _caffeinate(self, on: bool) -> None:
        alive = self.caff is not None and self.caff.poll() is None
        if on and not alive:
            try:
                self.caff = self.popen([CAFFEINATE, "-i", "-s", "-w", str(os.getpid())],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                self.caff = None
        elif not on and alive:
            try:
                self.caff.terminate()
            except OSError:
                pass
            self.caff = None

    def _set_sleep_disabled(self, on: bool, now: float = 0.0) -> bool:
        if now and now < self.sd_retry_at:
            return False
        code, _ = self.run([SUDO, "-n", PMSET, "-a", "disablesleep", "1" if on else "0"])
        if code == 0:
            self.sd_by_us = on
        elif now:
            self.sd_retry_at = now + 600
        return code == 0

    def _notify(self, text: str) -> None:
        if self.notify_on:
            self.run([OSASCRIPT, "-e", f'display notification "{text}" with title "Vinted Snipe"'])

    # -- Ablauf --
    def start(self) -> None:
        if not self.enabled:
            return
        self._caffeinate(True)
        self._thread = threading.Thread(target=self._loop, name="wachhalter", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        if not self.enabled:
            return
        if self.sd_by_us:                      # Ruhezustand wieder erlauben
            self._set_sleep_disabled(False)
        self._caffeinate(False)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as e:             # nie den Scanner stören
                self.state["fehler"] = str(e)
            self._stop.wait(self.POLL)

    def tick(self, now: float | None = None) -> dict:
        now = now or time.time()
        s = self.settings()
        batt = parse_batt(self.run([PMSET, "-g", "batt"])[1])
        lid = parse_clamshell(self.run([IOREG, "-r", "-k", "AppleClamshellState", "-d", "4"])[1])
        sd = parse_sleep_disabled(self.run([PMSET, "-g"])[1])
        if sd is None:                         # nicht ablesbar: dann gilt, was wir selbst geschaltet haben
            sd = self.sd_by_us
        on_power = batt["ac"] is not False
        pct = batt["pct"]
        low = not on_power and pct is not None and pct <= int(s["akku_min"])
        rule = self.rule()
        want = bool(s["zugeklappt"]) and rule and (on_power or (bool(s["mit_akku"]) and not low))
        # Akku fast leer: nichts mehr wach halten, der Mac folgt wieder seinen Energieeinstellungen
        self._caffeinate(not low)
        if low and not self.low_noted:
            self.low_noted = True
            self._notify(f"Akku bei {pct} %: Der Mac darf wieder schlafen. Am Netzteil geht es weiter.")
        elif not low:
            self.low_noted = False
        # zugeklappt weiterlaufen: disablesleep passend schalten
        if want and not sd:
            if self._set_sleep_disabled(True, now):
                sd = True
        elif want and sd:
            self.sd_by_us = True               # z. B. nach einem Neustart des Dienstes: wieder unsere Sache
        elif not want and sd and self.sd_by_us:
            if self._set_sleep_disabled(False, now):
                sd = False
                if lid:                        # schon zugeklappt (z. B. Netzteil gezogen): jetzt schlafen
                    self._notify("Netzteil getrennt: Der zugeklappte Mac schläft jetzt.")
                    self.run([PMSET, "sleepnow"])
        # zugeklappt und wach: Bildschirm einmal ausschalten
        if lid:
            if not self.lid_since:
                self.lid_since, self.display_off_done = now, False
            if sd and not self.display_off_done and now - self.lid_since >= 5:
                self.run([PMSET, "displaysleepnow"])
                self.display_off_done = True
        else:
            self.lid_since = 0.0
        self.state = {"mac": self.mac, "dienst": self.service, "aktiv": True,
                      "wach": self.caff is not None and self.caff.poll() is None,
                      "zugeklappt": bool(s["zugeklappt"]), "mit_akku": bool(s["mit_akku"]),
                      "akku_min": int(s["akku_min"]), "freigabe": rule, "schlaf_aus": bool(sd),
                      "deckel_zu": lid, "akku": pct, "netzteil": on_power if batt["has_battery"] else None,
                      "zugeklappt_jetzt": want, "ts": now}
        return self.state

    def status(self) -> dict:
        if not self.mac:
            return {"mac": False, "dienst": self.service, "aktiv": False}
        return dict(self.state)


# ---------- Hilfen für den Start ----------
def port_open(port: int, host: str = "127.0.0.1") -> bool:
    try:
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False


def blocked_lines(up: dict | None) -> list[str]:
    """Hinweis für „dienst status“, wenn Vinted den Scanner gerade blockiert."""
    b = (up or {}).get("blocked")
    if not b:
        return []
    since = time.strftime("%d.%m. %H:%M", time.localtime(b.get("since") or time.time()))
    return [f"⚠ Vinted blockiert die Abrufe seit {since} (Browser-Prüfung). Der Scanner pausiert und "
            f"versucht es in {max(1, round((b.get('next_in') or 0) / 60))} Min. mit einem einzelnen Abruf.",
            "  Mehr dazu: python3 -m vinted_snipe pruefen"]


def running_instance(port: int) -> dict | None:
    """Antwortet unter dem Port schon Vinted Snipe? Dann dessen Status."""
    # /api/v3/ping antwortet auch mit Konten ohne Anmeldung; ältere Versionen kennen nur /api/v3/pulse
    for path in ("/api/v3/ping", "/api/v3/pulse"):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=3) as r:
                data = json.loads(r.read().decode("utf-8"))
            if isinstance(data, dict) and "phase" in data:
                return data
        except (OSError, ValueError):
            continue
    return None


def build_id() -> str:
    """Kennung des Programmstands (ändert sich mit jedem Update), um alte Hintergrund-Versionen zu erkennen."""
    import hashlib
    base = Path(__file__).resolve().parent
    h = hashlib.sha1()
    for p in sorted(list(base.glob("*.py")) + list((base / "static").glob("*.html"))):
        h.update(p.name.encode())
        h.update(p.read_bytes())
    return h.hexdigest()[:10]


def redirect_output() -> None:
    """Im Dienst: Ausgaben ins Protokoll ``dienst.log`` (wird ab 5 MB neu begonnen)."""
    p = log_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        if p.exists() and p.stat().st_size > LOG_MAX:
            os.replace(p, p.with_suffix(".log.1"))
    except OSError:
        pass
    f = open(p, "a", buffering=1, encoding="utf-8")
    os.dup2(f.fileno(), 1)
    os.dup2(f.fileno(), 2)
    sys.stdout = sys.stderr = f
    print(f"\n=== Start {time.strftime('%Y-%m-%d %H:%M:%S')} (PID {os.getpid()}) ===")


def plist_dict(python: str, port: int) -> dict:
    prog = str(program_dir())
    return {
        "Label": LABEL,
        "ProgramArguments": [python, "-m", "vinted_snipe", "web", "--no-browser", "--port", str(port), "--dienst"],
        "WorkingDirectory": prog,
        "EnvironmentVariables": {"PYTHONPATH": prog, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8",
                                 "LANG": "de_DE.UTF-8"},
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 30,
        "ExitTimeOut": 90,                     # Zeit für die Sicherung beim Beenden
        "ProcessType": "Standard",
        "StandardOutPath": str(start_log_path()),
        "StandardErrorPath": str(start_log_path()),
    }


def sudoers_text(user: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}", user or ""):
        raise ValueError(f"Ungewöhnlicher Benutzername: {user!r}")
    return ("# Vinted Snipe: Ruhezustand beim Zuklappen aus- und wieder einschalten, ohne Passwort.\n"
            "# Erlaubt genau diese zwei Befehle. Entfernen: python3 -m vinted_snipe dienst entfernen\n"
            f"{user} ALL=(root) NOPASSWD: {PMSET} -a disablesleep 0, {PMSET} -a disablesleep 1\n")


def copy_program(src: Path | None = None, dst: Path | None = None) -> Path:
    """Paket nach ``~/.vinted-snipe/programm/vinted_snipe`` kopieren (alte Kopie wird ersetzt)."""
    src = (src or Path(__file__).resolve().parent).resolve()
    dst = dst or program_dir() / "vinted_snipe"
    if dst.exists() and dst.resolve() == src:
        return dst
    if dst.exists():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    return dst


# ---------- Befehle ----------
class Dienst:
    """Die Befehle hinter ``python3 -m vinted_snipe dienst …`` (macOS)."""

    def __init__(self, run=_run, interactive=None, out=print, ask=input, platform: str = sys.platform):
        self.run = run
        self.interactive = interactive or (lambda cmd: subprocess.run(cmd).returncode)
        self.out = out
        self.ask = ask
        self.mac = platform == "darwin"

    @property
    def domain(self) -> str:
        return f"gui/{os.getuid()}"

    def loaded(self) -> tuple[bool, int | None]:
        code, out = self.run([LAUNCHCTL, "print", f"{self.domain}/{LABEL}"])
        if code != 0:
            return False, None
        m = re.search(r"\bpid = (\d+)", out)
        return True, int(m.group(1)) if m else None

    def bootout(self) -> None:
        if self.run([LAUNCHCTL, "bootout", f"{self.domain}/{LABEL}"])[0] != 0 and plist_path().exists():
            self.run([LAUNCHCTL, "unload", "-w", str(plist_path())])

    def bootstrap(self) -> bool:
        """Dienst bei macOS anmelden. Direkt nach dem Abmelden lehnt launchd das oft kurz ab
        („Bootstrap failed: 5“), und „launchctl load“ meldet Fehler nicht im Rückgabewert –
        deshalb mehrmals versuchen und am Ende nachsehen, ob der Dienst wirklich angemeldet ist."""
        self.last_error = ""
        for attempt in range(6):
            code, out = self.run([LAUNCHCTL, "bootstrap", self.domain, str(plist_path())])
            if code == 0 and self.loaded()[0]:
                return True
            self.last_error = (out or "").strip()
            if self.loaded()[0]:
                return True
            time.sleep(2 + attempt)
        self.run([LAUNCHCTL, "load", "-w", str(plist_path())])
        return self.loaded()[0]

    def wait_unloaded(self, port: int, seconds: float = 120) -> None:
        """Nach dem Abmelden warten, bis der alte Dienst wirklich beendet ist (er sichert noch)."""
        end = time.time() + seconds
        for _ in range(int(seconds * 4)):
            if not self.loaded()[0] and not port_open(port):
                return
            if time.time() > end:
                return
            time.sleep(0.25)

    def sleep_disabled(self) -> bool | None:
        return parse_sleep_disabled(self.run([PMSET, "-g"])[1])

    def install_rule(self) -> bool:
        user = getpass.getuser()
        try:
            text = sudoers_text(user)
        except ValueError as e:
            self.out(f"   ✗ {e} – zugeklappt weiterlaufen wird nicht eingerichtet.")
            return False
        tmp = data_dir() / "sudoers-vinted-snipe.tmp"
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(text, "utf-8")
        self.out("   macOS fragt jetzt nach deinem Mac-Passwort (das, mit dem du dich anmeldest).")
        self.out("   Beim Tippen erscheinen keine Zeichen – das ist normal. Danach Enter drücken.")
        try:
            if self.interactive([SUDO, VISUDO, "-cf", str(tmp)]) != 0:
                self.out("   ✗ Die Freigabe konnte nicht geprüft werden. Zugeklappt weiterlaufen bleibt aus.")
                return False
            if self.interactive([SUDO, INSTALL, "-m", "0440", "-o", "root", "-g", "wheel", str(tmp), SUDOERS]) != 0:
                self.out("   ✗ Die Freigabe konnte nicht gespeichert werden. Zugeklappt weiterlaufen bleibt aus.")
                return False
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
        ok = self.run([SUDO, "-n", PMSET, "-a", "disablesleep", "0"])[0] == 0
        self.out("   ✓ eingerichtet" if ok else "   ✗ Die Freigabe wirkt nicht (sudo fragt weiter nach dem Passwort).")
        return ok

    def start(self, port: int = 8000, zugeklappt: bool | None = None, mit_akku: bool = False,
              akku_min: int = 30, open_browser: bool = True, python: str | None = None) -> int:
        if not self.mac:
            self.out("Den Dauerbetrieb gibt es für macOS und Windows. Auf anderen Systemen: das Programm in "
                     "einem Fenster laufen lassen (python3 -m vinted_snipe) und den Ruhezustand in den "
                     "Energieeinstellungen ausschalten.")
            return 1
        self.out("Vinted Snipe – Dauerbetrieb einrichten\n")
        was_loaded, _ = self.loaded()
        if was_loaded:
            self.out("• Laufender Hintergrunddienst wird für das Update angehalten (er sichert noch) …")
            self.bootout()
            self.wait_unloaded(port)
            time.sleep(2)                      # launchd braucht nach dem Abmelden einen Moment
        if port_open(port):
            if running_instance(port):
                self.out("✗ Vinted Snipe läuft gerade in einem Terminal-Fenster. Beende es dort mit Strg + C\n"
                         "  und führe diesen Befehl dann noch einmal aus.")
            else:
                self.out(f"✗ Port {port} ist von einem anderen Programm belegt. Nimm einen anderen, z. B.:\n"
                         f"  python3 -m vinted_snipe dienst start --port 8080")
            return 1
        self.out(f"1/3 Programm kopieren nach {program_dir()} …")
        copy_program()
        self.out("   ✓ kopiert")
        s = load_settings()
        self.out("2/3 Auch zugeklappt weiterlaufen?")
        if zugeklappt is None:
            self.out("   Ein MacBook schläft beim Zuklappen sofort ein, dann pausiert der Scanner. Damit er\n"
                     "   zugeklappt weiterläuft, darf er den Ruhezustand ausschalten – nur solange er läuft und\n"
                     "   der Mac am Netzteil hängt" + (f" (oder der Akku über {akku_min} % hat)" if mit_akku else "") +
                     ". Dafür braucht es einmal dein Mac-Passwort.")
            if rule_installed():
                zugeklappt = True
                self.out("   ✓ ist schon eingerichtet")
            else:
                try:
                    a = self.ask("   Zugeklappt weiterlaufen? [J/n] ").strip().lower()
                except EOFError:
                    a = "n"
                zugeklappt = a in ("", "j", "ja", "y", "yes")
        if zugeklappt and not rule_installed():
            zugeklappt = self.install_rule()
        elif zugeklappt:
            self.out("   ✓ Freigabe vorhanden")
        else:
            self.out("   – nein: zugeklappt schläft der Mac wie gewohnt (aufgeklappt läuft der Scanner weiter)")
        s.update({"zugeklappt": bool(zugeklappt), "mit_akku": bool(mit_akku), "akku_min": int(akku_min)})
        save_settings(s)
        self.out("3/3 Hintergrunddienst starten …")
        plist_path().parent.mkdir(parents=True, exist_ok=True)
        with open(plist_path(), "wb") as f:
            plistlib.dump(plist_dict(python or sys.executable, port), f)
        if not self.bootstrap():
            self.out("   ✗ macOS hat den Dienst nicht gestartet." +
                     (f" Meldung: {self.last_error}" if getattr(self, "last_error", "") else ""))
            self.out("   Führe denselben Befehl in einer Minute noch einmal aus. Hilft das nicht, starte den Mac neu.")
            return 1
        up, told, t0 = None, False, time.time()
        for _ in range(360):                   # bis 3 Min.: große Datenbanken brauchen beim Start etwas
            up = running_instance(port)
            if up:
                break
            loaded, pid = self.loaded()
            if not loaded:
                break
            if not told and time.time() - t0 > 15:
                self.out("   … startet noch (die Datenbank wird vorbereitet, das kann ein bis zwei Minuten dauern)")
                told = True
            time.sleep(0.5)
        if not up:
            loaded, pid = self.loaded()
            if loaded and pid:
                self.out("   … läuft, braucht aber noch etwas zum Start. In ein, zwei Minuten prüfen mit:\n"
                         "     python3 -m vinted_snipe dienst status")
                return 0
            self.out("   ✗ Der Dienst antwortet nicht. Letzte Zeilen des Protokolls:")
            for line in tail(start_log_path(), 12) + tail(log_path(), 12):
                self.out("     " + line)
            return 1
        url = f"http://localhost:{port}"
        self.out("   ✓ läuft\n")
        self.out("Fertig. Der Scanner läuft jetzt im Hintergrund – auch wenn du dieses Fenster schließt,\n"
                 "und nach einem Neustart, sobald du angemeldet bist.")
        if zugeklappt:
            self.out("Zugeklappt läuft er weiter, solange der Mac am Netzteil hängt" +
                     (f" oder der Akku über {akku_min} % hat" if mit_akku else "") + ".\n"
                     "Wichtig: Zugeklappt und wach wird ein MacBook warm. Nicht in eine Tasche oder unter eine\n"
                     "Decke legen, solange es am Netzteil läuft.")
        self.out(f"\nOberfläche: {url}\nStatus:     python3 -m vinted_snipe dienst status\n"
                 "Beenden:    python3 -m vinted_snipe dienst stop")
        self.out("macOS meldet eventuell „Hintergrundobjekt hinzugefügt“ – das ist dieser Dienst. Bitte erlaubt lassen.")
        if open_browser:
            self.run([OPEN, url])
        return 0

    def stop(self, quiet: bool = False) -> int:
        if not self.mac:
            self.out("Der Dauerbetrieb gibt es nur auf macOS.")
            return 1
        was, _ = self.loaded()
        self.bootout()
        try:
            plist_path().unlink()
        except OSError:
            pass
        time.sleep(1.0)
        if self.sleep_disabled():          # Sicherheitsnetz, falls der Scanner nicht sauber beendet wurde
            if self.run([SUDO, "-n", PMSET, "-a", "disablesleep", "0"])[0] != 0:
                self.out("Der Ruhezustand ist noch ausgeschaltet. macOS fragt nach deinem Passwort, um ihn wieder einzuschalten:")
                self.interactive([SUDO, PMSET, "-a", "disablesleep", "0"])
        if not quiet:
            self.out("✓ Hintergrunddienst beendet. Der Mac schläft wieder wie gewohnt." if was else
                     "Der Hintergrunddienst lief nicht. Der Mac schläft wie gewohnt.")
            self.out("Wieder starten: python3 -m vinted_snipe dienst start")
        return 0

    def remove(self) -> int:
        self.stop(quiet=True)
        if rule_installed():
            self.out("Die Freigabe für den zugeklappten Betrieb wird entfernt – macOS fragt nach deinem Passwort:")
            self.interactive([SUDO, "/bin/rm", "-f", SUDOERS])
        shutil.rmtree(program_dir(), ignore_errors=True)
        try:
            settings_path().unlink()
        except OSError:
            pass
        self.out("✓ Dienst, Programmkopie und Freigabe entfernt. Deine Daten in "
                 f"{data_dir()} bleiben erhalten.")
        return 0

    def status(self, port: int = 8000) -> int:
        if not self.mac:
            self.out("Der Dauerbetrieb gibt es nur auf macOS.")
            return 1
        loaded, pid = self.loaded()
        s = load_settings()
        up = running_instance(port)
        self.out("Hintergrunddienst: " + ("läuft" + (f" (PID {pid})" if pid else "") if loaded and pid else
                                         "eingerichtet, startet gerade neu" if loaded else "aus"))
        self.out(f"Oberfläche:        " + (f"http://localhost:{port} antwortet" if up else "antwortet nicht"))
        if up:
            self.out(f"Scanner:           {up.get('phase')} · {up.get('rate')} Anfragen/Min. · "
                     f"{up.get('sales')} Verkäufe erkannt")
            for line in blocked_lines(up):
                self.out(line)
        batt = parse_batt(self.run([PMSET, "-g", "batt"])[1])
        lid = parse_clamshell(self.run([IOREG, "-r", "-k", "AppleClamshellState", "-d", "4"])[1])
        self.out("Zugeklappt:        " + ("eingerichtet" + (f", auch mit Akku über {s['akku_min']} %" if s["mit_akku"]
                                                           else ", nur am Netzteil") if s["zugeklappt"] and rule_installed()
                                         else "aus (zugeklappt schläft der Mac)"))
        self.out("Ruhezustand:       " + ("ausgeschaltet (Mac bleibt auch zugeklappt wach)" if self.sleep_disabled()
                                         else "normal"))
        if batt["has_battery"]:
            self.out(f"Strom:             {'Netzteil' if batt['ac'] else 'Akku'}, {batt['pct']} %"
                     + (" · Deckel zu" if lid else ""))
        lines = tail(log_path(), 6)
        if lines:
            self.out("Letzte Protokollzeilen:")
            for line in lines:
                self.out("  " + line)
        return 0

    def log(self, n: int = 40) -> int:
        lines = tail(start_log_path(), 10) + tail(log_path(), n)
        self.out("\n".join(lines) if lines else "Noch kein Protokoll.")
        return 0


def cmd_prefix(platform: str = sys.platform) -> str:
    """So startet man das Programm auf diesem System (für Hinweise)."""
    return "py -m vinted_snipe" if platform == "win32" else "python3 -m vinted_snipe"


def wachhalter(service: bool = False, enabled: bool = True, platform: str = sys.platform):
    """Wachhalter passend zum System: macOS (caffeinate/pmset) oder Windows (Energieeinstellungen)."""
    if platform == "win32":
        from .dienst_win import WinWachhalter
        return WinWachhalter(service=service, enabled=enabled)
    return Wachhalter(service=service, enabled=enabled, platform=platform)


def tail(path: Path, n: int) -> list[str]:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 64_000))
            return f.read().decode("utf-8", "replace").splitlines()[-n:]
    except OSError:
        return []


def main(args) -> int:
    if sys.platform == "win32":
        from . import dienst_win as W
        if args.aktion == "lauf":
            return W.supervise(args.port)
        d = W.DienstWin()
        if args.aktion == "stop":
            return d.stop(port=args.port)
    else:
        d = Dienst()
        if args.aktion == "lauf":
            print("„dienst lauf“ gibt es nur unter Windows.")
            return 1
    if args.aktion == "start":
        if sys.platform == "win32":
            return d.start(port=args.port, zugeklappt=args.zugeklappt, mit_akku=args.mit_akku,
                           akku_min=args.akku_min, open_browser=not args.no_browser,
                           netz=getattr(args, "netz", None), boot=getattr(args, "beim_hochfahren", None))
        return d.start(port=args.port, zugeklappt=args.zugeklappt, mit_akku=args.mit_akku,
                       akku_min=args.akku_min, open_browser=not args.no_browser)
    if args.aktion == "stop":
        return d.stop()
    if args.aktion == "entfernen":
        return d.remove()
    if args.aktion == "log":
        return d.log()
    return d.status(port=args.port)
