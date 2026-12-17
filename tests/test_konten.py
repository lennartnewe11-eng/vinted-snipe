"""Server-Betrieb: Konten, Anmeldung, Rechte von Kunden und Admins, geteilte Nischen."""

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from vinted_snipe import server as S
from vinted_snipe.konten import Konten


class KontenTest(unittest.TestCase):
    def setUp(self):
        self.kt = Konten(":memory:")

    def test_password_is_hashed_and_verified(self):
        self.kt.add("lennart", "geheim123", "admin")
        row = self.kt._db.execute("SELECT pw_hash FROM users").fetchone()[0]
        self.assertNotIn("geheim123", row)
        self.assertTrue(self.kt.verify("Lennart", "geheim123"))       # Name ohne Groß/klein
        self.assertIsNone(self.kt.verify("lennart", "falsch123"))

    def test_rules(self):
        with self.assertRaises(ValueError):
            self.kt.add("a", "geheim123")                              # Name zu kurz
        with self.assertRaises(ValueError):
            self.kt.add("kunde1", "kurz")                              # Passwort zu kurz
        self.kt.add("chef", "geheim123", "admin")
        with self.assertRaises(ValueError):
            self.kt.add("CHEF", "geheim123")                           # schon vergeben
        with self.assertRaises(ValueError):
            self.kt.delete("chef")                                     # letzter Admin
        self.assertEqual(self.kt.add("kunde1", "geheim123")["max_niches"], 3)

    def test_sessions_and_password_change_logs_out(self):
        self.kt.add("kunde1", "geheim123")
        token, u = self.kt.login("kunde1", "geheim123", "1.2.3.4")
        self.assertEqual(self.kt.session(token)["name"], "kunde1")
        self.kt.set_password("kunde1", "neues-passwort")
        self.assertIsNone(self.kt.session(token))
        self.assertIsNone(self.kt.session("erfunden"))

    def test_lock_after_failures(self):
        self.kt.add("kunde1", "geheim123")
        for _ in range(5):
            with self.assertRaises(ValueError):
                self.kt.login("kunde1", "falsch!!", "9.9.9.9")
        with self.assertRaises(PermissionError):
            self.kt.login("kunde1", "geheim123", "9.9.9.9")           # gesperrt, auch mit richtigem Passwort
        self.kt.login("kunde1", "geheim123", "8.8.8.8")                # andere Adresse nicht


class ServerBase(unittest.TestCase):
    """Echter Webserver auf einem freien Port, Markt-Scanner läuft nicht."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        db = Path(self.tmp.name) / "data.db"
        self.app = S.App(db, delay=0, start_feed=False)
        self.app.build = "test"
        S.Handler.app = self.app
        self.httpd = S.Server(("127.0.0.1", 0), S.Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.mk = self.app.market
        self.mk.catmap = {1: {"id": 1, "path": "Herren › Jeans", "parent": None}}
        self.mk.cats = [{"id": 1, "path": "Herren › Jeans"}]
        self.mk.categories = lambda *a, **k: self.mk.cats
        self.mk._submit = lambda *a, **k: None                         # nichts bei Vinted abfragen

    def req(self, path, body=None, cookie=None, headers=None):
        h = {"Content-Type": "application/json", **(headers or {})}
        if cookie:
            h["Cookie"] = cookie
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=h,
                                   method="POST" if body is not None else "GET")
        opener = urllib.request.build_opener(NoRedirect)
        try:
            with opener.open(r, timeout=5) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def login(self, name, pw="geheim123"):
        code, h, _ = self.req("/api/v3/login", {"name": name, "password": pw})
        self.assertEqual(code, 200)
        c = h["Set-Cookie"]
        self.assertIn("HttpOnly", c)
        self.assertIn("SameSite=Lax", c)
        return c.split(";")[0]

class ServerAuthTest(ServerBase):
    def test_open_without_accounts_then_first_admin(self):
        self.assertEqual(self.req("/api/v3/deals/round")[0], 200)     # ohne Konten offen (nur lokal)
        self.mk.niche.create({"brand": "Edwin", "model": "505"})       # vorher angelegt, ohne Besitzer
        code, _, body = self.req("/api/v3/nutzer/neu", {"name": "chef", "password": "geheim123", "role": "kunde"})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["user"]["role"], "admin")    # erstes Konto ist immer Admin
        self.assertEqual(self.req("/api/v3/deals/round")[0], 401)      # ab jetzt mit Anmeldung
        code, h, _ = self.req("/")
        self.assertEqual(code, 302)
        self.assertTrue(h["Location"].startswith("/login"))
        self.assertEqual(self.req("/login")[0], 200)
        ping = json.loads(self.req("/api/v3/ping")[2])
        self.assertIn("phase", ping)
        self.assertNotIn("db_mb", ping)
        nid = next(iter(self.mk.niche.niches))
        self.assertEqual(self.mk.niche.owners(nid), ["chef"])          # alte Nischen gehören dem Admin

    def test_ping_is_instant_without_database_counts(self):
        def slow():
            raise AssertionError("Ping darf die große Datenbank nicht zählen")
        self.mk.pulse = slow
        code, _, body = self.req("/api/v3/ping")
        self.assertEqual(code, 200)
        self.assertIn("phase", json.loads(body))

    def test_wrong_password_and_logout(self):
        self.app.konten.add("chef", "geheim123", "admin")
        self.assertEqual(self.req("/api/v3/login", {"name": "chef", "password": "falsch!!"})[0], 401)
        c = self.login("chef")
        self.assertEqual(self.req("/api/v3/config", cookie=c)[0], 200)
        self.req("/api/v3/logout", {}, cookie=c)
        self.assertEqual(self.req("/api/v3/config", cookie=c)[0], 401)

    def test_kunde_rights(self):
        self.app.konten.add("chef", "geheim123", "admin")
        self.app.konten.add("kunde1", "geheim123", "kunde", max_niches=1)
        c = self.login("kunde1")
        for path in ("/", "/api/v3/deals", "/api/v3/boerse", "/api/v3/nischen", "/api/v3/ich", "/api/v3/pulse"):
            self.assertEqual(self.req(path, cookie=c)[0], 200, path)
        cfg = json.loads(self.req("/api/v3/config", cookie=c)[2])
        self.assertNotIn("backup_dir", cfg)
        self.assertNotIn("backup_dir_effective", cfg)
        self.assertEqual(json.loads(self.req("/api/v3/pulse", cookie=c)[2])["system"], {})
        for path in ("/api/v3/nutzer", "/api/v3/export?what=sales", "/api/v2/feed", "/api/status"):
            self.assertEqual(self.req(path, cookie=c)[0], 403, path)
        self.assertEqual(self.req("/radar", cookie=c)[0], 302)
        for path, body in (("/api/v3/config", {"scan_rate": 60}), ("/api/v3/backup", {}),
                           ("/api/v3/mode", {"mode": "radar"}), ("/api/v3/boerse/pin", {"id": "x", "on": True}),
                           ("/api/v3/nutzer/neu", {"name": "x2", "password": "geheim123"})):
            self.assertEqual(self.req(path, body, cookie=c)[0], 403, path)
        self.assertEqual(self.app.konten.count(), 2)

    def test_niches_are_shared_but_private_with_limit(self):
        self.app.konten.add("chef", "geheim123", "admin")
        self.app.konten.add("anna", "geheim123", "kunde", max_niches=1)
        self.app.konten.add("ben", "geheim123", "kunde", max_niches=1)
        ca, cb, cc = self.login("anna"), self.login("ben"), self.login("chef")
        spec = {"brand": "Edwin", "model": "505"}
        code, _, body = self.req("/api/v3/nischen/neu", spec, cookie=ca)
        self.assertEqual(code, 200, body)
        nid = json.loads(body)["niche"]["id"]
        self.assertEqual(self.req("/api/v3/nischen/neu", {"brand": "Levi's", "model": "501"}, cookie=ca)[0], 403)
        self.assertEqual(self.req("/api/v3/nischen/neu", spec, cookie=ca)[0], 200)   # eigene erneut: kein Limit
        # Ben sieht Annas Nische nicht – legt er dieselbe an, wird sie geteilt (nur einmal abgefragt)
        self.assertEqual(json.loads(self.req("/api/v3/nischen", cookie=cb)[2])["niches"], [])
        self.assertEqual(self.req(f"/api/v3/nischen/detail?id={nid}", cookie=cb)[0], 400)
        self.assertEqual(self.req("/api/v3/nischen/loeschen", {"id": nid}, cookie=cb)[0], 400)
        self.assertEqual(self.req("/api/v3/nischen/neu", spec, cookie=cb)[0], 200)
        self.assertEqual(len(self.mk.niche.niches), 1)
        self.assertEqual(self.mk.niche.owners(nid), ["anna", "ben"])
        # Anna hört auf: Ben verfolgt sie weiter
        self.assertEqual(self.req("/api/v3/nischen/loeschen", {"id": nid}, cookie=ca)[0], 200)
        self.assertIn(nid, self.mk.niche.niches)
        self.assertEqual(self.mk.niche.owners(nid), ["ben"])
        admin_rows = json.loads(self.req("/api/v3/nischen", cookie=cc)[2])["niches"]
        self.assertEqual(admin_rows[0]["owners"], ["ben"])
        self.req("/api/v3/nischen/loeschen", {"id": nid}, cookie=cb)
        self.assertNotIn(nid, self.mk.niche.niches)                    # niemand mehr: gelöscht

    def test_foreign_origin_rejected(self):
        self.app.konten.add("chef", "geheim123", "admin")
        c = self.login("chef")
        code = self.req("/api/v3/config", {"scan_rate": 20}, cookie=c, headers={"Origin": "https://boese.example"})[0]
        self.assertEqual(code, 403)
        ok = self.req("/api/v3/config", {"scan_rate": 20}, cookie=c,
                      headers={"Origin": f"http://127.0.0.1:{self.port}"})[0]
        self.assertEqual(ok, 200)

    def test_admin_manages_users(self):
        self.app.konten.add("chef", "geheim123", "admin")
        c = self.login("chef")
        self.assertEqual(self.req("/api/v3/nutzer/neu", {"name": "kunde1", "password": "geheim123",
                                                         "role": "kunde", "max_niches": 5}, cookie=c)[0], 200)
        users = json.loads(self.req("/api/v3/nutzer", cookie=c)[2])["users"]
        self.assertEqual({u["name"]: u["max_niches"] for u in users}, {"chef": None, "kunde1": 5})
        self.assertEqual(self.req("/api/v3/nutzer/loeschen", {"name": "chef"}, cookie=c)[0], 400)  # sich selbst nicht
        self.assertEqual(self.req("/api/v3/nutzer/loeschen", {"name": "kunde1"}, cookie=c)[0], 200)

    def test_own_password_change(self):
        self.app.konten.add("chef", "geheim123", "admin")
        self.app.konten.add("kunde1", "geheim123", "kunde")
        c = self.login("kunde1")
        self.assertEqual(self.req("/api/v3/ich/passwort", {"old": "falsch!!", "new": "neu-12345"}, cookie=c)[0], 400)
        self.assertEqual(self.req("/api/v3/ich/passwort", {"old": "geheim123", "new": "neu-12345"}, cookie=c)[0], 200)
        self.assertEqual(self.req("/api/v3/ich", cookie=c)[0], 401)   # überall abgemeldet
        self.login("kunde1", "neu-12345")


class SetupTest(ServerBase):
    """Im Netz ohne Konto (z. B. frisch auf der NAS): erstes Admin-Konto nur mit dem Code aus dem Protokoll."""

    def setUp(self):
        super().setUp()
        self.app.network = True
        self.app.setup_code = "ABCD2345"

    def test_everything_leads_to_setup(self):
        code, h, _ = self.req("/")
        self.assertEqual((code, h["Location"]), (302, "/einrichten"))
        self.assertEqual(json.loads(self.req("/api/v3/deals")[2]).get("setup"), True)
        self.assertEqual(self.req("/einrichten")[0], 200)
        self.assertEqual(self.req("/api/v3/ping")[0], 200)
        self.assertEqual(self.req("/api/v3/nutzer/neu", {"name": "x1", "password": "geheim123"})[0], 401)
        self.assertEqual(self.app.konten.count(), 0)

    def test_wrong_code_then_right_code(self):
        bad = self.req("/api/v3/einrichten", {"code": "ZZZZ9999", "name": "chef", "password": "geheim123"})
        self.assertEqual(bad[0], 400)
        code, h, _ = self.req("/api/v3/einrichten", {"code": "abcd 2345", "name": "chef", "password": "geheim123"})
        self.assertEqual(code, 200)
        c = h["Set-Cookie"].split(";")[0]                          # gleich angemeldet
        self.assertEqual(json.loads(self.req("/api/v3/ich", cookie=c)[2])["role"], "admin")
        self.assertIsNone(self.app.setup_code)                     # Code gilt nur einmal
        self.assertIn(self.req("/api/v3/einrichten", {"code": "ABCD2345", "name": "x2", "password": "geheim123"})[0], (400, 401))
        self.assertEqual(self.app.konten.count(), 1)
        self.assertEqual(self.req("/einrichten")[0], 302)

    def test_code_guessing_is_locked(self):
        for _ in range(5):
            self.req("/api/v3/einrichten", {"code": "FALSCH00", "name": "chef", "password": "geheim123"})
        self.assertEqual(self.req("/api/v3/einrichten", {"code": "ABCD2345", "name": "chef", "password": "geheim123"})[0], 429)


class ServeNetworkTest(unittest.TestCase):
    def test_network_without_admin_starts_in_setup_mode(self):
        with tempfile.TemporaryDirectory() as d:
            started = {}

            class FakeServer:
                def __init__(self, addr, handler):
                    started["addr"] = addr

                def serve_forever(self):
                    raise KeyboardInterrupt

                def server_close(self):
                    pass
            with mock.patch("vinted_snipe.dienst.port_open", lambda *a, **k: False), \
                    mock.patch.object(S, "Server", FakeServer), \
                    mock.patch.object(S.MarketEngine, "start", lambda self: None), \
                    mock.patch.object(S.MarketEngine, "backup", lambda self, **k: None):
                S.serve("0.0.0.0", 0, open_browser=False, db_path=Path(d) / "data.db", keep_awake=False)
            self.assertEqual(len(S.Handler.app.setup_code), 8)
            self.assertTrue(S.Handler.app.network)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


if __name__ == "__main__":
    unittest.main()
