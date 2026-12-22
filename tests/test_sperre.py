"""Sperre durch Vinted (Browser-Prüfung von Cloudflare statt der Seite): erkennen, lange pausieren,
einzeln nachsehen, Daten nicht verfälschen – im Markt-Scanner und im Sniper."""

import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
import urllib.error
from email.message import Message
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))

from test_market import CATS, FakeClient as MarketFake, wait_idle  # noqa: E402
from test_sniper import Clock, FakeClient as SniperFake, FakeNotifier, catalog_html, package  # noqa: E402

from vinted_snipe import notify, pruefen  # noqa: E402
from vinted_snipe.dienst import blocked_lines  # noqa: E402
from vinted_snipe.market import BLOCK_WAITS, MarketEngine  # noqa: E402
from vinted_snipe.mstore import MarketStore  # noqa: E402
from vinted_snipe.scraper import (BlockedError, HTTPStatusError, ItemDetails, VintedClient, VintedError,  # noqa: E402
                                  is_challenge)
from vinted_snipe.sniper.alerts import summary  # noqa: E402
from vinted_snipe.sniper.engine import SniperEngine  # noqa: E402
from vinted_snipe.sniper.store import SniperStore  # noqa: E402

CHALLENGE = (b"<!doctype html><html><head><title>Vinted</title></head><body><p>Please wait</p>"
             b"<p>Enable JavaScript and cookies to continue</p></body></html>")


def http_error(code, body=b"", headers=None):
    h = Message()
    for k, v in (headers or {}).items():
        h[k] = v
    return urllib.error.HTTPError("https://www.vinted.de/catalog", code, "Forbidden", h, io.BytesIO(body))


class FakeOpener:
    def __init__(self, error=None, body=b""):
        self.error, self.body, self.urls = error, body, []

    def open(self, req, timeout=None):
        self.urls.append(req.full_url)
        if self.error:
            raise self.error
        return _Resp(self.body)


class _Resp(io.BytesIO):
    headers = Message()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def client_with(opener):
    c = VintedClient(delay=0)
    c._opener = opener
    c._warmed.update(["de"])
    c._reserve_slot = lambda: None
    return c


class DetectTest(unittest.TestCase):
    def test_challenge_by_header_or_page(self):
        self.assertTrue(is_challenge(403, {"cf-mitigated": "challenge"}))
        self.assertTrue(is_challenge(403, {}, CHALLENGE))
        self.assertFalse(is_challenge(403, {}, b"<html>Zu viele Anfragen</html>"))
        self.assertFalse(is_challenge(200, {}, "<html>normale Seite</html>"))
        # normale Seite mit eingebettetem Cloudflare-Skript ist keine Sperre
        self.assertFalse(is_challenge(200, {}, '<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script>'))
        self.assertTrue(is_challenge(200, {}, CHALLENGE))

    def test_client_raises_blocked_error_not_plain_throttle(self):
        c = client_with(FakeOpener(http_error(403, CHALLENGE, {"cf-mitigated": "challenge"})))
        with self.assertRaises(BlockedError) as cm:
            c._get("https://www.vinted.de/catalog?order=newest_first", anon=True)
        self.assertIn("Browser-Prüfung", str(cm.exception))
        self.assertEqual(cm.exception.code, 403)
        # gewöhnliches 429 bleibt eine Bremse
        c = client_with(FakeOpener(http_error(429, b"slow down")))
        with self.assertRaises(HTTPStatusError) as cm:
            c._get("https://www.vinted.de/catalog", anon=True)
        self.assertNotIsInstance(cm.exception, BlockedError)

    def test_item_page_without_item_data_is_never_a_check(self):
        c = client_with(FakeOpener(body=b"<html><body>Willkommen bei Vinted</body></html>"))
        with self.assertRaises(VintedError):
            c.fetch_item("https://www.vinted.de/items/1")
        c = client_with(FakeOpener(body=CHALLENGE))
        with self.assertRaises(BlockedError):
            c.fetch_item("https://www.vinted.de/items/1")
        c = client_with(FakeOpener(http_error(404)))
        self.assertTrue(c.fetch_item("https://www.vinted.de/items/1").gone)
        payload = '{"item":{"id":1,"is_reserved":false,"can_buy":true}}'
        page = f"<script>self.__next_f.push([1,{json.dumps(payload)}])</script>".encode()
        c = client_with(FakeOpener(body=page))
        d = c.fetch_item("https://www.vinted.de/items/1")
        self.assertTrue(d.is_item)
        self.assertFalse(d.sold)


def rows(ids):
    return [{"id": i, "title": "Nike Shirt", "brand": "Nike", "brand_key": "nike", "seg": "1242", "cat": 1242,
             "size": "", "cond": "Sehr gut", "price": 30, "fee": 2, "image": "", "favs": 0, "business": 0}
            for i in ids]


class BlockClient(MarketFake):
    def __init__(self):
        super().__init__()
        self.blocked = False

    def fetch_page(self, q, page):
        self.requests += 1
        if self.blocked:
            raise BlockedError("https://www.vinted.de/catalog")
        cat = (q.extra_params or {}).get("catalog[]", [None])[0]
        return self.lists.get(cat, [])[(page - 1) * 96: page * 96], {}

    def fetch_item(self, url):
        if self.blocked:
            self.requests += 1
            raise BlockedError(url)
        return super().fetch_item(url)


class MarketBlockTest(unittest.TestCase):
    def setUp(self):
        self.store = MarketStore(":memory:")
        self.fake = BlockClient()
        self.notes = []
        self.eng = self.engine()

    def engine(self):
        eng = MarketEngine(self.store, self.fake, categories=lambda d: CATS)
        eng.notify = lambda title, text: self.notes.append(title)
        eng.ensure_segments()
        return eng

    def tick(self, eng=None):
        eng = eng or self.eng
        eng._tick()
        wait_idle(eng)

    def test_block_stops_all_requests_then_probes_singly(self):
        self.fake.blocked = True
        self.tick()                                       # erste Abrufe laufen in die Prüfung
        b = self.eng.block
        self.assertTrue(b["since"])
        self.assertAlmostEqual(b["next"] - time.time(), BLOCK_WAITS[0], delta=5)
        self.assertEqual(self.store.get_setting("block")["level"], 0)
        n = self.fake.requests
        for _ in range(5):                                # während der Pause: keine einzige Anfrage
            self.tick()
        self.assertEqual(self.fake.requests, n)
        self.assertIn("blockiert", self.eng.status["phase"])
        self.assertEqual(self.notes, [])                  # beim ersten Mal noch keine Mitteilung
        # Pause vorbei: genau ein Testabruf, der wieder scheitert → längere Pause, jetzt mit Mitteilung
        self.eng.block["next"] = time.time() - 1
        self.tick()
        self.assertEqual(self.fake.requests, n + 1)
        self.assertEqual(self.eng.block["level"], 1)
        self.assertAlmostEqual(self.eng.block["next"] - time.time(), BLOCK_WAITS[1], delta=5)
        self.assertEqual(len(self.notes), 1)
        # Vinted lässt wieder durch: Sperre vorbei, halbes Tempo, Mitteilung
        self.fake.blocked = False
        self.eng.block["next"] = time.time() - 1
        self.tick()
        self.assertEqual(self.eng.block, {})
        self.assertEqual(self.store.get_setting("block"), {})
        self.assertEqual(self.eng.ceiling, self.eng.config["scan_rate"] * 0.5)
        self.assertGreater(self.eng.ceiling_until, time.time() + 5 * 3600)
        self.assertEqual(len(self.notes), 2)
        self.assertTrue(self.eng.pulse()["last_block"]["until"])
        self.assertIsNone(self.eng.pulse()["blocked"])

    def test_block_survives_restart(self):
        self.fake.blocked = True
        self.tick()
        n = self.fake.requests
        eng2 = self.engine()                              # Neustart (z. B. Update): weiter Pause
        self.assertTrue(eng2.is_blocked())
        eng2._tick()
        wait_idle(eng2)
        self.assertEqual(self.fake.requests, n)
        self.assertTrue(eng2.pulse()["blocked"]["next_in"] > 60)

    def test_deal_round_refused_while_blocked(self):
        self.fake.blocked = True
        self.tick()
        r = self.eng.deal_round(n=5)
        self.assertTrue(r["blocked"])
        self.assertEqual(r["total"], 0)

    def test_blocked_item_check_records_nothing(self):
        self.store.upsert(rows([5]), time.time() - 7200)
        self.store._db.execute("UPDATE items SET status = 'weg', gone_at = ? WHERE id = 5", (time.time() - 600,))
        self.fake.blocked = True
        before = self.store.query("SELECT COUNT(*) FROM checks")[0][0]
        self.eng._submit("check", self.eng.check_some)
        wait_idle(self.eng)
        self.assertEqual(self.store.query("SELECT COUNT(*) FROM checks")[0][0], before)


class SniperBlockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = SniperStore(Path(self.tmp.name) / "s.db")
        self.store.save_settings({"pruefen": "aus", "niche_count": 5})
        self.clock = Clock()
        self.client = SniperFake()
        self.notes = FakeNotifier()
        self.eng = SniperEngine(self.store, client=self.client, notifier=self.notes, now=self.clock,
                                sleep=lambda s: None)
        self.eng.set_package(package(), "datei")

    def test_block_pauses_long_and_tells_the_customer_once(self):
        w = next(iter(self.eng.watches.values()))
        self.client.error = BlockedError(w.url)
        self.assertEqual(self.eng.poll(w), [])
        self.assertEqual(self.eng.status()["phase"], "blockiert")
        self.assertAlmostEqual(self.eng.backoff_until - self.clock(), 15 * 60, delta=1)
        self.assertEqual(self.notes.sent, [])
        self.clock.t += 15 * 60 + 1
        self.eng.poll(w)                                   # Testabruf scheitert: 30 Min., Hinweis
        self.assertAlmostEqual(self.eng.backoff_until - self.clock(), 30 * 60, delta=1)
        self.assertEqual(len(self.notes.sent), 1)
        self.assertIn("notice", self.notes.sent[0])
        self.assertEqual(summary(self.notes.sent[0])["action"], "hinweis")
        self.clock.t += 30 * 60 + 1
        self.client.error = None
        self.client.pages[w.url] = catalog_html([])
        self.eng.poll(w)                                   # wieder durchgelassen
        self.assertIsNone(self.eng.status()["blocked"])
        self.assertEqual(len(self.notes.sent), 2)
        self.assertEqual(self.store.get("block"), {})

    def test_block_survives_restart(self):
        w = next(iter(self.eng.watches.values()))
        self.client.error = BlockedError(w.url)
        self.eng.poll(w)
        eng2 = SniperEngine(self.store, client=self.client, notifier=self.notes, now=self.clock, sleep=lambda s: None)
        self.assertGreater(eng2.backoff_until, self.clock() + 60)
        self.assertEqual(eng2.status()["phase"], "kein Paket")   # Paket fehlt noch, Sperre bleibt vermerkt
        eng2.set_package(package(), "datei")
        self.assertEqual(eng2.status()["phase"], "blockiert")


class PruefenTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.main = Path(self.tmp.name) / "data.db"
        self.ms = MarketStore(Path(self.tmp.name) / "market.db")
        now = time.time()
        self.now = now
        self.ms.upsert(rows(range(1, 121)), now - 5 * 86400)
        chk = []
        # vor 3 Tagen: echte Prüfungen (verkauft und gelöscht dabei)
        for i in range(1, 41):
            chk.append((i, now - 3 * 86400, 48.0, "nike", 1, 30.0, 1 if i % 3 == 0 else -1 if i % 7 == 0 else 0, "panel"))
        # gestern: 50 Prüfungen, kein einziger Verkauf, nichts gelöscht → keine echten Inseratsseiten
        for i in range(41, 91):
            chk.append((i, now - 86400, 96.0, "nike", 1, 30.0, 0, "weg"))
        self.ms._db.executemany("INSERT INTO checks VALUES (?,?,?,?,?,?,?,?)", chk)
        self.ms._db.execute("UPDATE items SET gone_at = ?, status = 'aktiv', checked_at = ? WHERE id BETWEEN 41 AND 90",
                            (now - 2 * 86400, now - 86400))

    def test_finds_and_repairs_days_without_real_item_pages(self):
        db = sqlite3.connect(str(Path(self.tmp.name) / "market.db"))
        days = pruefen.check_days(db, self.now)
        self.assertEqual([d["suspicious"] for d in days], [False, True])
        removed, reset = pruefen.repair(db, [d["day"] for d in days if d["suspicious"]])
        db.commit()
        self.assertEqual((removed, reset), (50, 50))
        self.assertEqual(db.execute("SELECT COUNT(*) FROM checks").fetchone()[0], 40)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM items WHERE status = 'weg' AND checked_at IS NULL").fetchone()[0], 50)

    def test_run_reports_and_test_fetch(self):
        lines = []

        class Blocked:
            def _fetch(self, url, login=False):
                raise BlockedError(url)
        pruefen.run(self.main, fetch=True, out=lines.append, client=Blocked(), now=self.now)
        text = "\n".join(lines)
        self.assertIn("verdächtig", text)
        self.assertIn("--reparieren", text)
        self.assertIn("✗ Suchseite: Browser-Prüfung", text)
        self.assertIn("blockiert", text)
        lines.clear()
        pruefen.run(self.main, fix=True, fetch=False, out=lines.append, now=self.now)
        self.assertIn("✓ Repariert: 50", "\n".join(lines))


class SmallPartsTest(unittest.TestCase):
    def test_desktop_notice_on_mac(self):
        calls = []
        old = sys.platform
        try:
            sys.platform = "darwin"
            self.assertTrue(notify.desktop('Titel', 'Text mit "Zitat"', run=lambda a, **k: calls.append(a)))
        finally:
            sys.platform = old
        self.assertEqual(calls[0][0], "osascript")
        self.assertIn('\\"Zitat\\"', calls[0][2])

    def test_status_lines(self):
        self.assertEqual(blocked_lines({"phase": "x"}), [])
        lines = blocked_lines({"blocked": {"since": time.time() - 3600, "next_in": 900}})
        self.assertIn("Vinted blockiert", lines[0])
        self.assertIn("15 Min.", lines[0])


if __name__ == "__main__":
    unittest.main()
