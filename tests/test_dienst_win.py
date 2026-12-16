"""Dauerbetrieb unter Windows – ohne Windows getestet: Aufgabenplanung, powercfg und Energie-API sind
Attrappen."""

import os
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

from vinted_snipe import cli, dienst
from vinted_snipe import dienst_win as W

NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}

LID_DE = """Energieschema-GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (Ausbalanciert)
  GUID des Untergruppe: 4f971e89-eebd-4455-a8de-9e59040e7347  (Netzschalter und Zuklappen)
    GUID-Alias: SUB_BUTTONS
    Energieeinstellungs-GUID: 5ca83367-6e45-459f-a27b-476b1d01c936  (Zuklappen)
      GUID-Alias: LIDACTION
      Mögliche Einstellung - Index: 000
      Mögliche Einstellung - Anzeigename: Nichts unternehmen
      Mögliche Einstellung - Index: 001
      Mögliche Einstellung - Anzeigename: Energie sparen
    Index der aktuellen Wechselstromeinstellung: 0x{ac:08x}
    Index der aktuellen Gleichstromeinstellung: 0x{dc:08x}
"""


class FakePower:
    """Spielt Energie-API und powercfg eines Windows-Laptops nach."""

    def __init__(self, ac=True, pct=80, lid=(1, 1), can_set=True, battery=True):
        self.ac, self.pct, self.lid_v, self.can_set, self.battery = ac, pct, lid, can_set, battery
        self.awake_calls = []
        self.set_calls = []

    def set_awake(self, on):
        self.awake_calls.append(on)
        return True

    def power(self):
        return {"ac": self.ac, "pct": self.pct if self.battery else None, "has_battery": self.battery}

    def lid(self):
        return self.lid_v

    def set_lid(self, ac, dc):
        self.set_calls.append((ac, dc))
        if self.can_set:
            self.lid_v = (ac, dc)
        return self.can_set


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.data = self.home / "daten"
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "VINTED_SNIPE_DB": str(self.data / "data.db"),
                                           "APPDATA": str(self.home / "AppData" / "Roaming"),
                                           "USERNAME": "lennart", "USERDOMAIN": "LAPTOP"})
        env.start()
        self.addCleanup(env.stop)


class ParseTest(unittest.TestCase):
    def test_lid_setting_from_german_and_english_output(self):
        self.assertEqual(W.parse_lid(LID_DE.format(ac=1, dc=2)), (1, 2))
        en = "    Current AC Power Setting Index: 0x00000000\n    Current DC Power Setting Index: 0x00000001\n"
        self.assertEqual(W.parse_lid(en), (0, 1))
        self.assertIsNone(W.parse_lid("Zugriff verweigert"))

    def test_command_hint_per_system(self):
        self.assertEqual(dienst.cmd_prefix("win32"), "py -m vinted_snipe")
        self.assertEqual(dienst.cmd_prefix("darwin"), "python3 -m vinted_snipe")

    def test_factory_picks_windows_keeper(self):
        self.assertIsInstance(dienst.wachhalter(platform="win32"), W.WinWachhalter)
        self.assertIsInstance(dienst.wachhalter(platform="darwin"), dienst.Wachhalter)


class WinWachhalterTest(Base):
    def keeper(self, power, **settings):
        s = {**dienst.DEFAULTS, **settings}
        dienst.save_settings(s)
        return W.WinWachhalter(service=True, power=power)

    def test_keeps_awake_and_sets_lid_only_on_power(self):
        pw = FakePower(lid=(1, 1))
        w = self.keeper(pw, zugeklappt=True)
        st = w.tick(1000)
        self.assertEqual(pw.awake_calls, [True])
        self.assertEqual(pw.lid_v, (0, 1))                       # Netzteil: nichts unternehmen, Akku wie vorher
        self.assertEqual(dienst.load_settings()["lid_orig"], [1, 1])
        self.assertTrue(st["wach"] and st["schlaf_aus"] and st["freigabe"])
        w.stop()                                                 # beim Beenden: alter Wert zurück
        self.assertEqual(pw.lid_v, (1, 1))
        self.assertNotIn("lid_orig", dienst.load_settings())

    def test_with_battery_until_minimum(self):
        pw = FakePower(lid=(1, 2), ac=False, pct=60)
        w = self.keeper(pw, zugeklappt=True, mit_akku=True, akku_min=30)
        w.tick(1000)
        self.assertEqual(pw.lid_v, (0, 0))
        pw.pct = 25                                              # Akku fast leer: schlafen erlaubt
        st = w.tick(1100)
        self.assertEqual(pw.lid_v, (0, 2))
        self.assertEqual(pw.awake_calls, [True, False])
        self.assertFalse(st["wach"])
        self.assertEqual(dienst.load_settings()["lid_orig"], [1, 2])   # Ausgangswert bleibt gemerkt

    def test_restart_after_crash_keeps_original_value(self):
        pw = FakePower(lid=(1, 1))
        self.keeper(pw, zugeklappt=True).tick(1000)              # „Absturz“: kein stop()
        w2 = W.WinWachhalter(service=True, power=pw)
        w2.tick(2000)
        self.assertEqual(dienst.load_settings()["lid_orig"], [1, 1])
        w2.stop()
        self.assertEqual(pw.lid_v, (1, 1))

    def test_without_closed_lid_setting_only_keeps_awake(self):
        pw = FakePower(lid=(1, 1))
        w = self.keeper(pw, zugeklappt=False)
        st = w.tick(1000)
        self.assertEqual(pw.set_calls, [])
        self.assertTrue(st["wach"])
        self.assertFalse(st["schlaf_aus"])

    def test_no_permission_is_reported(self):
        pw = FakePower(lid=(1, 1), can_set=False)
        st = self.keeper(pw, zugeklappt=True).tick(1000)
        self.assertFalse(st["freigabe"])

    def test_disabled_does_nothing(self):
        pw = FakePower()
        w = W.WinWachhalter(enabled=False, power=pw)
        w.start()
        w.stop()
        self.assertEqual(pw.awake_calls, [])
        self.assertFalse(w.status()["aktiv"])
        self.assertTrue(w.status()["win"])


class TaskTest(Base):
    def test_task_runs_at_logon_without_limits(self):
        xml = W.task_xml(r"C:\Python313\pythonw.exe", 8000, r"LAPTOP\lennart")
        p = self.home / "a.xml"
        p.write_text(xml, encoding="utf-16")                     # so liest schtasks die Datei
        root = ET.fromstring(p.read_text(encoding="utf-16").split("?>", 1)[1])
        g = lambda path: root.find(path, NS).text
        self.assertEqual(g("t:Triggers/t:LogonTrigger/t:UserId"), r"LAPTOP\lennart")
        self.assertEqual(g("t:Settings/t:DisallowStartIfOnBatteries"), "false")
        self.assertEqual(g("t:Settings/t:StopIfGoingOnBatteries"), "false")
        self.assertEqual(g("t:Settings/t:ExecutionTimeLimit"), "PT0S")        # sonst nach 3 Tagen beendet
        self.assertEqual(g("t:Settings/t:MultipleInstancesPolicy"), "IgnoreNew")
        self.assertEqual(g("t:Actions/t:Exec/t:Command"), r"C:\Python313\pythonw.exe")
        self.assertEqual(g("t:Actions/t:Exec/t:Arguments"), "-m vinted_snipe dienst lauf --port 8000")
        self.assertEqual(g("t:Actions/t:Exec/t:WorkingDirectory"), str(self.data / "programm"))

    def test_user_name_is_escaped(self):
        xml = W.task_xml("py.exe", 8000, "A&B\\x<y>")
        ET.fromstring(xml.split("?>", 1)[1])                    # bleibt gültiges XML

    def test_startup_file(self):
        txt = W.startup_cmd(r"C:\Python313\pythonw.exe", 8080)
        self.assertIn(f'cd /d "{self.data / "programm"}"', txt)
        self.assertIn(r'start "" "C:\Python313\pythonw.exe" -m vinted_snipe dienst lauf --port 8080', txt)

    def test_pythonw_next_to_python(self):
        d = self.home / "py"
        d.mkdir()
        (d / "python.exe").write_text("")
        (d / "pythonw.exe").write_text("")
        self.assertEqual(W.pythonw(str(d / "python.exe")), str(d / "pythonw.exe"))


class SupervisorTest(Base):
    class Child:
        def __init__(self, code, on_wait=None):
            self.code, self.on_wait = code, on_wait

        def wait(self):
            if self.on_wait:
                self.on_wait()
            return self.code

    def test_restarts_after_crash_and_stops_on_flag(self):
        started, slept = [], []
        codes = [1, 1, 0]

        def popen(cmd, **kw):
            started.append((cmd, kw))
            return self.Child(codes[len(started) - 1])
        self.assertEqual(W.supervise(8000, python="python.exe", popen=popen, sleep=slept.append,
                                     running=lambda p: None), 0)
        self.assertEqual(len(started), 3)                        # zweimal abgestürzt, beim dritten Mal sauber beendet
        cmd, kw = started[0]
        self.assertEqual(cmd[1:], ["-m", "vinted_snipe", "web", "--no-browser", "--port", "8000", "--dienst",
                                   "--db", str(self.data / "data.db")])
        self.assertEqual(kw["cwd"], str(self.data / "programm"))
        self.assertEqual(kw["env"]["PYTHONUTF8"], "1")
        self.assertEqual(kw["creationflags"], W.CREATE_NO_WINDOW)
        self.assertEqual(len(slept), 30 + 60)                    # Wartezeit wächst mit jedem Absturz
        self.assertFalse(W.pid_path().exists())
        self.assertIn("Neustart in 30 s", dienst.log_path().read_text("utf-8"))

    def test_stop_flag_ends_without_restart(self):
        started = []

        def popen(cmd, **kw):
            started.append(cmd)
            return self.Child(1, on_wait=lambda: W.stop_flag().write_text("stop", "utf-8"))
        self.assertEqual(W.supervise(8000, popen=popen, sleep=lambda s: None, running=lambda p: None), 0)
        self.assertEqual(len(started), 1)

    def test_old_stop_flag_is_cleared_on_start(self):
        W.stop_flag().parent.mkdir(parents=True, exist_ok=True)
        W.stop_flag().write_text("stop", "utf-8")
        started = []
        W.supervise(8000, popen=lambda c, **k: started.append(c) or self.Child(0), sleep=lambda s: None,
                    running=lambda p: None)
        self.assertEqual(len(started), 1)

    def test_does_nothing_when_already_running(self):
        started = []
        W.supervise(8000, popen=lambda c, **k: started.append(c), running=lambda p: {"phase": "scan"})
        self.assertEqual(started, [])

    def test_scanner_notices_stop_flag(self):
        done = threading.Event()
        W.watch_stop_flag(done.set, interval=0.05)
        W.stop_flag().parent.mkdir(parents=True, exist_ok=True)
        W.stop_flag().write_text("stop", "utf-8")
        self.assertTrue(done.wait(2))


class DienstWinTest(Base):
    def setUp(self):
        super().setUp()
        self.st = {"task": False, "port": False, "up": None, "schtasks_ok": True}
        for name, fn in (("port_open", lambda port, host="127.0.0.1": self.st["port"]),
                         ("running_instance", lambda port: self.st["up"])):
            p = mock.patch.object(dienst, name, fn)
            p.start()
            self.addCleanup(p.stop)
        self.calls, self.out, self.popened, self.opened = [], [], [], []
        self.pw = FakePower(lid=(1, 1))

    def run_cmd(self, cmd, timeout=15):
        self.calls.append(list(cmd))
        if cmd[:2] == ["schtasks", "/Query"]:
            return (0, "") if self.st["task"] else (1, "FEHLER: Das System kann die angegebene Datei nicht finden.")
        if cmd[:2] == ["schtasks", "/Create"]:
            if not self.st["schtasks_ok"]:
                return 1, "FEHLER: Zugriff verweigert"
            self.xml = Path(cmd[cmd.index("/XML") + 1]).read_text(encoding="utf-16")
            self.st["task"] = True
            return 0, "ERFOLGREICH"
        if cmd[:2] == ["schtasks", "/Run"]:
            self.st.update(port=True, up={"phase": "scan", "rate": 30, "sales": 3, "system": {"dienst": True}})
            return 0, ""
        if cmd[:2] == ["schtasks", "/Delete"]:
            self.st["task"] = False
            return 0, ""
        return 0, ""

    def popen(self, cmd, **kw):
        self.popened.append(cmd)
        self.st.update(port=True, up={"phase": "scan", "rate": 30, "sales": 3, "system": {"dienst": True}})

    def d(self, answer="j", answers=None, secrets=None, tty=None):
        from vinted_snipe.konten import Konten
        self.kt = getattr(self, "kt", None) or Konten(":memory:")
        it = iter(answers or [])
        sec = iter(secrets or [])

        def ask(q):
            self.asked.append(q)
            if answers is not None:
                return next(it)
            return "n" if "Netz erreichbar" in q else answer     # Standard: kein Server-Betrieb
        self.asked = []
        return W.DienstWin(run=self.run_cmd, out=self.out.append, ask=ask, power=self.pw,
                           popen=self.popen, browser=self.opened.append, wait=lambda s: None,
                           secret=lambda q: next(sec), tty=tty or self.tty, lan=lambda: ["192.168.1.20"],
                           konten=self.kt)

    def tty(self, cmd):
        self.calls.append(list(cmd))
        return self.run_cmd(cmd)[0]

    def test_start_registers_task_and_starts(self):
        self.assertEqual(self.d().start(python=r"C:\Py\python.exe"), 0)
        self.assertIn(["schtasks", "/Run", "/TN", "Vinted Snipe"], self.calls)
        self.assertIn("<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>", self.xml)
        self.assertIn(r"C:\Py\pythonw.exe", self.xml)
        self.assertTrue((self.data / "programm" / "vinted_snipe" / "dienst_win.py").exists())
        self.assertTrue(dienst.load_settings()["zugeklappt"])
        self.assertEqual(self.opened, ["http://localhost:8000"])
        txt = "\n".join(self.out)
        self.assertIn("✓ läuft", txt)
        self.assertIn("py -m vinted_snipe dienst stop", txt)

    def test_falls_back_to_startup_folder(self):
        self.st["schtasks_ok"] = False
        self.assertEqual(self.d(answer="n").start(open_browser=False), 0)
        self.assertTrue(W.startup_file().exists())
        self.assertEqual(self.popened[0][-5:], ["vinted_snipe", "dienst", "lauf", "--port", "8000"])
        self.assertFalse(dienst.load_settings()["zugeklappt"])

    def test_refuses_when_window_instance_runs(self):
        self.st.update(port=True, up={"phase": "scan", "system": {"dienst": False}})
        self.assertEqual(self.d().start(open_browser=False), 1)
        self.assertIn("Strg + C", "\n".join(self.out))

    def test_update_stops_running_service_first(self):
        self.st.update(task=True, port=True, up={"phase": "scan", "system": {"dienst": True}})
        orig_exists = W.stop_flag

        def port_open(port, host="127.0.0.1"):   # Scanner beendet sich, sobald die Stopp-Datei da ist
            if orig_exists().exists():
                self.st.update(port=False, up=None)
            return self.st["port"]
        with mock.patch.object(dienst, "port_open", port_open):
            self.assertEqual(self.d().start(open_browser=False), 0)
        self.assertIn("angehalten", "\n".join(self.out))
        self.assertFalse(W.stop_flag().exists())                 # vor dem Neustart wieder weg

    def test_stop_ends_scanner_removes_autostart_and_restores_lid(self):
        self.st.update(task=True, port=True)
        s = dienst.load_settings()
        s["lid_orig"] = [1, 2]
        dienst.save_settings(s)

        def port_open(port, host="127.0.0.1"):
            return not W.stop_flag().exists()
        with mock.patch.object(dienst, "port_open", port_open):
            self.assertEqual(self.d().stop(), 0)
        self.assertIn(["schtasks", "/Delete", "/TN", "Vinted Snipe", "/F"], self.calls)
        self.assertEqual(self.pw.lid_v, (1, 2))
        self.assertNotIn("lid_orig", dienst.load_settings())
        self.assertIn("✓ Hintergrunddienst beendet", "\n".join(self.out))

    def test_stop_kills_when_scanner_hangs(self):
        self.st.update(task=True, port=True)
        W.pid_path().parent.mkdir(parents=True, exist_ok=True)
        W.pid_path().write_text("4242", "utf-8")
        self.assertEqual(self.d().stop(), 1)                     # Port bleibt in der Attrappe belegt
        self.assertIn(["taskkill", "/PID", "4242", "/T", "/F"], self.calls)

    def test_status_and_remove(self):
        self.st.update(task=True, port=True, up={"phase": "scan", "rate": 30, "sales": 3})
        self.d().status()
        txt = "\n".join(self.out)
        self.assertIn("Hintergrunddienst: läuft", txt)
        self.assertIn("Aufgabenplanung", txt)
        self.assertIn("Energie sparen", txt)
        self.st.update(port=False, up=None)
        (self.data / "programm").mkdir(parents=True)
        self.d().remove()
        self.assertFalse((self.data / "programm").exists())

    def test_cli_dispatch_on_windows(self):
        with mock.patch.object(dienst.sys, "platform", "win32"), \
                mock.patch.object(W, "supervise", return_value=0) as sup:
            self.assertEqual(cli.main(["dienst", "lauf", "--port", "8123"]), 0)
            sup.assert_called_once_with(8123)


if __name__ == "__main__":
    unittest.main()


class ServerModeTest(DienstWinTest):
    """Alter PC als Server: im Netz erreichbar (nur mit Konten), Firewall, Start beim Hochfahren."""

    def test_network_creates_admin_firewall_and_passes_host(self):
        d = self.d(answers=["j", "j", "lennart", "n"], secrets=["geheim123", "geheim123"])
        self.assertEqual(d.start(open_browser=False), 0)
        self.assertEqual(self.kt.list()[0]["role"], "admin")
        s = dienst.load_settings()
        self.assertTrue(s["netz"])
        self.assertFalse(s["boot"])
        self.assertTrue(any(c[:5] == ["netsh", "advfirewall", "firewall", "add", "rule"] and "localport=8000" in c
                            and "profile=private,domain" in c for c in self.calls))
        self.assertIn("<LogonTrigger>", self.xml)
        cmd = W.scanner_cmd("pythonw.exe", 8000, s)
        self.assertEqual(cmd[-2:], ["--host", "0.0.0.0"])
        self.assertIn("http://192.168.1.20:8000", "\n".join(self.out))

    def test_network_without_admin_stays_local(self):
        d = self.d(answers=["j", "j", "x", "j", "y", "j", "z"], secrets=["a"] * 6)
        self.assertEqual(d.start(open_browser=False), 0)
        self.assertFalse(dienst.load_settings()["netz"])
        self.assertNotIn("--host", W.scanner_cmd("pythonw.exe", 8000, dienst.load_settings()))
        self.assertFalse(any(c[:2] == ["netsh", "advfirewall"] for c in self.calls))

    def test_boot_task_uses_password_logon_and_asks_windows(self):
        self.kt = None
        d = self.d(answers=["j"], secrets=[])
        self.kt.add("lennart", "geheim123", "admin")
        self.assertEqual(d.start(open_browser=False, netz=True, boot=True), 0)
        self.assertIn("<BootTrigger>", self.xml)
        self.assertIn("<LogonType>Password</LogonType>", self.xml)
        create = [c for c in self.calls if c[:2] == ["schtasks", "/Create"]][0]
        self.assertEqual(create[-5:], ["/RU", W.current_user(), "/RP", "*", "/F"])   # Windows fragt selbst
        self.assertTrue(dienst.load_settings()["boot"])
        self.assertIn("beim Hochfahren", "\n".join(self.out))

    def test_boot_falls_back_to_logon_when_windows_refuses(self):
        self.kt = None
        d = self.d(answers=["j"], tty=lambda cmd: 1)
        self.kt.add("lennart", "geheim123", "admin")
        self.assertEqual(d.start(open_browser=False, netz=True, boot=True), 0)
        self.assertIn("<LogonTrigger>", self.xml)
        self.assertIn("nicht geklappt", "\n".join(self.out))

    def test_status_shows_network_address(self):
        s = dienst.load_settings()
        s["netz"] = True
        dienst.save_settings(s)
        self.st.update(task=True, port=True, up={"phase": "scan", "rate": 30, "sales": 3, "network": True,
                                                 "system": {"dienst": True}})
        self.d().status()
        self.assertIn("Im Netz:           http://192.168.1.20:8000", "\n".join(self.out))


class TaskSchemaTest(unittest.TestCase):
    """Windows lehnt Elemente ab, die es in Schema-Version 1.2 nicht gibt (z. B. DisallowStartOnRemoteAppSession,
    das erst ab 1.3 existiert) – dann fällt der Dienst auf den Autostart-Ordner zurück."""
    SETTINGS_12 = {"AllowStartOnDemand", "RestartOnFailure", "MultipleInstancesPolicy", "DisallowStartIfOnBatteries",
                   "StopIfGoingOnBatteries", "AllowHardTerminate", "StartWhenAvailable", "NetworkProfileName",
                   "RunOnlyIfNetworkAvailable", "WakeToRun", "Enabled", "Hidden", "DeleteExpiredTaskAfter",
                   "IdleSettings", "NetworkSettings", "ExecutionTimeLimit", "Priority", "RunOnlyIfIdle"}

    def test_only_schema_12_settings(self):
        import xml.etree.ElementTree as ET
        ns = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
        for boot in (False, True):
            xml = W.task_xml("C:\\Py\\pythonw.exe", 8000, "PC\\lenni", boot=boot)
            root = ET.fromstring(xml.split("?>", 1)[1])
            self.assertEqual(root.get("version"), "1.2")
            names = {c.tag.replace(ns, "") for c in root.find(ns + "Settings")}
            self.assertLessEqual(names, self.SETTINGS_12, names - self.SETTINGS_12)
