"""Dauerbetrieb unter Windows: Der Scanner läuft im Hintergrund, bis du ihn abschaltest.

    py -m vinted_snipe dienst start      # einrichten und starten (auch nach einem Update)
    py -m vinted_snipe dienst status     # läuft er?
    py -m vinted_snipe dienst stop       # beenden, der Laptop schläft wieder normal
    py -m vinted_snipe dienst entfernen  # wie stop, dazu die Programmkopie löschen

Wie es funktioniert
-------------------
* **Autostart (Aufgabenplanung):** ``dienst start`` legt die Aufgabe „Vinted Snipe“ an. Windows startet
  den Scanner damit bei jeder Anmeldung, ohne Fenster (``pythonw.exe``), auch mit Akku und ohne
  Zeitlimit. Klappt das nicht, kommt stattdessen eine kleine Datei in den Autostart-Ordner.
* **Aufpasser:** Die Aufgabe startet nicht den Scanner selbst, sondern ``dienst lauf``. Der startet den
  Scanner und nach einem Absturz neu (nach 30 Sekunden, bei wiederholten Abstürzen später).
* **Sauber beenden:** ``dienst stop`` legt die Datei ``dienst.stop`` an. Der Scanner sieht sie innerhalb
  von 2 Sekunden, sichert wie bei Strg + C und beendet sich, danach auch der Aufpasser.
* **Wach bleiben:** Solange der Scanner läuft, meldet er Windows „System wird gebraucht“. Der Laptop
  schläft dann nicht ein, der Bildschirm darf trotzdem ausgehen. Bei fast leerem Akku gibt er das frei.
* **Zugeklappt:** Was beim Zuklappen passiert, ist eine Energieeinstellung. Auf Wunsch stellt der
  Scanner sie auf „Nichts unternehmen“ – nur am Netzteil (auf Wunsch auch mit Akku) und nur, solange er
  läuft. Beim Beenden stellt er den alten Wert wieder her.
* **Server-Betrieb (alter PC):** Auf Wunsch ist die Oberfläche im Netz erreichbar – nur mit Anmeldung
  (Konten, siehe ``nutzer``). Dazu kommt eine Firewall-Regel „Vinted Snipe“ für private Netzwerke. Mit
  „auch ohne Anmeldung bei Windows“ startet der Scanner schon beim Hochfahren (Aufgabe mit gespeichertem
  Windows-Passwort; das Passwort fragt Windows selbst ab, es geht nie durch dieses Programm).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from xml.sax.saxutils import escape

from . import dienst as D

TASK = "Vinted Snipe"
CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
CMD = "py -m vinted_snipe"
LID_QUERY = ["powercfg", "/query", "SCHEME_CURRENT", "SUB_BUTTONS", "LIDACTION"]


# ---------- Pfade ----------
def stop_flag() -> Path:
    return D.data_dir() / "dienst.stop"


def pid_path() -> Path:
    return D.data_dir() / "dienst.pid"


def task_xml_path() -> Path:
    return D.data_dir() / "aufgabe.xml"


def startup_dir() -> Path:
    return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / \
        "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def startup_file() -> Path:
    return startup_dir() / "Vinted Snipe.cmd"


def pythonw(python: str | None = None) -> str:
    """``pythonw.exe`` neben dem laufenden Python: startet ohne Fenster."""
    exe = python or sys.executable
    m = re.search(r"(?i)python(3(\.\d+)?)?\.exe$", exe)
    if not m:
        return exe
    w = exe[:m.start()] + "pythonw.exe"
    # gibt es pythonw.exe nicht (selten), läuft es eben mit python.exe – dann mit Fenster
    return w if os.path.exists(w) or not os.path.exists(exe) else exe


def log(text: str) -> None:
    """Zeile ins Protokoll (der Aufpasser hat kein Fenster)."""
    try:
        D.log_path().parent.mkdir(parents=True, exist_ok=True)
        with open(D.log_path(), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [Aufpasser] {text}\n")
    except OSError:
        pass


# ---------- Energie: wach halten, Akku, Zuklappen ----------
def parse_lid(out: str) -> tuple[int, int] | None:
    """``powercfg /query … LIDACTION`` → (Netzteil, Akku). Die Ausgabe ist übersetzt („Index der aktuellen
    Wechselstromeinstellung“ / „Current AC Power Setting Index“), die Werte stehen immer als 0x… am
    Zeilenende: zuerst Netzteil, dann Akku."""
    vals = re.findall(r":\s*0x([0-9a-fA-F]{8})\s*$", out or "", re.M)
    if len(vals) < 2:
        return None
    return int(vals[-2], 16), int(vals[-1], 16)


class WinPower:
    """Die Windows-Schnittstellen hinter dem Wachhalter (in Tests ersetzt)."""

    def __init__(self, run=None):
        self.run = run or D._run

    def set_awake(self, on: bool) -> bool:
        try:
            import ctypes
            flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0)
            return bool(ctypes.windll.kernel32.SetThreadExecutionState(flags))
        except Exception:
            return False

    def power(self) -> dict:
        try:
            import ctypes

            class SPS(ctypes.Structure):
                _fields_ = [("ac", ctypes.c_ubyte), ("flag", ctypes.c_ubyte), ("pct", ctypes.c_ubyte),
                            ("saver", ctypes.c_ubyte), ("life", ctypes.c_ulong), ("full", ctypes.c_ulong)]
            s = SPS()
            if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(s)):
                raise OSError
        except Exception:
            return {"ac": None, "pct": None, "has_battery": False}
        has = s.flag not in (128, 255)
        return {"ac": None if s.ac == 255 else s.ac == 1, "pct": s.pct if has and s.pct <= 100 else None,
                "has_battery": has}

    def lid(self) -> tuple[int, int] | None:
        code, out = self.run(LID_QUERY)
        return parse_lid(out) if code == 0 else None

    def set_lid(self, ac: int, dc: int) -> bool:
        ok = self.run(["powercfg", "/setacvalueindex", "SCHEME_CURRENT", "SUB_BUTTONS", "LIDACTION", str(ac)])[0] == 0
        ok = self.run(["powercfg", "/setdcvalueindex", "SCHEME_CURRENT", "SUB_BUTTONS", "LIDACTION", str(dc)])[0] == 0 and ok
        return self.run(["powercfg", "/setactive", "SCHEME_CURRENT"])[0] == 0 and ok


class WinWachhalter:
    """Hält den Windows-Laptop wach, solange der Scanner läuft, und stellt auf Wunsch das Zuklappen auf
    „Nichts unternehmen“. Gleiche Schnittstelle wie ``dienst.Wachhalter`` (start, stop, status)."""

    POLL = 10.0
    LID_EVERY = 60.0

    def __init__(self, service: bool = False, enabled: bool = True, power: WinPower | None = None,
                 settings=D.load_settings, save=D.save_settings):
        self.service = service
        self.enabled = enabled
        self.pw = power or WinPower()
        self.settings, self.save = settings, save
        self.awake = False
        self.lid_by_us = False
        self.lid_ok: bool | None = None
        self.lid_now: tuple[int, int] | None = None
        self.lid_checked = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.state: dict = {"mac": False, "win": True, "dienst": service, "aktiv": enabled}

    def start(self) -> None:
        if not self.enabled:
            return
        self._thread = threading.Thread(target=self._loop, name="wachhalter", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)      # beim Ende des Threads gibt Windows „wach“ selbst frei
        if self.enabled:
            self.restore_lid()

    def _loop(self) -> None:
        # „wach“ gilt je Thread: deshalb hier im eigenen, dauerhaft laufenden Thread setzen
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as e:             # nie den Scanner stören
                self.state["fehler"] = str(e)
            self._stop.wait(self.POLL)
        self.pw.set_awake(False)

    def restore_lid(self) -> None:
        s = self.settings()
        orig = s.get("lid_orig")
        if orig and self.pw.set_lid(int(orig[0]), int(orig[1])):
            s.pop("lid_orig", None)
            self.save(s)
            self.lid_by_us = False

    def tick(self, now: float | None = None) -> dict:
        now = now or time.time()
        s = self.settings()
        p = self.pw.power()
        on_power = p["ac"] is not False
        pct = p["pct"]
        low = not on_power and pct is not None and pct <= int(s["akku_min"])
        want_awake = not low                   # Akku fast leer: Windows darf wieder schlafen
        if self.awake != want_awake:
            ok = self.pw.set_awake(want_awake)
            self.awake = want_awake and ok
        want_ac = bool(s["zugeklappt"])
        want_dc = want_ac and bool(s["mit_akku"]) and not low
        if now - self.lid_checked >= self.LID_EVERY or self.lid_now is None:
            self.lid_checked = now
            self.lid_now = self.pw.lid()
            cur = self.lid_now
            if cur is not None:
                orig = s.get("lid_orig")
                if want_ac:
                    target = (0, 0 if want_dc else int((orig or cur)[1]))
                    if cur != target:
                        if not orig:               # Ausgangswert merken, bevor wir ihn ändern
                            s["lid_orig"] = list(cur)
                            self.save(s)
                        self.lid_ok = self.pw.set_lid(*target)
                        if self.lid_ok:
                            self.lid_now = target
                    else:
                        self.lid_ok = True
                    self.lid_by_us = bool(s.get("lid_orig"))
                elif orig:                         # nicht mehr gewünscht: alten Wert zurück
                    self.restore_lid()
                    self.lid_now = self.pw.lid()
        lid = self.lid_now
        self.state = {"mac": False, "win": True, "dienst": self.service, "aktiv": True, "wach": self.awake,
                      "zugeklappt": want_ac, "mit_akku": bool(s["mit_akku"]), "akku_min": int(s["akku_min"]),
                      "freigabe": self.lid_ok is not False, "schlaf_aus": bool(lid and lid[0] == 0),
                      "deckel_zu": None, "akku": pct, "netzteil": on_power if p["has_battery"] else None,
                      "zugeklappt_jetzt": bool(lid and lid[0 if on_power else 1] == 0), "ts": now}
        return self.state

    def status(self) -> dict:
        if not self.enabled:
            return {"mac": False, "win": True, "dienst": self.service, "aktiv": False}
        return dict(self.state)


# ---------- Aufgabe (Autostart) ----------
def task_xml(python: str, port: int, user: str, boot: bool = False) -> str:
    """Aufgabe für die Aufgabenplanung: bei Anmeldung (oder mit ``boot`` schon beim Hochfahren, dann mit
    gespeichertem Passwort), ohne Fenster, auch mit Akku, ohne Zeitlimit (Standard wären 3 Tage), nur
    eine Instanz."""
    prog = str(D.program_dir())
    trigger = ("""    <BootTrigger>
      <Enabled>true</Enabled>
      <Delay>PT1M</Delay>
    </BootTrigger>""" if boot else f"""    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{escape(user)}</UserId>
    </LogonTrigger>""")
    logon = "Password" if boot else "InteractiveToken"
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Vinted Snipe: Markt-Scanner im Dauerbetrieb. Beenden: {CMD} dienst stop</Description>
  </RegistrationInfo>
  <Triggers>
{trigger}
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{escape(user)}</UserId>
      <LogonType>{logon}</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>999</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(python)}</Command>
      <Arguments>-m vinted_snipe dienst lauf --port {int(port)}</Arguments>
      <WorkingDirectory>{escape(prog)}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def startup_cmd(python: str, port: int) -> str:
    return ("@echo off\r\n"
            "rem Vinted Snipe: startet den Markt-Scanner bei der Anmeldung. Entfernen: "
            f"{CMD} dienst stop\r\n"
            f'cd /d "{D.program_dir()}"\r\n'
            f'start "" "{python}" -m vinted_snipe dienst lauf --port {int(port)}\r\n')


def current_user() -> str:
    user = os.environ.get("USERNAME") or ""
    dom = os.environ.get("USERDOMAIN") or ""
    return f"{dom}\\{user}" if dom and user else user


# ---------- Aufpasser ----------
def child_env() -> dict:
    env = dict(os.environ)
    env.update({"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"})
    env["PYTHONPATH"] = str(D.program_dir())
    return env


def supervise(port: int, python: str | None = None, popen=subprocess.Popen, sleep=time.sleep,
              running=D.running_instance, clock=time.time) -> int:
    """``dienst lauf``: Scanner starten und nach einem Absturz neu starten, bis ``dienst stop``."""
    if running(port):
        log(f"Auf Port {port} läuft schon Vinted Snipe – nichts zu tun.")
        return 0
    try:
        stop_flag().unlink()
    except OSError:
        pass
    pid_path().parent.mkdir(parents=True, exist_ok=True)
    pid_path().write_text(str(os.getpid()), "utf-8")
    exe = pythonw(python)
    fails = 0
    try:
        while True:
            t0 = clock()
            log("Scanner wird gestartet")
            child = popen(scanner_cmd(exe, port, D.load_settings()),
                          cwd=str(D.program_dir()), env=child_env(), creationflags=CREATE_NO_WINDOW,
                          stdin=subprocess.DEVNULL)
            code = child.wait()
            if stop_flag().exists() or code == 0:
                log("Scanner beendet")
                return 0
            fails = fails + 1 if clock() - t0 < 300 else 1
            wait = min(600, 30 * fails)
            log(f"Scanner unerwartet beendet (Code {code}) – Neustart in {wait} s")
            for _ in range(wait):
                if stop_flag().exists():
                    return 0
                sleep(1)
    finally:
        try:
            pid_path().unlink()
        except OSError:
            pass


def scanner_cmd(exe: str, port: int, settings: dict) -> list[str]:
    """Befehl für den Scanner. Mit ``netz`` aus dem Heimnetz erreichbar (nur mit Konten, siehe server.serve).
    Der Datenpfad steht fest drin: Beim Start vor der Anmeldung soll er nicht vom Umfeld abhängen."""
    cmd = [exe, "-m", "vinted_snipe", "web", "--no-browser", "--port", str(port), "--dienst",
           "--db", str(D.data_dir() / "data.db")]
    if settings.get("netz"):
        cmd += ["--host", "0.0.0.0"]
    return cmd


FW_RULE = "Vinted Snipe"


def firewall_cmds(port: int) -> tuple[list[str], list[str], list[str]]:
    """Firewall-Regel prüfen, anlegen, löschen (eingehend, TCP-Port, nur private Netzwerke und Domäne)."""
    show = ["netsh", "advfirewall", "firewall", "show", "rule", f"name={FW_RULE}"]
    add = ["netsh", "advfirewall", "firewall", "add", "rule", f"name={FW_RULE}", "dir=in", "action=allow",
           "protocol=TCP", f"localport={int(port)}", "profile=private,domain"]
    delete = ["netsh", "advfirewall", "firewall", "delete", "rule", f"name={FW_RULE}"]
    return show, add, delete


def watch_stop_flag(on_stop, interval: float = 2.0) -> threading.Thread:
    """Im Scanner (Dienst unter Windows): ``dienst.stop`` erscheint → sauber beenden wie bei Strg + C."""
    def loop():
        while True:
            time.sleep(interval)
            if stop_flag().exists():
                on_stop()
                return
    t = threading.Thread(target=loop, name="stop-wache", daemon=True)
    t.start()
    return t


# ---------- Befehle ----------
class DienstWin:
    """Die Befehle hinter ``py -m vinted_snipe dienst …`` (Windows)."""

    def __init__(self, run=None, out=print, ask=input, power: WinPower | None = None, popen=subprocess.Popen,
                 browser=webbrowser.open, wait=time.sleep, secret=None, tty=None, lan=None, konten=None):
        self.run = run or D._run
        self.out, self.ask = out, ask
        import getpass
        self.secret = secret or getpass.getpass
        # Befehl mit Ein- und Ausgabe im Fenster (Windows fragt dort selbst nach dem Passwort)
        self.tty = tty or (lambda cmd: subprocess.call(cmd))
        from .server import lan_addresses
        self.lan = lan or lan_addresses
        self._konten = konten
        self.pw = power or WinPower(self.run)
        self.popen, self.browser, self.wait = popen, browser, wait

    # -- Aufgabe --
    def task_exists(self) -> bool:
        return self.run(["schtasks", "/Query", "/TN", TASK])[0] == 0

    def autostart(self) -> str | None:
        if self.task_exists():
            return "aufgabe"
        if startup_file().exists():
            return "autostart-ordner"
        return None

    def remove_autostart(self) -> None:
        if self.task_exists():
            self.run(["schtasks", "/Delete", "/TN", TASK, "/F"])
        try:
            startup_file().unlink()
        except OSError:
            pass

    def _stop_running(self, port: int, timeout: float = 90.0) -> bool:
        """Laufenden Scanner sauber beenden (er sichert dabei noch). True, wenn der Port danach frei ist."""
        if not D.port_open(port):
            return True
        stop_flag().parent.mkdir(parents=True, exist_ok=True)
        stop_flag().write_text("stop", "utf-8")
        for _ in range(int(timeout * 4)):
            if not D.port_open(port):
                return True
            self.wait(0.25)
        # antwortet nicht: hart beenden
        self.run(["schtasks", "/End", "/TN", TASK])
        try:
            pid = int(pid_path().read_text("utf-8").strip())
            self.run(["taskkill", "/PID", str(pid), "/T", "/F"])
        except (OSError, ValueError):
            pass
        self.wait(1.0)
        return not D.port_open(port)

    def konten(self):
        if self._konten is None:
            from .konten import Konten, konten_path
            self._konten = Konten(konten_path(D.data_dir() / "data.db"))
        return self._konten

    def _yes(self, question: str, default: bool) -> bool:
        try:
            a = self.ask(question + (" [J/n] " if default else " [j/N] ")).strip().lower()
        except EOFError:
            return default
        return default if a == "" else a in ("j", "ja", "y", "yes")

    def _ensure_admin(self) -> bool:
        """Für den Netz-Betrieb: Gibt es ein Admin-Konto? Sonst jetzt anlegen."""
        kt = self.konten()
        if kt.count("admin"):
            names = ", ".join(u["name"] for u in kt.list() if u["role"] == "admin")
            self.out(f"   ✓ Admin-Konto vorhanden ({names})")
            return True
        self.out("   Im Netz geht nur mit Anmeldung. Lege jetzt dein Admin-Konto an (damit meldest du dich an\n"
                 "   und legst später Konten für Kunden an).")
        for _ in range(3):
            try:
                name = self.ask("   Name für dein Konto: ").strip()
                pw = self.secret("   Passwort (mind. 8 Zeichen, wird nicht angezeigt): ")
                if pw != self.secret("   Passwort wiederholen: "):
                    self.out("   ✗ Die beiden Eingaben stimmen nicht überein.")
                    continue
                kt.add(name, pw, "admin")
                self.out(f"   ✓ Admin-Konto „{name}“ angelegt")
                return True
            except ValueError as e:
                self.out(f"   ✗ {e}")
            except (EOFError, KeyboardInterrupt):
                break
        return False

    def _firewall(self, port: int) -> bool:
        show, add, delete = firewall_cmds(port)
        self.run(delete)                        # alte Regel (evtl. anderer Port) ersetzen
        code, out = self.run(add)
        if code == 0:
            self.out(f"   ✓ Firewall: Port {port} für private Netzwerke freigegeben")
            return True
        self.out("   – Die Firewall-Regel braucht Administratorrechte. Entweder diesen Befehl einmal in einer\n"
                 "     Eingabeaufforderung „als Administrator ausführen“:\n"
                 f"       netsh advfirewall firewall add rule name=\"{FW_RULE}\" dir=in action=allow protocol=TCP localport={port} profile=private,domain\n"
                 "     oder beim ersten Start in der Windows-Sicherheitsabfrage „Zugriff zulassen“ (private Netzwerke) wählen.")
        return False

    def start(self, port: int = 8000, zugeklappt: bool | None = None, mit_akku: bool = False,
              akku_min: int = 30, open_browser: bool = True, python: str | None = None,
              netz: bool | None = None, boot: bool | None = None) -> int:
        self.out("Vinted Snipe – Dauerbetrieb einrichten\n")
        inst = D.running_instance(port)
        if inst and (self.autostart() or (inst.get("system") or {}).get("dienst")):
            self.out("• Laufender Hintergrunddienst wird für das Update angehalten …")
            self._stop_running(port)
        self.remove_autostart()
        if D.port_open(port):
            if D.running_instance(port):
                self.out("✗ Vinted Snipe läuft gerade in einem Eingabeaufforderungs-Fenster. Beende es dort mit\n"
                         "  Strg + C und führe diesen Befehl dann noch einmal aus.")
            else:
                self.out(f"✗ Port {port} ist von einem anderen Programm belegt. Nimm einen anderen, z. B.:\n"
                         f"  {CMD} dienst start --port 8080")
            return 1
        try:
            stop_flag().unlink()
        except OSError:
            pass
        self.out(f"1/4 Programm kopieren nach {D.program_dir()} …")
        D.copy_program()
        self.out("   ✓ kopiert")
        s = D.load_settings()
        self.out("2/4 Auch zugeklappt weiterlaufen?")
        if zugeklappt is None:
            self.out("   Ein Laptop schläft beim Zuklappen normalerweise ein, dann pausiert der Scanner. Auf Wunsch\n"
                     "   stellt der Scanner „Beim Zuklappen: Nichts unternehmen“ ein – nur am Netzteil" +
                     (f" (oder mit Akku über {akku_min} %)" if mit_akku else "") + " und nur, solange er läuft.")
            try:
                a = self.ask("   Zugeklappt weiterlaufen? [J/n] ").strip().lower()
            except EOFError:
                a = "n"
            zugeklappt = a in ("", "j", "ja", "y", "yes")
        if zugeklappt:
            lid = self.pw.lid()
            if lid is None:
                self.out("   ✗ Die Energieeinstellung lässt sich nicht lesen. Von Hand: Systemsteuerung → Energieoptionen →\n"
                         "     „Auswählen, was beim Zuklappen passieren soll“ → Netzbetrieb: „Nichts unternehmen“.")
            else:
                self.out("   ✓ ja – gilt, solange der Scanner läuft")
        else:
            self.out("   – nein: zugeklappt schläft der Laptop wie gewohnt (aufgeklappt läuft der Scanner weiter)")
        s.update({"zugeklappt": bool(zugeklappt), "mit_akku": bool(mit_akku), "akku_min": int(akku_min)})
        self.out("3/4 Server-Betrieb: von anderen Geräten erreichbar?")
        if netz is None:
            self.out("   Ja, wenn dieser PC als Server dauerhaft läuft und du (und später Kunden) vom Handy oder\n"
                     "   Laptop aus zugreifen sollen. Dann geht es nur mit Anmeldung.")
            netz = self._yes("   Im Netz erreichbar?", bool(s.get("netz")))
        if netz and not self._ensure_admin():
            self.out("   ✗ Ohne Admin-Konto bleibt die Oberfläche nur auf diesem PC erreichbar.")
            netz = False
        if netz:
            self._firewall(port)
            if boot is None:
                self.out("   Startet Windows neu (Update, Stromausfall), läuft der Scanner normalerweise erst nach\n"
                         "   der Anmeldung weiter. Er kann aber auch schon beim Hochfahren starten. Dafür speichert\n"
                         "   Windows dein Windows-Passwort in der Aufgabenplanung (Windows fragt gleich selbst danach).")
                boot = self._yes("   Schon beim Hochfahren starten, ohne Anmeldung?", bool(s.get("boot")))
        else:
            boot = False
            self.out("   – nein: nur auf diesem PC (http://localhost:%d)" % port)
        s.update({"netz": bool(netz), "boot": bool(boot)})
        D.save_settings(s)
        self.out("4/4 Hintergrunddienst einrichten und starten …")
        exe = pythonw(python)
        how = self._register(exe, port, boot=bool(boot))
        if not how:
            self.out("   ✗ Windows hat den Autostart nicht angenommen. Details: " + CMD + " dienst log")
            return 1
        if how in ("aufgabe", "boot"):
            started = self.run(["schtasks", "/Run", "/TN", TASK])[0] == 0
        else:
            started = False
        if not started:
            try:
                self.popen([exe, "-m", "vinted_snipe", "dienst", "lauf", "--port", str(port)],
                           cwd=str(D.program_dir()), env=child_env(),
                           creationflags=CREATE_NO_WINDOW | DETACHED_PROCESS, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
            except OSError as e:
                self.out(f"   ✗ Start fehlgeschlagen: {e}")
                return 1
        up = None
        for _ in range(90):
            up = D.running_instance(port)
            if up:
                break
            self.wait(0.5)
        if not up:
            self.out("   ✗ Der Dienst antwortet nicht. Letzte Zeilen des Protokolls:")
            for line in D.tail(D.log_path(), 15):
                self.out("     " + line)
            return 1
        url = f"http://localhost:{port}"
        self.out("   ✓ läuft\n")
        self.out("Fertig. Der Scanner läuft jetzt im Hintergrund – auch wenn du dieses Fenster schließt,\n" +
                 ("und nach einem Neustart schon beim Hochfahren, ohne Anmeldung." if how == "boot" else
                  "und nach einem Neustart, sobald du dich bei Windows anmeldest.") +
                 ("" if how in ("aufgabe", "boot") else "\n(Autostart über den Autostart-Ordner: bei der Anmeldung blitzt kurz ein Fenster auf.)"))
        if zugeklappt:
            self.out("Zugeklappt läuft er weiter, solange der Laptop am Netzteil hängt" +
                     (f" oder der Akku über {akku_min} % hat" if mit_akku else "") + ".\n"
                     "Wichtig: Zugeklappt und wach wird ein Laptop warm. Nicht in eine Tasche oder unter eine\n"
                     "Decke legen, solange er am Netzteil läuft.")
        self.out(f"\nOberfläche: {url}")
        if netz:
            for ip in self.lan():
                self.out(f"Im Netz:    http://{ip}:{port}   (von Handy/Laptop im selben WLAN, mit Anmeldung)")
            self.out("Konten:     " + CMD + " nutzer neu NAME   (Kunde)  ·  " + CMD + " nutzer liste")
        self.out(f"Status:     {CMD} dienst status\nBeenden:    {CMD} dienst stop")
        if how != "boot":
            self.out("Tipp: Windows-Updates starten den PC manchmal neu. Der Scanner läuft dann erst weiter, wenn\n"
                     "du dich wieder anmeldest.")
        if open_browser:
            self.browser(url)
        return 0

    def _register(self, exe: str, port: int, boot: bool = False) -> str | None:
        """Autostart einrichten: Aufgabenplanung (mit ``boot`` beim Hochfahren), sonst Autostart-Ordner."""
        p = task_xml_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        if boot:
            user = current_user()
            p.write_text(task_xml(exe, port, user, boot=True), encoding="utf-16")
            self.out(f"   Windows fragt jetzt nach dem Passwort von „{user}“ (bei einem Microsoft-Konto das\n"
                     "   Passwort des Microsoft-Kontos, nicht die PIN). Die Eingabe wird nicht angezeigt.")
            # /RP * : schtasks fragt selbst im Fenster nach – das Passwort geht nicht durch Python
            code = self.tty(["schtasks", "/Create", "/TN", TASK, "/XML", str(p), "/RU", user, "/RP", "*", "/F"])
            if code == 0 and self.task_exists():
                self.out("   ✓ Aufgabe „Vinted Snipe“ angelegt: startet beim Hochfahren, auch ohne Anmeldung")
                return "boot"
            self.out("   – Start beim Hochfahren hat nicht geklappt (falsches Passwort oder fehlende Rechte –\n"
                     "     dann die Eingabeaufforderung „als Administrator ausführen“). Nehme den Start bei der Anmeldung.")
        p.write_text(task_xml(exe, port, current_user()), encoding="utf-16")
        code, out = self.run(["schtasks", "/Create", "/TN", TASK, "/XML", str(p), "/F"])
        if code == 0:
            self.out("   ✓ Aufgabe „Vinted Snipe“ in der Aufgabenplanung angelegt")
            return "aufgabe"
        self.out("   – Aufgabenplanung nicht möglich (" + (out.strip().splitlines() or ["?"])[-1][:120] +
                 "), nehme den Autostart-Ordner")
        try:
            startup_dir().mkdir(parents=True, exist_ok=True)
            startup_file().write_text(startup_cmd(exe, port), encoding="utf-8")
            self.out(f"   ✓ {startup_file()}")
            return "autostart-ordner"
        except OSError as e:
            self.out(f"   ✗ {e}")
            return None

    def stop(self, quiet: bool = False, port: int = 8000) -> int:
        had = self.autostart()
        ran = D.port_open(port)
        ok = self._stop_running(port) if ran else True
        self.remove_autostart()
        s = D.load_settings()
        if s.get("lid_orig"):                   # Sicherheitsnetz: Zuklappen wieder wie vorher
            orig = s["lid_orig"]
            if self.pw.set_lid(int(orig[0]), int(orig[1])):
                s.pop("lid_orig", None)
                D.save_settings(s)
        if not quiet:
            if ran and not ok:
                self.out(f"✗ Der Scanner ließ sich nicht beenden. Im Task-Manager „pythonw.exe“ beenden.")
            elif had or ran:
                self.out("✓ Hintergrunddienst beendet. Der Laptop schläft wieder wie gewohnt.")
            else:
                self.out("Der Hintergrunddienst lief nicht.")
            self.out(f"Wieder starten: {CMD} dienst start")
        return 0 if ok else 1

    def remove(self) -> int:
        self.stop(quiet=True)
        self.run(firewall_cmds(8000)[2])           # Firewall-Regel (falls angelegt)
        shutil.rmtree(D.program_dir(), ignore_errors=True)
        for p in (D.settings_path(), task_xml_path(), stop_flag()):
            try:
                p.unlink()
            except OSError:
                pass
        self.out(f"✓ Dienst und Programmkopie entfernt. Deine Daten in {D.data_dir()} bleiben erhalten.")
        return 0

    def status(self, port: int = 8000) -> int:
        how = self.autostart()
        up = D.running_instance(port)
        s = D.load_settings()
        self.out("Hintergrunddienst: " + ("läuft" if up and how else "eingerichtet, läuft aber gerade nicht" if how
                                         else "läuft nicht im Hintergrund" + (" (aber in einem Fenster)" if up else "")))
        self.out("Autostart:         " + ({"aufgabe": "Aufgabenplanung („Vinted Snipe“)" + (", beim Hochfahren" if s.get("boot") else ", bei der Anmeldung"),
                                          "autostart-ordner": "Autostart-Ordner"}.get(how or "", "aus")))
        self.out("Oberfläche:        " + (f"http://localhost:{port} antwortet" if up else "antwortet nicht"))
        if s.get("netz"):
            net = (up or {}).get("network")
            ips = self.lan()
            self.out("Im Netz:           " + (", ".join(f"http://{ip}:{port}" for ip in ips) or "keine Netzwerkadresse gefunden") +
                     ("" if net or not up else "  (läuft noch ohne Netz – „dienst start“ erneut ausführen)"))
            try:
                kt = self.konten()
                self.out(f"Konten:            {kt.count('admin')} Admin, {kt.count('kunde')} Kunden")
            except Exception:
                pass
        if up:
            self.out(f"Scanner:           {up.get('phase')} · {up.get('rate')} Anfragen/Min. · "
                     f"{up.get('sales')} Verkäufe erkannt")
            for line in D.blocked_lines(up):
                self.out(line.replace("python3 -m", "py -m"))
        lid = self.pw.lid()
        self.out("Zugeklappt:        " + (("weiterlaufen" + (f", auch mit Akku über {s['akku_min']} %" if s["mit_akku"]
                                                             else ", nur am Netzteil")) if s["zugeklappt"]
                                         else "aus (zugeklappt schläft der Laptop)") +
                 ("" if lid is None else f" · jetzt eingestellt: Netzteil „{lid_label(lid[0])}“, Akku „{lid_label(lid[1])}“"))
        p = self.pw.power()
        if p["has_battery"]:
            self.out(f"Strom:             {'Netzteil' if p['ac'] else 'Akku'}, {p['pct']} %")
        lines = D.tail(D.log_path(), 6)
        if lines:
            self.out("Letzte Protokollzeilen:")
            for line in lines:
                self.out("  " + line)
        return 0

    def log(self, n: int = 40) -> int:
        lines = D.tail(D.log_path(), n)
        self.out("\n".join(lines) if lines else "Noch kein Protokoll.")
        return 0


def lid_label(v: int) -> str:
    return {0: "Nichts unternehmen", 1: "Energie sparen", 2: "Ruhezustand", 3: "Herunterfahren"}.get(v, str(v))
