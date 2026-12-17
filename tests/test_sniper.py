"""Tests für den Sniper: Takt, Altersschätzung, Seiten lesen, Bewertung, Engine, Alarme, Paket, Oberfläche."""

import bisect
import gzip
import io
import json
import random
import statistics
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_boerse import BoerseTest  # noqa: E402  (gemeinsame Testdaten für den Markt)
from test_konten import ServerBase  # noqa: E402

from vinted_snipe.paket import PaketCache, build_package, decode, encode  # noqa: E402
from vinted_snipe.scraper import HTTPStatusError, ItemDetails  # noqa: E402
from vinted_snipe.sniper import web as W  # noqa: E402
from vinted_snipe.sniper.alerts import Notifier, summary  # noqa: E402
from vinted_snipe.sniper.clock import IdClock, PhaseClock  # noqa: E402
from vinted_snipe.sniper.engine import SniperEngine, TokenBucket, Watch  # noqa: E402
from vinted_snipe.sniper.fetch import Item, fingerprint, parse_items, watch_url  # noqa: E402
from vinted_snipe.sniper.model import Costs, Valuator, max_buy_price  # noqa: E402
from vinted_snipe.sniper.quelle import PaketError, PaketQuelle  # noqa: E402
from vinted_snipe.sniper.store import SniperStore  # noqa: E402


# ---------- gemeinsame Testdaten ----------
_PKG = None


def package() -> dict:
    """Ein echtes Datenpaket, gebaut aus einem kleinen Markt (Nike Dunk Low, Air Force 1, Sneaker)."""
    global _PKG
    if _PKG is None:
        t = BoerseTest()
        t.setUp()
        t.fill()
        for i in range(6):
            s = t.add("Nike Dunk Low Panda 42", 78 + i, -1 + i / 10)[0]
            t.store.record_check(t.store.get(s["id"]), ItemDetails(sold=True, can_buy=False, price=78.0 + i),
                                 t.now - 86400 + 3600 + i * 60)
        t.b.refresh(now=t.now + 7200)
        pkg = build_package(t.store, t.b, brand_ids={"nike": 53}, now=t.now + 7300)
        pkg["valid_until"] = time.time() + 7 * 86400
        pkg["niches"] = [{"ticker": "p:nike|sneaker|dunk+low", "name": "Nike Dunk Low", "family": "Sneaker",
                          "roots": ["Herren"], "kurs": 66.0, "deals_day": 3.0, "listed_day": 20, "avg_profit": 15,
                          "deal_share": 0.1, "score": 45.0,
                          "query": {"text": "dunk low", "brand_id": 53, "cats": [1242], "price_from": 20,
                                    "price_to": 60}}]
        _PKG = pkg
    return json.loads(json.dumps(_PKG))


def item(i, title="Nike Dunk Low Panda 43", price=30.0, brand="Nike", cond="Sehr gut", size="43", **kw):
    return Item(id=i, title=title, url=f"https://www.vinted.de/items/{i}", price=price, fee=round(0.7 + price * 0.05, 2),
                total=None, brand=brand, size=size, cond=cond, fav=kw.get("fav", 0),
                promoted=kw.get("promoted", False), business=kw.get("business", False), user_id=1,
                photo=f"https://images1.vinted.net/t/{i}/f800/x.jpeg", thumb="")


def catalog_html(raw_items: list[dict]) -> str:
    payload = '0:["x",{"items":{"items":' + json.dumps(raw_items) + '},"pagination":{"total_entries":1}}]'
    return f"<script>self.__next_f.push([1,{json.dumps(payload)}])</script>"


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


# ---------- Takt ----------
def simulate(period=122.3, phase=37.0, p_change=0.95, p_stale=0.05, hours=4, seed=1):
    """Vinted erneuert eine Suche alle `period` Sekunden (mit Wahrscheinlichkeit p_change etwas Neues),
    manchmal liefert ein Server eine ältere Fassung. Ergebnis: Abrufe je Erneuerung und Verzögerung."""
    rnd = random.Random(seed)
    c = PhaseClock()
    snaps, sid, tt = [], 0, phase
    while tt < hours * 3600 + 400:
        if rnd.random() < p_change:
            sid += 1
        snaps.append((tt, sid))
        tt += period
    times = [s[0] for s in snaps]
    first = {}
    for tt, s in snaps:
        first.setdefault(s, tt)
    t, seen, polls, lat = 0.0, 0, 0, []
    while t < hours * 3600:
        t = max(t + 0.05, c.next_poll(t))
        i = bisect.bisect_right(times, t) - 1
        cur = snaps[i][1] if i >= 0 else 0
        if i >= 1 and rnd.random() < p_stale:
            cur = snaps[i - 1][1]
        c.observe(t, f"s{cur}")
        polls += 1
        if cur > seen:
            if seen:                                  # die erste Antwort zählt nicht (Ausgangslage)
                lat.append(t - first[cur])
            seen = cur
    n_ref = sum(1 for x in times if x < hours * 3600)
    lat.sort()
    return c, polls / n_ref, statistics.median(lat), lat[int(len(lat) * 0.9)]


class ClockTest(unittest.TestCase):
    def test_locks_onto_refresh_and_polls_little(self):
        c, per, med, p90 = simulate()
        self.assertGreater(c.changes, 100)
        self.assertLess(c.width, 15)            # Fenster eng (kurz nach einer Kontrolle kurz breiter)
        self.assertLess(per, 2.0)              # kaum mehr als eine Abfrage pro Erneuerung
        self.assertLess(med, 6.0)              # neue Inserate meist wenige Sekunden nach der Erneuerung
        self.assertLess(p90, 20.0)
        self.assertAlmostEqual(c.period, 122.3, delta=1.5)

    def test_quiet_searches_stay_cheap(self):
        c, per, med, _ = simulate(p_change=0.2, seed=3)
        self.assertLess(per, 3.5)
        self.assertLess(med, 40.0)

    def test_stale_answer_is_recognised(self):
        c = PhaseClock()
        self.assertEqual(c.observe(0.0, "a"), "neu")
        self.assertEqual(c.observe(30.0, "a"), "gleich")
        self.assertEqual(c.observe(60.0, "b"), "neu")
        self.assertEqual(c.observe(70.0, "a"), "alt")           # ein anderer Server mit älterer Fassung
        self.assertEqual(c.stale, 1)
        self.assertGreaterEqual(c.next_poll(70.0), 73.0)         # nicht sofort wieder abfragen

    def test_sticky_stale_server_does_not_loop(self):
        c = PhaseClock()
        t, polls = 0.0, 0
        # Fassung "a" bis 100 s, dann "b"; ab 150 s antwortet ein zurückliegender Server 5 Minuten lang mit "a"
        while t < 600:
            t = max(t + 0.05, c.next_poll(t))
            fp = "a" if t < 100 or 150 <= t < 450 else "b"
            c.observe(t, fp)
            polls += 1
        self.assertLess(polls, 60)

    def test_id_clock_estimates_upload_time(self):
        ic = IdClock(rate=200)
        ic.see(1_000_000, 1000.0)
        self.assertAlmostEqual(ic.raw_age(1_000_000 - 2000, 1000.0), 10.0, delta=0.01)
        ic.see(1_000_000 + 200 * 5, 1003.0)                     # weiter fortgeschritten: neuer Bezugspunkt
        self.assertAlmostEqual(ic.created(1_000_000 + 1000), 1003.0, delta=0.01)
        ic.see(900_000, 1004.0)                                 # ältere Antwort verschiebt nichts
        self.assertAlmostEqual(ic.created(1_000_000 + 1000), 1003.0, delta=0.01)

    def test_id_clock_learns_publish_delay_from_item_pages(self):
        from vinted_snipe.sniper.clock import page_age
        self.assertEqual(page_age("wenigen Sek."), (0.0, 59.0))
        self.assertEqual(page_age("3 Min."), (180.0, 239.0))
        self.assertIsNone(page_age("5 h"))
        from vinted_snipe.sniper.clock import START_OFFSET
        ic = IdClock(rate=200)
        ic.see(1_000_000, 1000.0)
        self.assertEqual(ic.offset, START_OFFSET)                 # gemessener Startwert
        # Inseratsseiten sagen: veröffentlicht ~90 s später, als die ID verrät
        for k in range(6):
            iid = 1_000_000 - 200 * (180 + k * 60)                # laut ID 180 s, 240 s, … alt
            ic.calibrate(iid, f"{1 + k} Min.", 1000.0)
            if k < 4:
                self.assertEqual(ic.offset, START_OFFSET)         # unter 5 Abgleichen gilt der Startwert
        self.assertAlmostEqual(ic.offset, 90.5, delta=1)
        ic2 = IdClock(rate=200)
        ic2.load_cal(ic.cal_values() + ["kaputt"])                # nach Neustart übernommen
        self.assertAlmostEqual(ic2.offset, 90.5, delta=1)
        self.assertAlmostEqual(ic.age(1_000_000 - 200 * 150, 1000.0), 150 - ic.offset, delta=0.1)
        self.assertEqual(ic.raw_age(1_000_000 - 200 * 150, 1000.0), 150.0)

    def test_token_bucket(self):
        b = TokenBucket(30, burst=2, now=0.0)
        self.assertTrue(b.take(0.0))
        self.assertTrue(b.take(0.0))
        self.assertFalse(b.take(0.0))
        self.assertTrue(b.take(2.0))                            # 30 pro Minute: alle 2 s einer


# ---------- Seiten lesen ----------
class FetchTest(unittest.TestCase):
    RAW = [{"id": 7001, "title": "Nike Dunk Low Panda", "url": "/items/7001-nike", "favouriteCount": 3,
            "price": {"amount": "45.0", "currencyCode": "EUR"}, "serviceFee": {"amount": "2.95"},
            "totalItemPrice": {"amount": "47.95"}, "isPromoted": False,
            "photos": [{"url": "https://images1.vinted.net/t/a/f800/x.jpeg"}], "thumbnailUrl": "https://t/x.jpg",
            "user": {"id": 99, "isBusiness": True},
            "itemBox": {"firstLine": "Nike", "secondLine": "43 · Sehr gut"}},
           {"id": 7002, "title": "ohne Preis"}]

    def test_parse_items(self):
        items = parse_items(catalog_html(self.RAW), "www.vinted.de")
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual((it.id, it.price, it.fee, it.brand, it.size, it.cond, it.fav),
                         (7001, 45.0, 2.95, "Nike", "43", "Sehr gut", 3))
        self.assertEqual(it.url, "https://www.vinted.de/items/7001-nike")
        self.assertTrue(it.business)
        self.assertIn("f800", it.photo)

    def test_fingerprint_ignores_live_likes(self):
        a = parse_items(catalog_html(self.RAW), "www.vinted.de")
        raw2 = json.loads(json.dumps(self.RAW))
        raw2[0]["favouriteCount"] = 9
        b = parse_items(catalog_html(raw2), "www.vinted.de")
        self.assertEqual(fingerprint(a), fingerprint(b))
        raw2[0]["price"]["amount"] = "40.0"                     # Preis geändert: neue Fassung
        self.assertNotEqual(fingerprint(a), fingerprint(parse_items(catalog_html(raw2), "www.vinted.de")))

    def test_watch_url(self):
        u = watch_url({"text": "dunk low", "brand_ids": [53], "cats": [1242], "price_from": 20, "price_to": 60}, "fr")
        self.assertTrue(u.startswith("https://www.vinted.fr/catalog?"))
        for part in ("order=newest_first", "brand_ids", "53", "catalog", "1242", "price_to=60"):
            self.assertIn(part, u)


# ---------- Bewertung ----------
class ModelTest(unittest.TestCase):
    def setUp(self):
        self.v = Valuator(package())

    def est(self, title, price, cond="Sehr gut", brand="Nike", **kw):
        return self.v.estimate({"title": title, "brand": brand, "price": price, "cond": cond, **kw}, costs=Costs())

    def test_cheap_listing_is_a_buy(self):
        e = self.est("Nike Dunk Low Panda 43", 30.0)
        self.assertEqual(e.name, "Nike Dunk Low")
        self.assertEqual(e.action, "kaufen")
        self.assertGreater(e.profit, 15)
        self.assertGreater(e.max_buy, 30)
        # Kosten: Käuferschutz 0,70 € + 5 %, Versand, Verpackung
        self.assertAlmostEqual(e.buy_total, 30 + 0.7 + 1.5 + 4.5, delta=0.05)
        self.assertGreaterEqual(e.list_price, e.value)

    def test_offer_and_too_expensive(self):
        mb = self.est("Nike Dunk Low Panda 43", 30.0).max_buy
        e = self.est("Nike Dunk Low Panda 43", round(mb / 0.85))
        self.assertEqual(e.action, "angebot")
        self.assertLessEqual(e.offer, mb)
        self.assertAlmostEqual(e.offer_profit, 8.0, delta=1.2)  # Angebot = höchster Preis für den Mindestgewinn
        self.assertEqual(self.est("Nike Dunk Low Panda 43", 150.0).action, "zu teuer")

    def test_flags_lower_confidence(self):
        base = self.est("Nike Dunk Low Panda 43", 35.0)
        kids = self.est("Nike Dunk Low Panda Kinder 30", 35.0, size="30")
        acc = self.est("Nike Dunk Low Schnürsenkel", 35.0)
        self.assertIn("Kinderartikel?", kids.flags)
        self.assertIn("Zubehör?", acc.flags)
        self.assertLess(kids.conf, base.conf)
        self.assertLess(acc.conf, base.conf)

    def test_brand_from_title_when_missing(self):
        e = self.est("Nike Dunk Low Panda 43", 30.0, brand="")
        self.assertIsNotNone(e)
        self.assertIn("Marke fehlt im Inserat", e.flags)

    def test_unknown_brand_has_no_value(self):
        self.assertIsNone(self.est("Gucci Tasche", 30.0, brand="Gucci"))

    def test_max_buy_price(self):
        c = Costs(ship_in=4.5, packaging=0.5, min_profit=10)
        mb = max_buy_price(66.0, c)
        # bei genau diesem Preis bleiben 10 € Gewinn
        self.assertAlmostEqual(66.0 - 0.5 - (mb + 0.7 + 0.05 * mb + 4.5), 10.0, delta=0.01)


# ---------- Engine ----------
class FakeClient:
    def __init__(self):
        self.pages: dict[str, str] = {}
        self.calls: list[str] = []
        self.error: Exception | None = None
        self.details = ItemDetails(can_buy=True, price=30.0, category_path=["Herren", "Schuhe", "Sneaker"])

    def _get(self, url, anon=False):
        assert anon, "Der Sniper ruft Vinted nie mit Login ab"
        self.calls.append(url)
        if self.error:
            raise self.error
        return self.pages.get(url, catalog_html([]))

    def fetch_item(self, url):
        self.calls.append(url)
        return self.details


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def send(self, hit):
        self.sent.append(hit)

    def status(self):
        return {}


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = SniperStore(Path(self.tmp.name) / "s.db")
        self.store.save_settings({"pruefen": "aus", "niche_count": 5})
        self.clock = Clock()
        self.client = FakeClient()
        self.notes = FakeNotifier()
        self.eng = SniperEngine(self.store, client=self.client, notifier=self.notes, now=self.clock,
                                sleep=lambda s: None)
        self.eng.set_package(package(), "datei")

    def watch(self):
        return next(iter(self.eng.watches.values()))

    def test_niche_from_package_becomes_watch(self):
        w = self.watch()
        self.assertEqual(w.kind, "nische")
        self.assertIn("brand_ids", w.url)
        self.assertEqual(w.fam_hint, "sneaker")

    def test_baseline_then_new_item_alerts_once(self):
        w = self.watch()
        base = self.eng.handle(w, [item(5000, price=31.0), item(5001, price=200.0)], self.clock())
        self.assertEqual(len(base), 1)
        self.assertTrue(base[0]["baseline"])
        self.assertEqual(self.notes.sent, [])                    # Ausgangslage: nichts melden
        self.clock.t += 125
        new = [item(5002, price=32.0), item(5000, price=31.0), item(5001, price=200.0)]
        hits = self.eng.handle(w, new, self.clock())
        self.assertEqual([h["id"] for h in hits], [5002])
        self.assertEqual([h["id"] for h in self.notes.sent], [5002])
        stored = self.store.hit(5002)
        self.assertEqual(stored["action"], "kaufen")
        self.assertGreater(stored["profit"], 15)
        self.assertEqual(stored["watch_name"], "Nike Dunk Low")
        # dieselbe Antwort noch einmal: nichts Neues
        self.clock.t += 5
        self.assertEqual(self.eng.handle(w, new, self.clock()), [])
        self.assertEqual(len(self.notes.sent), 1)

    def test_learned_clock_survives_restart(self):
        w = self.watch()
        w.clock.base, w.clock.period = (1000.0, 1002.0), 121.5
        self.eng._save_clocks(self.clock())
        eng2 = SniperEngine(self.store, client=self.client, notifier=self.notes, now=self.clock, sleep=lambda s: None)
        eng2.set_package(package(), "datei")
        w2 = next(iter(eng2.watches.values()))
        self.assertEqual((w2.clock.base, w2.clock.period), ((1000.0, 1002.0), 121.5))
        self.clock.t += 7 * 3600                                  # zu alt: neu lernen
        eng3 = SniperEngine(self.store, client=self.client, notifier=self.notes, now=self.clock, sleep=lambda s: None)
        eng3.set_package(package(), "datei")
        self.assertIsNone(next(iter(eng3.watches.values())).clock.base)

    def test_learned_publish_delay_survives_restart(self):
        self.store.put("idcal", [80.0, 85.0, 90.0, 95.0, 100.0])
        eng2 = SniperEngine(self.store, client=self.client, notifier=self.notes, now=self.clock, sleep=lambda s: None)
        self.assertEqual(eng2.idclock.offset, 90.0)
        self.assertEqual(eng2.status()["id_samples"], 5)

    def test_old_bumped_listing_is_shown_but_not_alerted(self):
        w = self.watch()
        rate = self.eng.idclock.rate
        self.eng.handle(w, [item(10_000_000, price=31.0)], self.clock())
        self.clock.t += 125
        old_id = int(10_000_000 + rate * 125 - rate * 5 * 3600)     # laut ID vor 5 Stunden erstellt
        hits = self.eng.handle(w, [item(old_id, price=32.0), item(10_000_000, price=31.0)], self.clock())
        self.assertEqual([h["id"] for h in hits], [old_id])
        self.assertIn("älteres Inserat (hochgeschoben)", hits[0]["est"]["flags"])
        self.assertEqual(self.notes.sent, [])
        self.eng.apply_settings({"alert_old": True})
        w = self.watch()
        self.clock.t += 125
        self.eng.handle(w, [item(old_id - 5, price=32.0)], self.clock())
        self.assertEqual([h["id"] for h in self.notes.sent], [old_id - 5])

    def test_seen_in_other_search_is_not_alerted_twice(self):
        self.store.save_watch("Dunk", {"text": "dunk", "brands": ["Nike"], "fams": ["sneaker"]})
        self.eng.rebuild_watches()
        a, b = sorted(self.eng.watches.values(), key=lambda w: w.kind)
        for w in (a, b):
            self.eng.handle(w, [item(6000, price=31.0)], self.clock())
        self.clock.t += 125
        self.eng.handle(a, [item(6001, price=32.0), item(6000, price=31.0)], self.clock())
        self.eng.handle(b, [item(6001, price=32.0), item(6000, price=31.0)], self.clock())
        self.assertEqual([h["id"] for h in self.notes.sent], [6001])

    def test_filters_budget_and_offers(self):
        w = self.watch()
        self.eng.handle(w, [], self.clock())
        mb = self.eng.val.estimate({"title": "Nike Dunk Low Panda 43", "brand": "Nike", "price": 30.0,
                                    "cond": "Sehr gut"}, costs=self.eng.costs()).max_buy
        offer_price = round(mb / 0.88)
        self.eng.apply_settings({"budget": 25})
        w = self.watch()
        self.eng.handle(w, [], self.clock())
        self.clock.t += 125
        hits = self.eng.handle(w, [item(7000, price=30.0), item(7001, price=offer_price),
                                   item(7002, price=20.0, title="Nike Dunk Low Panda 43 Kinder", size="30")],
                               self.clock())
        self.assertEqual(hits, [])                               # 30 € über Budget, Kinderartikel aus
        self.eng.apply_settings({"budget": 0})
        w = self.watch()
        self.eng.handle(w, [], self.clock())
        self.clock.t += 125
        hits = {h["id"]: h for h in self.eng.handle(w, [item(7010, price=30.0), item(7011, price=offer_price)],
                                                    self.clock())}
        self.assertEqual(hits[7010]["action"], "kaufen")
        self.assertEqual(hits[7011]["action"], "angebot")
        self.assertLess(hits[7011]["score"], hits[7010]["score"])  # Angebote: Annahme ist unsicher
        self.eng.apply_settings({"offers": False})
        w = self.watch()
        self.eng.handle(w, [], self.clock())
        self.clock.t += 125
        self.assertEqual(self.eng.handle(w, [item(7021, price=offer_price)], self.clock()), [])

    def test_custom_watch_sizes_and_exclude(self):
        self.store.save_watch("Dunk 43", {"brands": ["Nike"], "fams": ["sneaker"], "sizes": ["43"],
                                          "exclude": "defekt"})
        self.store.save_settings({"auto": False})
        self.eng.cfg = self.store.settings()
        self.eng.rebuild_watches()
        w = self.watch()
        self.assertEqual(w.kind, "eigene")
        self.assertIn("brand_ids", w.url)                        # Marke über die ID aus dem Paket
        self.eng.handle(w, [], self.clock())
        self.clock.t += 125
        hits = self.eng.handle(w, [item(8000, price=30.0, size="42"), item(8001, price=30.0, size="43"),
                                   item(8002, price=30.0, title="Nike Dunk Low Panda defekt")], self.clock())
        self.assertEqual([h["id"] for h in hits], [8001])

    def test_poll_uses_page_and_throttle_backs_off(self):
        w = self.watch()
        self.client.pages[w.url] = catalog_html(FetchTest.RAW)
        self.eng.poll(w)
        self.assertEqual(self.client.calls, [w.url])
        self.assertTrue(w.baseline_done)
        self.client.error = HTTPStatusError("zu viele", 429)
        self.eng.poll(w)
        self.assertGreater(self.eng.backoff_until, self.clock())
        self.assertLess(self.eng.bucket.per_min, self.eng.cfg["rate"])
        self.assertEqual(self.eng.status()["phase"], "gebremst")
        self.assertIsNone(self.eng.step() and None)              # gebremst: keine Abfrage
        self.assertEqual(len(self.client.calls), 2)

    def test_verify_before_alert(self):
        self.eng.apply_settings({"pruefen": "vor"})
        w = self.watch()
        self.eng.handle(w, [], self.clock())
        self.clock.t += 125
        self.eng.handle(w, [item(9000, price=30.0)], self.clock())
        self.assertEqual(self.notes.sent, [])                    # erst prüfen, dann melden
        self.eng.verify(9000, before=True)
        self.assertEqual([h["id"] for h in self.notes.sent], [9000])
        self.assertEqual(self.store.hit(9000)["checked"]["status"], "verfügbar")
        # schon verkauft: kein Alarm
        self.client.details = ItemDetails(sold=True, can_buy=False, price=30.0)
        self.clock.t += 125
        self.eng.handle(w, [item(9001, price=30.0), item(9000, price=30.0)], self.clock())
        self.eng.verify(9001, before=True)
        self.assertEqual(len(self.notes.sent), 1)
        self.assertEqual(self.store.hit(9001)["checked"]["status"], "verkauft")

    def test_tiers_when_rate_is_too_low(self):
        for i in range(12):
            self.store.save_watch(f"S{i}", {"text": f"dunk {i}", "brands": ["Nike"]})
        self.eng.rebuild_watches()
        self.assertEqual({w.tier for w in self.eng.watches.values()}, {1})
        self.eng.apply_settings({"rate": 6})
        tiers = [w.tier for w in self.eng.watches.values()]
        self.assertIn(1, tiers)
        self.assertTrue(any(t > 1 for t in tiers))
        cap = self.eng.capacity()
        self.assertEqual(sum(cap["tiers"].values()), len(self.eng.watches))

    def test_customers_pick_slightly_different_niches(self):
        pkg = package()
        base = pkg["niches"][0]
        pkg["niches"] = [{**base, "ticker": f"t{i}", "name": f"N{i}", "score": 40.0} for i in range(30)]
        picks = []
        for inst in ("kunde-a", "kunde-b"):
            self.store.put("install_id", inst)
            self.eng.set_package(pkg, "datei")
            picks.append({w.key for w in self.eng.watches.values()})
        self.assertEqual(len(picks[0]), 5)
        self.assertNotEqual(picks[0], picks[1])


class StoreTest(unittest.TestCase):
    def test_settings_hits_portfolio_stats(self):
        with tempfile.TemporaryDirectory() as d:
            st = SniperStore(Path(d) / "s.db")
            self.assertTrue(st.get("install_id"))
            st.save_settings({"alerts": {"telegram": {"chat": "1"}}})
            self.assertEqual(st.settings()["alerts"]["telegram"]["chat"], "1")
            self.assertIn("discord", st.settings()["alerts"])            # tiefes Zusammenführen
            h = {"id": 1, "found": 100.0, "watch": "n:x", "watch_name": "X", "title": "T", "brand": "B",
                 "price": 10.0, "fee": 1.2, "size": "", "cond": "", "url": "u", "photo": "", "business": 0,
                 "fav": 0, "age": 30.0, "latency": 30.0, "est": {"value": 30}, "profit": 9.0, "score": 5.0,
                 "action": "kaufen", "baseline": 0, "alerted": 0, "state": "neu"}
            self.assertTrue(st.add_hit(h))
            self.assertFalse(st.add_hit(h))                              # schon da
            st.update_hit(1, state="gesehen", checked={"status": "verfügbar"})
            got = st.hits()[0]
            self.assertEqual((got["state"], got["checked"]["status"], got["est"]["value"]), ("gesehen", "verfügbar", 30))
            pid = st.add_bought({"item_id": 1, "title": "T", "url": "u", "photo": "", "bought": 100.0,
                                 "buy_price": 10.0, "costs": 6.2, "value": 30.0, "list_price": 35.0,
                                 "state": "gekauft", "note": ""})
            st.update_bought(pid, state="verkauft", sold_price=33.0, sold=200.0)
            self.assertEqual(st.portfolio()[0]["sold_price"], 33.0)
            st.count(3600 * 5 + 10, polls=2, hits=1)
            st.count(3600 * 5 + 20, polls=1)
            self.assertEqual(st.stats(3600 * 6, 24)[0]["polls"], 3)
            st.close()


# ---------- Alarme ----------
class FakeResp:
    def __init__(self, body=b"{}", headers=None, status=200):
        self.body, self.status = body, status
        self.headers = headers or {}

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class AlertTest(unittest.TestCase):
    HIT = {"title": "Nike Dunk Low", "price": 30.0, "url": "https://www.vinted.de/items/1", "size": "43",
           "cond": "Sehr gut", "age": 70, "photo": "https://images1.vinted.net/x.jpeg",
           "est": {"action": "kaufen", "profit": 20.5, "value": 66, "buy_total": 36.7, "conf": 0.6, "max_buy": 49.8,
                   "name": "Nike Dunk Low", "sell_days": 1.5, "list_price": 75, "flags": ["Modell genauer prüfen"]}}

    def setUp(self):
        self.reqs = []
        self.fail_photo = False

        def urlopen(req, timeout=None):
            url = req.full_url
            body = json.loads(req.data.decode()) if req.data else None
            self.reqs.append((url, body))
            if self.fail_photo and url.endswith("/sendPhoto"):
                raise urllib.error.HTTPError(url, 400, "bad", {}, io.BytesIO(b'{"description":"wrong file"}'))
            if url.endswith("/getUpdates"):
                return FakeResp(json.dumps({"result": [{"message": {"chat": {"id": 4711, "first_name": "Lenni"}}}]}).encode())
            return FakeResp()
        self.cfg = {"telegram": {"on": True, "token": "123:abc", "chat": "4711"},
                    "discord": {"on": True, "url": "https://discord.com/api/webhooks/1/x"},
                    "ntfy": {"on": True, "server": "https://ntfy.sh", "topic": "sniper-test"}}
        self.n = Notifier(lambda: self.cfg, urlopen=urlopen)

    def test_summary(self):
        m = summary(self.HIT)
        self.assertIn("+20,50 € Gewinn", m["head"])
        self.assertTrue(any("Kaufen bis 49,80 €" in x for x in m["lines"]))
        self.assertTrue(any("vor ~70 s" in x for x in m["lines"]))
        off = summary({**self.HIT, "est": {**self.HIT["est"], "action": "angebot", "offer": 25.0, "offer_profit": 8}})
        self.assertIn("Angebot 25 €", off["head"])
        self.assertTrue(any("−17 %" in x for x in off["lines"]))

    def test_all_channels(self):
        res = self.n.deliver(self.HIT)
        self.assertEqual(res, {"telegram": None, "discord": None, "ntfy": None})
        urls = [u for u, _ in self.reqs]
        self.assertTrue(urls[0].endswith("/bot123:abc/sendPhoto"))
        tg = self.reqs[0][1]
        self.assertEqual(tg["chat_id"], "4711")
        self.assertEqual(tg["reply_markup"]["inline_keyboard"][0][0]["url"], self.HIT["url"])
        dc = next(b for u, b in self.reqs if "discord" in u)
        self.assertEqual(dc["embeds"][0]["url"], self.HIT["url"])
        nt = next(b for u, b in self.reqs if "ntfy" in u)
        self.assertEqual((nt["topic"], nt["click"], nt["attach"]), ("sniper-test", self.HIT["url"], self.HIT["photo"]))

    def test_telegram_falls_back_to_text_and_finds_chat(self):
        self.fail_photo = True
        self.assertIsNone(self.n.deliver(self.HIT, ["telegram"])["telegram"])
        self.assertTrue(self.reqs[-1][0].endswith("/sendMessage"))
        self.assertEqual(self.n.telegram_chat("123:abc"), {"chat": "4711", "name": "Lenni"})

    def test_test_needs_settings(self):
        self.cfg["ntfy"]["topic"] = ""
        with self.assertRaises(ValueError):
            self.n.test("ntfy")


# ---------- Datenpaket: Server und Abruf ----------
class PaketTest(unittest.TestCase):
    def test_encode_decode_and_format_check(self):
        body, etag = encode(package())
        self.assertEqual(body[:2], b"\x1f\x8b")
        self.assertEqual(len(etag), 16)
        self.assertEqual(decode(body)["format"], package()["format"])
        with self.assertRaises(ValueError):
            decode(gzip.compress(b'{"format": 999}'))

    def test_package_contents(self):
        pkg = package()
        names = {t["name"] for t in pkg["tickers"]}
        self.assertIn("Nike Dunk Low", names)
        self.assertEqual(pkg["brands"]["nike"]["id"], 53)
        self.assertIn("sneaker", pkg["families"])
        # nichts Persönliches: keine Verkäufer, keine Inserats-Links im Paket
        raw = json.dumps(pkg)
        self.assertNotIn("/items/", raw)
        self.assertNotIn("user", raw.lower().replace("user_", ""))


class PaketServerTest(ServerBase):
    def setUp(self):
        super().setUp()
        self.pkg = package()
        self.app.paket = PaketCache(lambda: self.pkg)
        self.app.konten.add("chef", "geheim123", "admin")
        self.app.konten.add("kunde", "geheim123", "kunde")
        self.tmpq = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpq.cleanup)
        self.store = SniperStore(Path(self.tmpq.name) / "s.db")
        self.q = PaketQuelle(self.store, Path(self.tmpq.name) / "paket.json.gz")

    def test_needs_login_and_builds_first(self):
        self.assertEqual(self.req("/api/v4/paket")[0], 401)
        c = self.login("kunde")
        code, _, body = self.req("/api/v4/paket", cookie=c)
        self.assertEqual(code, 503)                                       # wird gerade gebaut
        self.assertIn("retry", json.loads(body))
        self.app.paket.rebuild()
        code, h, body = self.req("/api/v4/paket", cookie=c)
        self.assertEqual(code, 200)
        self.assertEqual(decode(body)["format"], self.pkg["format"])
        code, _, _ = self.req("/api/v4/paket", cookie=c, headers={"If-None-Match": h["ETag"]})
        self.assertEqual(code, 304)
        code, h, body = self.req("/api/v4/paket?datei=1", cookie=c)             # zum Speichern als Datei
        self.assertEqual(code, 200)
        self.assertIn("attachment", h["Content-Disposition"])
        self.assertEqual(body[:2], b"\x1f\x8b")

    def test_client_login_download_etag_and_relogin(self):
        self.app.paket.rebuild()
        base = f"http://127.0.0.1:{self.port}"
        self.q.login(base, "kunde", "geheim123")
        s = self.store.settings()["paket"]
        self.assertTrue(s["token"])
        pkg = self.q.from_server()
        self.assertEqual(pkg["brands"]["nike"]["id"], 53)
        self.assertTrue((Path(self.tmpq.name) / "paket.json.gz").exists())
        self.assertIsNone(self.q.from_server())                         # unverändert: 304
        self.store.save_settings({"paket": {"token": "abgelaufen"}})
        self.assertIsNotNone(self.q.from_server(force=True))            # meldet sich selbst neu an
        self.assertNotEqual(self.store.settings()["paket"]["token"], "abgelaufen")
        self.assertIsNotNone(self.q.cached())

    def test_wrong_password(self):
        with self.assertRaises(PaketError) as e:
            self.q.login(f"http://127.0.0.1:{self.port}", "kunde", "falsch!!!")
        self.assertIn("Name oder Passwort", str(e.exception))

    def test_bad_file(self):
        with self.assertRaises(PaketError):
            self.q.from_bytes(b"kein paket")


# ---------- lokale Oberfläche ----------
class WebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = W.Sniper(Path(self.tmp.name) / "s.db", client=FakeClient(), start=False)
        self.app.engine.set_package(package(), "datei")
        W.Handler.app = self.app
        from http.server import ThreadingHTTPServer
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), W.Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def req(self, path, body=None, headers=None, raw=None):
        h = {"Content-Type": "application/json", **(headers or {})}
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=h,
                                   method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read() or b"{}") if "json" in resp.headers["Content-Type"] else resp.read()
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_page_and_status(self):
        code, page = self.req("/")
        self.assertEqual(code, 200)
        self.assertIn(b"Vinted Sniper", page)
        code, st = self.req("/api/s/status")
        self.assertEqual(st["package"]["tickers"], len(package()["tickers"]))

    def test_only_local_and_same_origin(self):
        self.assertEqual(self.req("/api/s/status", headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self.req("/api/s/pause", {"paused": True}, headers={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.req("/api/s/pause", {"paused": True}, headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.req("/api/s/pause", {"paused": True},
                                  headers={"Origin": f"http://127.0.0.1:{self.port}"})[0], 200)
        self.assertTrue(self.app.engine.paused)

    def test_secrets_never_come_back(self):
        code, r = self.req("/api/s/settings", {"alerts": {"telegram": {"on": True, "token": "123:geheim", "chat": "5"},
                                                         "discord": {"on": True, "url": "https://discord.com/api/webhooks/9/z"}}})
        self.assertEqual(code, 200)
        raw = json.dumps(r)
        self.assertNotIn("123:geheim", raw)
        self.assertNotIn("webhooks/9", raw)
        self.assertTrue(r["settings"]["alerts"]["telegram"]["has_token"])
        # leeres Feld = unverändert
        self.req("/api/s/settings", {"alerts": {"telegram": {"on": True, "chat": "6"}}})
        self.assertEqual(self.app.store.settings()["alerts"]["telegram"]["token"], "123:geheim")
        self.assertEqual(self.app.store.settings()["alerts"]["telegram"]["chat"], "6")
        self.assertEqual(self.req("/api/s/settings", {"domain": "co.uk"})[0], 400)   # nur Euro-Länder

    def test_watch_hit_portfolio_and_tools(self):
        code, r = self.req("/api/s/watch", {"text": "dunk", "brands": ["Nike"], "fams": ["sneaker"], "sizes": ["43"]})
        self.assertEqual(code, 200)
        self.assertEqual(self.req("/api/s/watch", {"name": "leer"})[0], 400)
        code, ws = self.req("/api/s/watches")
        self.assertTrue(any(w["kind"] == "eigene" for w in ws["active"]))
        eng = self.app.engine
        w = next(w for w in eng.watches.values() if w.kind == "eigene")
        eng.handle(w, [], time.time())
        eng.handle(w, [item(4242, price=30.0)], time.time() + 125)
        code, hs = self.req("/api/s/hits?since=0")
        self.assertEqual([h["id"] for h in hs["hits"]], [4242])
        self.assertEqual(self.req("/api/s/hit", {"id": 4242, "action": "gekauft", "price": 28})[0], 200)
        code, pf = self.req("/api/s/portfolio")
        self.assertEqual(pf["rows"][0]["buy_price"], 28)
        pid = pf["rows"][0]["id"]
        self.req("/api/s/portfolio", {"id": pid, "state": "verkauft", "sold_price": "70"})
        code, pf = self.req("/api/s/portfolio")
        self.assertEqual(pf["sum"]["n_sold"], 1)
        self.assertGreater(pf["sum"]["realized"], 30)
        code, lk = self.req("/api/s/lookup?q=dunk%20low")
        self.assertEqual(lk["results"][0]["name"], "Nike Dunk Low")
        code, ev = self.req("/api/s/bewerten", {"title": "Nike Dunk Low Panda 42", "brand": "Nike", "price": 30})
        self.assertTrue(ev["ok"])
        self.assertEqual(ev["est"]["action"], "kaufen")
        code, br = self.req("/api/s/brands?q=nik")
        self.assertEqual(br["brands"][0]["id"], 53)
        code, st = self.req("/api/s/stats")
        self.assertIn("latency", st)

    def test_package_file_upload(self):
        body, _ = encode(package())
        code, r = self.req("/api/s/paket/datei", raw=body, headers={"Content-Type": "application/gzip"})
        self.assertEqual(code, 200)
        self.assertTrue(r["package"]["generated"])
        self.assertEqual(self.req("/api/s/paket/datei", raw=b"kaputt")[0], 400)


if __name__ == "__main__":
    unittest.main()
