"""Dauerbetrieb auf dem Mac – ohne Mac getestet: alle Systembefehle laufen gegen Attrappen."""

import json
import os
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from vinted_snipe import cli, dienst
from vinted_snipe.dienst import (DEFAULTS, INSTALL, IOREG, LAUNCHCTL, OSASCRIPT, PMSET, SUDO, SUDOERS, VISUDO,
                                 Dienst, Wachhalter, copy_program, parse_batt, parse_clamshell,
                                 parse_sleep_disabled, plist_dict, sudoers_text)


class FakeMac:
    """Spielt pmset/ioreg/sudo eines MacBooks nach."""

    def __init__(self, ac=True, pct=80, lid=False, sd=False, sudo_ok=True, battery=True, show_sd=True):
        self.ac, self.pct, self.lid, self.sd = ac, pct, lid, sd
        self.sudo_ok, self.battery, self.show_sd = sudo_ok, battery, show_sd
        self.calls = []

    def run(self, cmd, timeout=15):
        self.calls.append(list(cmd))
        if cmd[:3] == [PMSET, "-g", "batt"]:
            out = f"Now drawing from '{'AC Power' if self.ac else 'Battery Power'}'\n"
            if self.battery:
                out += (f" -InternalBattery-0 (id=8126563)\t{self.pct}%; "
                        f"{'charging' if self.ac else 'discharging'}; 2:13 remaining present: true\n")
            return 0, out
        if cmd[0] == IOREG:
            return 0, "" if self.lid is None else f'  "AppleClamshellState" = {"Yes" if self.lid else "No"}\n'
        if cmd == [PMSET, "-g"]:
            out = "System-wide power settings:\n"
            if self.show_sd:
                out += f" SleepDisabled\t\t{1 if self.sd else 0}\n"
            return 0, out + "Currently in use:\n standby              1\n sleep                1\n"
        if cmd[:3] == [SUDO, "-n", PMSET]:
            if not self.sudo_ok:
                return 1, "sudo: a password is required"
            self.sd = cmd[-1] == "1"
            return 0, ""
        return 0, ""

    def sudo(self):
        return [c[-1] for c in self.calls if c[:2] == [SUDO, "-n"]]

    def notes(self):
        return [c for c in self.calls if c[0] == OSASCRIPT]


class FakeProc:
    def __init__(self, cmd):
        self.cmd, self.alive = cmd, True

    def poll(self):
        return None if self.alive else 0

    def terminate(self):
        self.alive = False


class ParseTest(unittest.TestCase):
    def test_battery(self):
        mac = FakeMac(ac=True, pct=85)
        self.assertEqual(parse_batt(mac.run([PMSET, "-g", "batt"])[1]), {"ac": True, "pct": 85, "has_battery": True})
        mac.ac, mac.pct = False, 7
        self.assertEqual(parse_batt(mac.run([PMSET, "-g", "batt"])[1]), {"ac": False, "pct": 7, "has_battery": True})
        mini = parse_batt("Now drawing from 'AC Power'\n")                      # Mac mini: kein Akku
        self.assertEqual((mini["ac"], mini["has_battery"]), (True, False))

    def test_lid_and_sleep(self):
        self.assertTrue(parse_clamshell('    "AppleClamshellState" = Yes'))
        self.assertFalse(parse_clamshell('    "AppleClamshellState" = No'))
        self.assertIsNone(parse_clamshell(""))                                   # iMac: kein Deckel
        self.assertTrue(parse_sleep_disabled(" SleepDisabled\t\t1\n"))
        self.assertFalse(parse_sleep_disabled(" SleepDisabled\t\t0\n"))
        self.assertIsNone(parse_sleep_disabled(" sleep 1\n"))


class WachhalterTest(unittest.TestCase):
    def make(self, mac, rule=True, **settings):
        s = {**DEFAULTS, "zugeklappt": True, **settings}
        self.procs = []

        def popen(cmd, **kw):
            self.procs.append(FakeProc(cmd))
            return self.procs[-1]
        w = Wachhalter(run=mac.run, popen=popen, platform="darwin", settings=lambda: s, rule=lambda: rule)
        return w, s

    def test_closed_lid_on_power(self):
        mac = FakeMac()
        w, _ = self.make(mac)
        st = w.tick(1000)
        self.assertTrue(mac.sd)
        self.assertTrue(st["schlaf_aus"] and st["zugeklappt_jetzt"] and st["wach"])
        self.assertIn("-w", self.procs[0].cmd)                    # caffeinate endet mit dem Scanner
        # Zuklappen: Bildschirm nach 5 s einmal aus, Ruhezustand nicht erneut umgeschaltet
        mac.lid = True
        w.tick(1010)
        self.assertNotIn([PMSET, "displaysleepnow"], mac.calls)
        w.tick(1016)
        w.tick(1030)
        self.assertEqual(mac.calls.count([PMSET, "displaysleepnow"]), 1)
        self.assertEqual(mac.sudo(), ["1"])
        # Netzteil gezogen, Deckel zu: Ruhezustand wieder erlauben und sofort schlafen
        mac.ac, mac.pct = False, 90
        st = w.tick(1040)
        self.assertFalse(mac.sd)
        self.assertIn([PMSET, "sleepnow"], mac.calls)
        self.assertEqual(len(mac.notes()), 1)
        self.assertFalse(st["zugeklappt_jetzt"])
        # wieder am Netzteil
        mac.ac, mac.lid = True, False
        w.tick(1100)
        self.assertTrue(mac.sd)
        # Beenden: alles wie vorher
        w.stop()
        self.assertFalse(mac.sd)
        self.assertFalse(self.procs[0].alive)

    def test_battery_until_minimum(self):
        mac = FakeMac(ac=False, pct=50)
        w, _ = self.make(mac, mit_akku=True, akku_min=30)
        w.tick(1000)
        self.assertTrue(mac.sd)
        mac.pct = 25
        st = w.tick(1010)
        self.assertFalse(mac.sd)
        self.assertFalse(st["wach"])
        self.assertFalse(self.procs[0].alive)                     # auch caffeinate aus: Mac darf schlafen
        w.tick(1020)
        self.assertEqual(len(mac.notes()), 1)                     # nur einmal gemeldet
        mac.ac = True
        w.tick(1030)
        self.assertTrue(mac.sd)
        self.assertEqual(len(self.procs), 2)

    def test_battery_without_permission_sleeps(self):
        mac = FakeMac(ac=False, pct=95)
        w, _ = self.make(mac)                                     # mit_akku aus
        self.assertFalse(w.tick(1000)["zugeklappt_jetzt"])
        self.assertEqual(mac.sudo(), [])

    def test_setting_off_only_keeps_awake(self):
        mac = FakeMac()
        w, s = self.make(mac, zugeklappt=False)
        w.tick(1000)
        self.assertEqual(mac.sudo(), [])
        self.assertEqual(len(self.procs), 1)
        s["zugeklappt"] = True                                    # später eingeschaltet: wirkt sofort
        w.tick(1010)
        self.assertTrue(mac.sd)

    def test_no_rule_no_sudo(self):
        mac = FakeMac()
        w, _ = self.make(mac, rule=False)
        self.assertFalse(w.tick(1000)["zugeklappt_jetzt"])
        self.assertEqual(mac.sudo(), [])

    def test_failed_switch_is_retried_later(self):
        mac = FakeMac(sudo_ok=False)
        w, _ = self.make(mac)
        for t in (1000, 1010, 1500):
            w.tick(t)
        self.assertEqual(len(mac.sudo()), 1)
        mac.sudo_ok = True
        w.tick(1601)
        self.assertTrue(mac.sd)

    def test_unreadable_state_not_switched_repeatedly(self):
        mac = FakeMac(show_sd=False)
        w, _ = self.make(mac)
        w.tick(1000)
        w.tick(1010)
        mac.lid = True
        w.tick(1020)
        w.tick(1030)
        self.assertEqual(mac.sudo(), ["1"])
        self.assertEqual(mac.calls.count([PMSET, "displaysleepnow"]), 1)

    def test_takes_over_after_restart(self):
        mac = FakeMac(sd=True)                                    # vom letzten Lauf noch ausgeschaltet
        w, _ = self.make(mac)
        w.tick(1000)
        self.assertEqual(mac.sudo(), [])
        w.stop()
        self.assertFalse(mac.sd)

    def test_does_nothing_elsewhere(self):
        calls = []
        w = Wachhalter(run=lambda c, **k: calls.append(c) or (0, ""), popen=FakeProc, platform="linux")
        w.start()
        w.stop()
        self.assertEqual(calls, [])
        self.assertEqual(w.status(), {"mac": False, "dienst": False, "aktiv": False})


class FilesTest(unittest.TestCase):
    def test_sudoers_rule_allows_exactly_two_commands(self):
        text = sudoers_text("lennart")
        rules = [l for l in text.splitlines() if l and not l.startswith("#")]
        self.assertEqual(rules, [f"lennart ALL=(root) NOPASSWD: {PMSET} -a disablesleep 0, "
                                 f"{PMSET} -a disablesleep 1"])
        for bad in ("", "a b", "x;rm", "root,ALL", "-n"):
            with self.assertRaises(ValueError):
                sudoers_text(bad)

    def test_copy_program_replaces_old_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "programm" / "vinted_snipe"
            dst.mkdir(parents=True)
            (dst / "alt.py").write_text("x = 1")
            copy_program(dst=dst)
            self.assertFalse((dst / "alt.py").exists())
            self.assertTrue((dst / "market.py").exists())
            self.assertTrue((dst / "static" / "markt.html").exists())
            self.assertFalse(list(dst.rglob("__pycache__")))

    def test_build_id_is_stable(self):
        self.assertEqual(dienst.build_id(), dienst.build_id())
        self.assertRegex(dienst.build_id(), r"^[0-9a-f]{10}$")


class DienstTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.data = self.home / "daten"
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "VINTED_SNIPE_DB": str(self.data / "data.db"),
                                           "USER": "lennart", "LOGNAME": "lennart"})
        env.start()
        self.addCleanup(env.stop)
        self.st = {"loaded": False, "port": False, "up": None, "rule": False, "sd": False}
        for target, value in ((dienst, ("port_open", lambda port, host="127.0.0.1": self.st["port"])),
                              (dienst, ("running_instance", lambda port: self.st["up"])),
                              (dienst, ("rule_installed", lambda: self.st["rule"])),
                              (dienst.time, ("sleep", lambda s: None))):
            p = mock.patch.object(target, value[0], value[1])
            p.start()
            self.addCleanup(p.stop)
        self.calls, self.inter, self.out, self.rule_text = [], [], [], None

    def run_cmd(self, cmd, timeout=15):
        self.calls.append(list(cmd))
        if cmd[0] == LAUNCHCTL and cmd[1] == "print":
            return (0, "state = running\n\tpid = 4242\n") if self.st["loaded"] else (113, "Could not find service")
        if cmd[0] == LAUNCHCTL and cmd[1] == "bootstrap":
            self.st.update(loaded=True, up={"phase": "scan", "rate": 30, "sales": 5})
            return 0, ""
        if cmd[0] == LAUNCHCTL and cmd[1] == "bootout":
            self.st.update(loaded=False, up=None, port=False)
            return 0, ""
        if cmd == [PMSET, "-g"]:
            return 0, f" SleepDisabled\t\t{1 if self.st['sd'] else 0}\n"
        if cmd[:2] == [SUDO, "-n"]:
            self.st["sd"] = cmd[-1] == "1"
            return 0, ""
        return 0, ""

    def interactive(self, cmd):
        self.inter.append(list(cmd))
        if VISUDO in cmd:
            self.rule_text = Path(cmd[-1]).read_text()
        if INSTALL in cmd:
            self.st["rule"] = True
        return 0

    def dienst(self, answer="j", platform="darwin"):
        return Dienst(run=self.run_cmd, interactive=self.interactive, out=self.out.append,
                      ask=lambda q: answer, platform=platform)

    def plist(self):
        return plistlib.loads((self.home / "Library/LaunchAgents/local.vinted-snipe.scanner.plist").read_bytes())

    def test_start_sets_everything_up(self):
        self.assertEqual(self.dienst().start(open_browser=False, python="/usr/local/bin/python3"), 0)
        pl = self.plist()
        self.assertEqual(pl["ProgramArguments"], ["/usr/local/bin/python3", "-m", "vinted_snipe", "web",
                                                  "--no-browser", "--port", "8000", "--dienst"])
        self.assertTrue(pl["KeepAlive"] and pl["RunAtLoad"])
        self.assertEqual(pl["WorkingDirectory"], str(self.data / "programm"))
        self.assertEqual(pl["EnvironmentVariables"]["PYTHONPATH"], str(self.data / "programm"))
        self.assertTrue((self.data / "programm" / "vinted_snipe" / "server.py").exists())
        # Freigabe erst geprüft, dann mit festen Rechten installiert; die Vorlage wird wieder gelöscht
        self.assertEqual(self.inter[0][:3], [SUDO, VISUDO, "-cf"])
        self.assertEqual(self.inter[1], [SUDO, INSTALL, "-m", "0440", "-o", "root", "-g", "wheel",
                                         self.inter[0][-1], SUDOERS])
        self.assertIn("lennart ALL=(root) NOPASSWD:", self.rule_text)
        self.assertFalse(Path(self.inter[0][-1]).exists())
        self.assertTrue(json.loads((self.data / "dienst.json").read_text())["zugeklappt"])
        self.assertIn([SUDO, "-n", PMSET, "-a", "disablesleep", "0"], self.calls)   # Freigabe wirkt
        self.assertIn("✓ läuft", "\n".join(self.out))

    def test_start_without_closed_lid(self):
        self.assertEqual(self.dienst(answer="n").start(open_browser=False), 0)
        self.assertEqual(self.inter, [])
        self.assertFalse(json.loads((self.data / "dienst.json").read_text())["zugeklappt"])

    def test_update_restarts_running_service(self):
        self.st.update(loaded=True, port=True, up={"phase": "scan"}, rule=True)
        self.assertEqual(self.dienst(answer="wird nicht gefragt").start(open_browser=False), 0)
        kinds = [c[1] for c in self.calls if c[0] == LAUNCHCTL]
        self.assertLess(kinds.index("bootout"), kinds.index("bootstrap"))
        self.assertEqual(self.inter, [])                          # Freigabe gibt es schon
        self.assertIn("✓ Freigabe vorhanden", "\n".join(self.out))

    def test_refuses_when_terminal_instance_runs(self):
        self.st.update(port=True, up={"phase": "scan"})
        self.assertEqual(self.dienst().start(open_browser=False), 1)
        self.assertIn("Terminal-Fenster", "\n".join(self.out))
        self.assertFalse((self.data / "programm").exists())
        self.st.update(up=None)                                   # fremdes Programm auf dem Port
        self.assertEqual(self.dienst().start(open_browser=False), 1)
        self.assertIn("--port 8080", "\n".join(self.out))

    def test_reports_when_macos_does_not_load_the_service(self):
        # „launchctl load“ meldet Fehler nicht im Rückgabewert: nachsehen, ob der Dienst wirklich da ist
        d = self.dienst(answer="n")
        d.run = lambda cmd, timeout=15: (0, "") if cmd[1] in ("bootstrap", "load") else self.run_cmd(cmd)
        self.assertEqual(d.start(open_browser=False), 1)
        self.assertIn("nicht gestartet", "\n".join(self.out))

    def test_bootstrap_retried_right_after_update(self):
        # direkt nach dem Abmelden lehnt launchd das Anmelden kurz ab
        self.st.update(loaded=True, port=True, up={"phase": "scan"}, rule=True)
        fails = [2]

        def run(cmd, timeout=15):
            if cmd[0] == LAUNCHCTL and cmd[1] == "bootstrap" and fails[0]:
                fails[0] -= 1
                self.calls.append(list(cmd))
                return 5, "Bootstrap failed: 5: Input/output error"
            return self.run_cmd(cmd)
        d = self.dienst(answer="n")
        d.run = run
        self.assertEqual(d.start(open_browser=False), 0)
        self.assertEqual(sum(1 for c in self.calls if c[:2] == [LAUNCHCTL, "bootstrap"]), 3)
        self.assertIn("✓ läuft", "\n".join(self.out))

    def test_reports_when_service_crashes_at_start(self):
        d = self.dienst(answer="n")

        def run(cmd, timeout=15):
            r = self.run_cmd(cmd)
            if cmd[1] == "bootstrap":
                self.st.update(up=None)
                self.st["crash"] = 3
            if cmd[1] == "print" and self.st.get("crash") is not None:
                self.st["crash"] -= 1
                if self.st["crash"] < 0:
                    self.st["loaded"] = False
                    return 113, "Could not find service"
            return r
        d.run = run
        self.assertEqual(d.start(open_browser=False), 1)
        self.assertIn("antwortet nicht", "\n".join(self.out))

    def test_slow_start_is_not_an_error(self):
        d = self.dienst(answer="n")

        def run(cmd, timeout=15):
            r = self.run_cmd(cmd)
            if cmd[1] == "bootstrap":
                self.st.update(up=None)                           # läuft (pid), antwortet aber noch nicht
            return r
        d.run = run
        self.assertEqual(d.start(open_browser=False), 0)
        self.assertIn("braucht aber noch etwas", "\n".join(self.out))

    def test_stop_restores_sleep(self):
        self.dienst(answer="n").start(open_browser=False)
        self.st["sd"] = True                                      # Scanner nicht sauber beendet
        self.out.clear()
        self.assertEqual(self.dienst().stop(), 0)
        self.assertFalse(self.st["loaded"])
        self.assertFalse(self.st["sd"])
        self.assertFalse((self.home / "Library/LaunchAgents/local.vinted-snipe.scanner.plist").exists())
        self.assertIn("beendet", self.out[0])

    def test_remove_keeps_data(self):
        self.dienst().start(open_browser=False)
        (self.data / "data.db").write_text("daten")
        self.dienst().remove()
        self.assertEqual(self.inter[-1], [SUDO, "/bin/rm", "-f", SUDOERS])
        self.assertFalse((self.data / "programm").exists())
        self.assertFalse((self.data / "dienst.json").exists())
        self.assertTrue((self.data / "data.db").exists())

    def test_status(self):
        self.dienst(answer="n").start(open_browser=False)
        self.out.clear()
        self.dienst().status()
        text = "\n".join(self.out)
        self.assertIn("läuft (PID 4242)", text)
        self.assertIn("30 Anfragen/Min.", text)

    def test_other_systems(self):
        d = self.dienst(platform="linux")
        self.assertEqual(d.start(), 1)
        self.assertIn("für macOS", self.out[0])
        self.assertEqual(self.calls, [])

    def test_plist_and_cli(self):
        self.assertEqual(plist_dict("/py", 8080)["ProgramArguments"][-3:], ["--port", "8080", "--dienst"])
        with mock.patch.object(dienst, "main", return_value=0) as m:
            cli.main(["dienst", "start", "--zugeklappt", "ja", "--mit-akku", "--akku-min", "40", "--port", "8080"])
        a = m.call_args[0][0]
        self.assertEqual((a.aktion, a.zugeklappt, a.mit_akku, a.akku_min, a.port), ("start", True, True, 40, 8080))


if __name__ == "__main__":
    unittest.main()
