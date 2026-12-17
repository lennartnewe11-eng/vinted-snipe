import os
import random
import sqlite3
import tempfile
import time
import threading
import unittest

from vinted_snipe.market import MarketEngine, build_segments
from vinted_snipe.mstore import MarketStore
import json

from vinted_snipe.scraper import ItemDetails, Listing, parse_item_html
from vinted_snipe.insights import overview
from vinted_snipe.valuation import (MarketIndex, assess, brand_key, offer_discount, paid_price, plausibility,
                                    title_tokens)

CATS = [
    {"id": 5, "title": "Herren", "path": "Herren", "depth": 0, "parent": None},
    {"id": 1231, "title": "Schuhe", "path": "Herren › Schuhe", "depth": 1, "parent": 5},
    {"id": 1242, "title": "Sneaker", "path": "Herren › Schuhe › Sneaker", "depth": 2, "parent": 1231},
    {"id": 2050, "title": "Kleidung", "path": "Herren › Kleidung", "depth": 1, "parent": 5},
    {"id": 85, "title": "Unterwäsche & Socken", "path": "Herren › Kleidung › Unterwäsche & Socken", "depth": 2,
     "parent": 2050},
    {"id": 2994, "title": "Elektronik", "path": "Elektronik", "depth": 0, "parent": None},
    {"id": 3002, "title": "Videospiele & Konsolen", "path": "Elektronik › Videospiele & Konsolen", "depth": 1,
     "parent": 2994},
    {"id": 1193, "title": "Kinder", "path": "Kinder", "depth": 0, "parent": None},
    {"id": 1195, "title": "Mädchen", "path": "Kinder › Mädchen", "depth": 1, "parent": 1193},
]


def L(i, price, title="Nike Dunk Low Panda", brand="Nike", cond="Sehr gut"):
    return Listing(i, title, f"https://www.vinted.de/items/{i}", price, price + 0.7 + 0.05 * price, "EUR", brand,
                   "42", cond, 0, False, False, "")


def asks(n, brand, cat, title, price, cond="Sehr gut"):
    return [(brand_key(brand), cat, cond, title, price + (i % 5)) for i in range(n)]


class ValuationTest(unittest.TestCase):
    def index(self, sales=()):
        rows = (asks(30, "Nike", 1242, "Nike Dunk Low Panda", 90) + asks(30, "Nike", 1242, "Nike Air Force 1", 50)
                + asks(30, "Nike", 1242, "Nike Revolution Laufschuh", 25) + asks(20, "", 1242, "Sneaker weiß", 15))
        idx = MarketIndex({1242: "Herren › Schuhe"})
        return idx.build(rows, list(sales), [], time.time())

    def test_model_word_sets_the_price(self):
        idx = self.index()
        v = idx.value("Nike Dunk Low Retro", "Nike", 1242, "Sehr gut")
        self.assertEqual(v.method, "ähnlich")
        self.assertTrue(all("Dunk" in c["t"] for c in v.comps))
        self.assertGreater(v.value, 60)
        v2 = idx.value("Nike Revolution 5", "Nike", 1242, "Gut")
        self.assertLess(v2.value, 30)

    def test_profit_after_fees_and_shipping(self):
        idx = self.index()
        a = assess({"title": "Nike Dunk Low Panda 43", "brand": "Nike", "cat": 1242, "cond": "Sehr gut",
                    "price": 40.0, "fee": 2.7}, idx, ship_in=4.5)
        self.assertGreater(a["profit"], 20)
        self.assertAlmostEqual(a["buy"], 47.2)
        dear = assess({"title": "Nike Dunk Low Panda", "brand": "Nike", "cat": 1242, "cond": "Sehr gut",
                       "price": 95.0, "fee": 5.45}, idx)
        self.assertLess(dear["profit"], 0)
        self.assertLess(dear["score"], 0)

    def test_sales_beat_asking_prices(self):
        sales = [{"brand_key": "nike", "cat": 1242, "cond": "Sehr gut", "title": "Nike Dunk Low", "price": 70.0,
                  "hours": 3} for _ in range(6)]
        v = self.index(sales).value("Nike Dunk Low", "Nike", 1242, "Sehr gut")
        self.assertEqual(v.source, "verkauft")
        self.assertEqual(v.n_sold, 6)
        self.assertLess(v.value, 76)            # Verkäufe ziehen unter die Angebotspreise (90 € × 0,85)
        self.assertEqual(v.p_fast, 1.0)

    def test_suspicious_and_defect_items_are_damped(self):
        idx = self.index()
        cheap = assess({"title": "Nike Dunk Low Panda", "brand": "Nike", "cat": 1242, "cond": "Sehr gut",
                        "price": 15.0, "fee": 1.45}, idx)
        self.assertIn("Fälschungsrisiko", cheap["basis"]["flags"])
        broken = assess({"title": "Nike Dunk Low defekt", "brand": "Nike", "cat": 1242, "cond": "Gut",
                         "price": 40.0, "fee": 2.7}, idx)
        self.assertIn("defekt/Fake-Hinweis im Titel", broken["basis"]["flags"])
        ok = assess({"title": "Nike Dunk Low Panda", "brand": "Nike", "cat": 1242, "cond": "Gut",
                     "price": 40.0, "fee": 2.7}, idx)
        self.assertLess(broken["score"], ok["score"] * 0.2)

    def test_generic_brand_is_less_certain(self):
        idx = self.index()
        v = idx.value("Sneaker weiß 42", "Keine Marke", 1242, "Sehr gut")
        self.assertIn("ohne Marke", v.flags)
        self.assertLess(v.conf, 0.5)
        self.assertEqual(title_tokens("Pull Ralph Lauren taille M noir", "Ralph Lauren"), ["pull"])
        self.assertIn("playstation4", title_tokens("Sony PlayStation 4 slim 500 GB", "PlayStation"))
        self.assertIn("max90", title_tokens("Nike Air Max 90", "Nike"))


class AccessoryTest(unittest.TestCase):
    def test_accessory_is_not_valued_like_the_device(self):
        rows = asks(30, "Apple", 3004, "Apple Watch Series 6 44mm", 120)
        idx = MarketIndex({3004: "Elektronik › Wearables"}).build(rows, [], [], time.time())
        band = assess({"title": "Sportarmband für Apple Watch", "brand": "Apple", "cat": 3004, "cond": "Neu",
                       "price": 15.0, "fee": 1.45}, idx)
        watch = assess({"title": "Apple Watch Series 6 44mm", "brand": "Apple", "cat": 3004, "cond": "Gut",
                        "price": 70.0, "fee": 4.2}, idx)
        self.assertIn("Zubehör?", band["basis"]["flags"])
        self.assertLess(band["basis"]["conf"], watch["basis"]["conf"] * 0.5)


class FakeClient:
    def __init__(self):
        self.lists: dict[str, list[Listing]] = {}
        self.items: dict[int, ItemDetails] = {}
        self.requests = 0

    def fetch_page(self, q, page):
        self.requests += 1
        cat = q.extra_params["catalog[]"][0]
        return self.lists.get(cat, [])[(page - 1) * 96: page * 96], {}

    def fetch_item(self, url):
        self.requests += 1
        return self.items.get(int(url.rsplit("/", 1)[1]), ItemDetails())

    def login_active(self):
        return False


class EngineTest(unittest.TestCase):
    def engine(self):
        store = MarketStore(":memory:")
        fake = FakeClient()
        eng = MarketEngine(store, fake, categories=lambda d: CATS)
        eng.ensure_segments()
        return eng, fake, store

    def test_segments_cover_market_but_skip_kids_clothes_and_underwear(self):
        labels = {s.label for s in build_segments(CATS)}
        self.assertIn("Herren › Schuhe › Sneaker", labels)
        self.assertIn("Elektronik › Videospiele & Konsolen", labels)
        self.assertNotIn("Kinder › Mädchen", labels)
        self.assertNotIn("Herren › Kleidung › Unterwäsche & Socken", labels)

    def test_scan_value_detect_sale_and_rank(self):
        eng, fake, store = self.engine()
        seg = eng.segments["1242"]
        base = [L(1000 + i, 85 + i % 10) for i in range(40)] + [L(2000 + i, 48, "Nike Air Force 1") for i in range(40)]
        fake.lists["1242"] = base
        eng.poll_segment(seg)
        self.assertEqual(store.counts(time.time())["items"], 80)
        eng.rebuild_index()
        # neue Inserate: ein Schnäppchen und ein teures
        deal, dear = L(3001, 45, "Nike Dunk Low Panda 43"), L(3002, 120, "Nike Dunk Low Panda 44")
        fake.lists["1242"] = [deal, dear] + base
        seg.last_poll = 0
        eng.poll_segment(seg)
        res = eng.deals({"max_age_h": 24})
        ids = [d["id"] for d in res["items"]]
        self.assertEqual(ids[0], 3001)
        self.assertNotIn(3002, ids)                      # kein Gewinn
        top = res["items"][0]
        self.assertGreater(top["profit"], 15)
        self.assertEqual(top["basis"]["method"], "ähnlich")
        self.assertTrue(all("Dunk" in c["t"] for c in top["basis"]["comps"]))   # nur mit Dunks verglichen
        self.assertEqual(eng.verify[0], 3001)            # wird vor dem Anzeigen nachgeprüft
        # das Schnäppchen ist beim nächsten Abruf weg -> Nachprüfung -> verkauft
        fake.lists["1242"] = [L(3003, 60, "Nike Air Max 90")] + [dear] + base
        eng.poll_segment(seg)
        self.assertEqual(store.get(3001)["status"], "weg")
        fake.items[3001] = ItemDetails(sold=True, can_buy=False, closed=True, price=45.0,
                                       category_path=["Herren", "Schuhe", "Sneaker"])
        eng.verify = []
        eng.check_some()
        self.assertEqual(store.get(3001)["status"], "verkauft")
        sale = store.sales_since(0)[0]
        self.assertEqual((sale["price"], sale["fast"]), (45.0, 1))
        self.assertNotIn(3001, [d["id"] for d in eng.deals({"max_age_h": 24})["items"]])
        # Index lernt aus dem Verkauf
        eng.rebuild_index()
        self.assertEqual(eng.index.n_sales, 1)

    def test_title_shown_as_brand_counts_as_no_brand(self):
        eng, fake, store = self.engine()
        t = "Flauschige rote Hausschuhe Gr. 37"
        fake.lists["1242"] = [L(5, 12, t, t)]
        eng.poll_segment(eng.segments["1242"])
        self.assertEqual(store.get(5)["brand_key"], "")

    def test_scheduler_prefers_valuable_segments_and_respects_refresh(self):
        eng, fake, store = self.engine()
        now = time.time()
        a, b = eng.segments["1242"], eng.segments["3002"]
        for s in (a, b):
            s.polls, s.last_poll = 20, now - 600
        a.vpi, b.vpi = 0.5, 0.01
        self.assertGreater(a.expected_gain(now, 40), b.expected_gain(now, 40))
        a.last_poll = now - 30
        self.assertLess(a.expected_gain(now, 40), 0)    # Vinted hat noch nichts Neues

    def test_prune_keeps_sales(self):
        eng, fake, store = self.engine()
        old = time.time() - 10 * 86400
        store.upsert([{"id": 1, "title": "x", "brand": "Nike", "brand_key": "nike", "seg": "1242", "cat": 1242,
                       "size": "", "cond": "Gut", "price": 20.0, "fee": 1.7, "image": "", "favs": 0,
                       "business": 0}], old)
        store.record_check(store.get(1), ItemDetails(sold=True, can_buy=False, price=20.0), old + 3600)
        store.prune(time.time(), 7)
        self.assertIsNone(store.get(1))
        self.assertEqual(len(store.sales_since(0)), 1)
        self.assertEqual(store.query("SELECT status FROM history WHERE id=1")[0][0], "verkauft")   # Verlauf bleibt


class TrackingTest(unittest.TestCase):
    def engine(self):
        store = MarketStore(":memory:")
        fake = FakeClient()
        eng = MarketEngine(store, fake, categories=lambda d: CATS)
        eng.ensure_segments()
        return eng, fake, store

    def test_deep_sweep_sees_sales_after_page_one(self):
        eng, fake, store = self.engine()
        seg = eng.segments["1242"]
        base = [L(1000 + i, 30 + i % 9, f"Nike Air {i}") for i in range(250)]
        fake.lists["1242"] = base
        eng.poll_segment(seg)                        # Seite 1: die neuesten 96 sind bekannt
        eng.deep_sweep(seg)
        # 60 neue Inserate schieben alles nach unten; eins auf altem Platz 50 wird verkauft
        fake.lists["1242"] = [L(5000 + i, 40) for i in range(60)] + [x for x in base if x.id != 1050]
        eng.poll_segment(seg)
        self.assertEqual(store.get(1050)["status"], "aktiv")   # Seite 1 allein merkt es nicht
        self.assertEqual(eng.deep_sweep(seg), 1)
        self.assertEqual(store.get(1050)["status"], "weg")
        self.assertEqual(store.get(1080)["status"], "aktiv")
        # Nachprüfung als "weg" – zählt nicht in die Verkaufsquote der Stichprobe
        fake.items[1050] = ItemDetails(sold=True, can_buy=False, closed=True, price=35.0)
        eng.check_some()
        self.assertEqual(store.get(1050)["status"], "verkauft")
        self.assertEqual(store.query("SELECT reason FROM checks WHERE item_id=1050")[0][0], "weg")
        self.assertEqual(store.checks_since(0), [])
        self.assertGreater(seg.deep_interval(), 0)

    def test_purchase_in_progress_is_checked_again(self):
        eng, fake, store = self.engine()
        now = time.time()
        fake.lists["1242"] = [L(7, 50)]
        eng.poll_segment(fake and eng.segments["1242"])
        st = store.record_check(store.get(7), ItemDetails(closed=True, can_buy=False), now, reason="weg")
        self.assertEqual(st, "unklar")
        self.assertEqual(store.query("SELECT COUNT(*) FROM checks")[0][0], 0)
        self.assertFalse(store.has_due(now + 3600))
        self.assertTrue(store.has_due(now + 4 * 3600))          # in 3 Std. erneut
        st = store.record_check(store.get(7), ItemDetails(sold=True, can_buy=False, closed=True), now + 4 * 3600)
        self.assertEqual(st, "verkauft")
        st = store.record_check(store.get(7), ItemDetails(reserved=True, can_buy=False), now + 5 * 3600)
        self.assertEqual(st, "aktiv")                            # reserviert: später nochmal

    def test_backup_and_export_keep_links_and_data(self):
        eng, fake, store = self.engine()
        fake.lists["1242"] = [L(9, 20)]
        eng.poll_segment(eng.segments["1242"])
        store.record_check(store.get(9), ItemDetails(sold=True, can_buy=False, price=18.0), time.time())
        with tempfile.TemporaryDirectory() as d:
            eng.config["backup_dir"] = d
            eng.config["backup_keep"] = 2
            infos = [eng.backup(), store.backup(d, keep=2, now=time.time() + 120),
                     store.backup(d, keep=2, now=time.time() + 240)]
            files = sorted(os.listdir(d))
            self.assertEqual(len(files), 2)                      # nur die letzten 2 bleiben
            c = sqlite3.connect(infos[-1]["path"])
            self.assertEqual(c.execute("SELECT price FROM sales").fetchall(), [(18.0,)])
            self.assertEqual(c.execute("SELECT status FROM history").fetchall(), [("verkauft",)])
            c.close()
            full = store.backup(d, full=True)
            self.assertIn("komplett", full["path"])
        cols, rows = store.export_rows("sales")
        self.assertEqual(rows[0][0], 9)
        self.assertIn("verkaufspreis", cols)


class CheckMixTest(unittest.TestCase):
    """Nachprüfungen werden anteilig verteilt: Ein Rückstand (z. B. nach einer Pause) verdrängt nicht
    die übrigen Arten, frisch verschwundene kommen vor alten, und die Erkennungszeit wird gespeichert."""

    def setUp(self):
        self.store = MarketStore(":memory:")
        self.fake = FakeClient()
        self.eng = MarketEngine(self.store, self.fake, categories=lambda d: CATS)
        self.eng.ensure_segments()
        self.now = time.time()

    def add(self, ids, first_seen, value=None):
        self.store.upsert([{"id": i, "title": "Nike Shirt", "brand": "Nike", "brand_key": "nike", "seg": "1242",
                            "cat": 1242, "size": "", "cond": "Sehr gut", "price": 30, "fee": 2, "image": "",
                            "favs": 0, "business": 0} for i in ids], first_seen)
        if value is not None:
            self.store._db.execute(f"UPDATE items SET value=? WHERE id IN ({','.join('?' * len(ids))})",
                                   (value, *ids))

    def test_backlog_does_not_starve_other_kinds(self):
        now = self.now
        self.add(range(100, 400), now - 30 * 3600)                       # großer Panel-Rückstand
        self.store.set_panel_sample([(i, now - 20 * 3600) for i in range(100, 400)])
        self.add(range(1000, 1300), now - 30 * 3600, value=80)           # viele alte Verschwundene
        self.store.mark_gone(list(range(1000, 1300)), now - 20 * 3600)
        self.add(range(2000, 2020), now - 2 * 3600)                      # frisch verschwundene
        self.store.mark_gone(list(range(2000, 2020)), now - 600)
        self.add(range(3000, 3100), now - 8 * 3600)                      # gewöhnliche Stichprobe, fällig
        self.store.schedule_check(list(range(3000, 3100)), now - 60)
        self.assertTrue(self.eng.panel_on())
        for _ in range(100):
            self.eng.check_some()
        reasons = {r[0]: r[1] for r in self.store.query("SELECT reason, COUNT(*) FROM checks GROUP BY 1")}
        self.assertAlmostEqual(reasons.get("panel", 0), 50, delta=2)
        self.assertAlmostEqual(reasons.get("weg", 0), 35, delta=2)
        self.assertAlmostEqual(reasons.get("stichprobe", 0), 15, delta=2)
        # die frisch verschwundenen zuerst, obwohl die alten mehr wert sind
        fresh = self.store.query("SELECT COUNT(*) FROM items WHERE id BETWEEN 2000 AND 2019 AND checked_at IS NOT NULL")
        self.assertEqual(fresh[0][0], 20)

    def test_empty_kind_gives_its_share_to_others(self):
        now = self.now
        self.add(range(1000, 1050), now - 5 * 3600)
        self.store.mark_gone(list(range(1000, 1050)), now - 300)
        for _ in range(30):
            self.eng.check_some()
        self.assertEqual(self.store.query("SELECT COUNT(*) FROM checks WHERE reason='weg'")[0][0], 30)

    def test_detection_time_is_stored_and_listed(self):
        now = self.now
        self.add([77], now - 40 * 3600)
        self.store.mark_gone([77], now - 30 * 3600)                     # vor einer Pause verschwunden
        self.fake.items[77] = ItemDetails(sold=True, can_buy=False, price=25.0)
        self.eng.check_some()
        ts, found = self.store.query("SELECT ts, found FROM sales WHERE id=77")[0]
        self.assertLess(ts, now - 10 * 3600)                            # geschätzter Verkauf liegt zurück …
        self.assertGreaterEqual(found, now)                             # … erkannt wurde er jetzt
        m = overview(self.store, self.eng.segments, now=time.time())
        self.assertEqual(m["recent_sales"][0]["id"], 77)
        self.assertEqual(m["tracking"]["hour"]["found"], 1)
        self.assertEqual(m["tracking"]["hour"]["checks"], 1)

    def test_deal_verification_takes_at_most_four_in_ten(self):
        now = self.now
        self.add(range(1000, 1050), now - 5 * 3600)
        self.store.mark_gone(list(range(1000, 1050)), now - 300)
        self.add(range(5000, 5030), now - 600)
        for _ in range(3):
            self.eng.verify = list(range(5000 + _ * 10, 5010 + _ * 10))
            for _ in range(10):
                self.eng.check_some()
        n = {r[0]: r[1] for r in self.store.query("SELECT reason, COUNT(*) FROM checks GROUP BY 1")}
        self.assertLessEqual(n.get("vorab", 0), 12)
        self.assertGreaterEqual(n.get("weg", 0), 18)

    def test_old_database_gets_found_column(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "m.db")
            c = sqlite3.connect(path)
            c.execute("CREATE TABLE sales (id INTEGER PRIMARY KEY, ts REAL NOT NULL, title TEXT, brand TEXT, "
                      "brand_key TEXT, cat INTEGER, cat_path TEXT, size TEXT, cond TEXT, price REAL NOT NULL, "
                      "list_price REAL, hours REAL, fast INTEGER DEFAULT 0)")
            c.execute("INSERT INTO sales VALUES (5, 1.0, 't', 'b', 'b', 1, '', '', '', 9, 9, 1, 0)")
            c.commit()
            c.close()
            st = MarketStore(path)
            self.assertEqual(st.query("SELECT id, found FROM sales")[0][:], (5, None))


class SimilarityTest(unittest.TestCase):
    """Konsole, Controller und Hülle derselben Marke dürfen sich nicht gegenseitig bewerten."""

    def index(self):
        rows = []
        for i in range(25):
            rows.append((100 + i, "playstation", 3026, "Sehr gut", f"PlayStation 4 Slim 500GB Konsole {i % 3}", 140 + i % 7, 0))
            rows.append((200 + i, "playstation", 3026, "Sehr gut", f"Controller DualShock 4 PS4 schwarz", 25 + i % 5, i % 3 == 0))
            rows.append((300 + i, "playstation", 3026, "Sehr gut", f"PlayStation 2 Konsole mit Spielen", 55 + i % 9, 0))
        return MarketIndex({3026: "Elektronik › Videospiele & Konsolen"}).build(rows, [], [], time.time())

    def test_products_are_valued_by_similar_titles(self):
        idx = self.index()
        ps4 = idx.value("Sony PlayStation 4 slim 1TB", "PlayStation", 3026, "Gut")
        ctrl = idx.value("PS4 Controller DualShock 4 Original", "PlayStation", 3026, "Gut")
        ps2 = idx.value("Playstation 2 slim Konsole", "PlayStation", 3026, "Gut")
        self.assertEqual((ps4.method, ctrl.method, ps2.method), ("ähnlich",) * 3)
        self.assertGreater(ps4.median, 110)
        self.assertLess(ctrl.median, 40)
        self.assertTrue(40 < ps2.median < 70)
        self.assertGreater(ctrl.n_gone, 0)            # schnell verschwundene zählen als Nachfrage

    def test_own_listing_and_relistings_do_not_count(self):
        idx = self.index()
        v = idx.value("Controller DualShock 4 PS4 schwarz", "PlayStation", 3026, "Sehr gut", exclude_id=200)
        self.assertNotIn(200, [idx.d_id[d] for d, _, _ in idx._neighbours(
            "playstation", 3026, title_tokens("Controller DualShock 4 PS4 schwarz", "PlayStation"), "sehr gut", exclude=200)])
        self.assertLessEqual(v.n, 5)                  # 25 gleiche Titel mit 5 Preisen = 5 Vergleiche

    def test_unknown_product_gets_no_confident_value(self):
        idx = self.index()
        v = idx.value("Lenkrad Thrustmaster T150", "PlayStation", 3026, "Gut")
        self.assertNotEqual(v.method, "ähnlich")

    def test_far_below_comparables_is_less_plausible(self):
        self.assertEqual(plausibility(60, 100), 1.0)
        self.assertLess(plausibility(25, 100), 0.5)
        self.assertLess(plausibility(10, 100), plausibility(25, 100))


class ImageTest(unittest.TestCase):
    def test_photo_from_item_page(self):
        payload = json.dumps({"photos": [{"is_main": True, "thumbnails": [
            {"type": "thumb70x100", "url": "https://images1.vinted.net/t/01_ab/70x100/x.webp?s=1"},
            {"type": "thumb310x430", "url": "https://images1.vinted.net/t/01_ab/310x430/x.webp?s=2"}]}]},
                             separators=(",", ":"))      # wie bei Vinted: ohne Leerzeichen
        html = f"<script>self.__next_f.push([1,{json.dumps(payload)}])</script>"
        self.assertEqual(parse_item_html(html).photo, "https://images1.vinted.net/t/01_ab/310x430/x.webp?s=2")

    def test_images_are_kept_for_deals_and_filled_on_check(self):
        store = MarketStore(":memory:")
        now = time.time()
        rows = [{"id": i, "title": "x", "brand": "Nike", "brand_key": "nike", "seg": "1242", "cat": 1242, "size": "",
                 "cond": "Gut", "price": 20.0, "fee": 1.7, "image": f"img{i}" if i else None, "favs": 0, "business": 0}
                for i in range(3)]
        store.upsert(rows, now - 20 * 3600)
        store.set_scores([(40, 15, 3, "{}", now, 1), (10, -12, -1, "{}", now, 2)])
        store.prune(now, 3)
        self.assertEqual(store.get(1)["image"], "img1")          # Deal: Bild bleibt
        self.assertIsNone(store.get(2)["image"])                 # kein Gewinn, älter als 12 Std.: Platz sparen
        store.record_check(store.get(0), ItemDetails(photo="https://images1.vinted.net/p.webp"), now)
        self.assertEqual(store.get(0)["image"], "https://images1.vinted.net/p.webp")


if __name__ == "__main__":
    unittest.main()


class OfferTest(unittest.TestCase):
    """Preisvorschläge: verkaufte Artikel gehen oft unter dem zuletzt angezeigten Preis weg."""

    def engine(self):
        store = MarketStore(":memory:")
        fake = FakeClient()
        eng = MarketEngine(store, fake, categories=lambda d: CATS)
        eng.ensure_segments()
        return eng, fake, store

    def test_discount_follows_the_study_by_price(self):
        self.assertAlmostEqual(offer_discount(5), 0.537 * 0.222)        # unter 10 €
        self.assertAlmostEqual(offer_discount(15), 0.753 * 0.200)       # 10–20 €
        self.assertAlmostEqual(offer_discount(300), 0.841 * 0.136)      # ab 60 €
        lo, hi = sorted((offer_discount(5), offer_discount(15)))
        self.assertTrue(lo < offer_discount(10) < hi)                   # gleitend zwischen den Stufen
        for p in (1, 9.99, 10, 20, 35, 60, 80, 500):
            self.assertTrue(0.11 <= offer_discount(p) <= 0.16, p)

    def test_fixed_or_no_discount(self):
        self.assertEqual(offer_discount(50, 10), 0.10)
        self.assertEqual(offer_discount(50, "15"), 0.15)
        self.assertEqual(offer_discount(50, 0), 0.0)
        self.assertEqual(offer_discount(50, 90), 0.4)                   # Vinted erlaubt höchstens 40 % weniger
        self.assertEqual(offer_discount(50, "quatsch"), 0.0)
        self.assertEqual(paid_price(100, 10), 90.0)
        self.assertEqual(paid_price(100), round(100 * (1 - 0.841 * 0.136), 2))
        self.assertIsNone(paid_price(None))

    def test_sales_count_as_paid_in_valuation_stats_and_export(self):
        eng, fake, store = self.engine()
        fake.lists["1242"] = [L(100 + i, 100, f"Nike Dunk Low Panda {i}") for i in range(6)]
        eng.poll_segment(eng.segments["1242"])
        now = time.time()
        for i in range(6):
            store.record_check(store.get(100 + i), ItemDetails(sold=True, can_buy=False, closed=True, price=100.0), now)
        self.assertEqual({s["price"] for s in store.sales_since(0)}, {100.0})   # gespeichert: angezeigter Preis
        eng.rebuild_index()
        sold = {p for v in eng.index.sold.values() for p in v}
        self.assertEqual(sold, {paid_price(100)})                      # bewertet: geschätzt bezahlt
        # Einstellung ändern: Index wird neu aufgebaut, 0 = nichts abziehen
        eng.update_config({"offer_discount": "0"})
        self.assertEqual((eng.config["offer_discount"], eng.last_index), (0, 0.0))
        eng.rebuild_index()
        self.assertEqual({p for v in eng.index.sold.values() for p in v}, {100.0})
        eng.update_config({"offer_discount": "99"})
        self.assertEqual(eng.config["offer_discount"], 40)
        eng.update_config({"offer_discount": "auto"})
        self.assertEqual(eng.config["offer_discount"], "auto")
        # Markt-Übersicht: geschätzt bezahlt, angezeigter Preis bleibt sichtbar
        m = overview(store, eng.segments, time.time(), offer="auto")
        self.assertEqual(m["recent_sales"][0]["price"], 100.0)
        self.assertEqual(m["recent_sales"][0]["paid"], paid_price(100))
        self.assertEqual(m["brands"][0]["med_sold"], paid_price(100))
        self.assertEqual(m["offer"], "auto")
        # Export: beide Preise
        cols, rows = store.export_rows("sales", offer=10)
        self.assertEqual((rows[0][cols.index("verkaufspreis")], rows[0][cols.index("geschaetzt_bezahlt")]), (100.0, 90.0))
        cols, rows = store.export_rows("history", offer=10)
        self.assertTrue(all(r[cols.index("geschaetzt_bezahlt")] == 90.0 for r in rows if r[cols.index("status")] == "verkauft"))
        self.assertEqual(len(rows), 6)


SPLIT_CATS = CATS + [
    {"id": 3025, "title": "Konsolen", "path": "Elektronik › Videospiele & Konsolen › Konsolen", "depth": 2,
     "parent": 3002},
    {"id": 3026, "title": "Videospiele", "path": "Elektronik › Videospiele & Konsolen › Videospiele", "depth": 2,
     "parent": 3002},
    {"id": 3027, "title": "Zubehör", "path": "Elektronik › Videospiele & Konsolen › Zubehör", "depth": 2,
     "parent": 3002},
    {"id": 4000, "title": "Sport", "path": "Sport", "depth": 0, "parent": None},
    {"id": 4001, "title": "Fahrradfahren", "path": "Sport › Fahrradfahren", "depth": 1, "parent": 4000},
]


class FakeSearchClient(FakeClient):
    """Wie FakeClient, merkt sich aber jede Abfrage (für gezielte Abfragen)."""

    def __init__(self):
        super().__init__()
        self.queries = []

    def fetch_page(self, q, page):
        self.queries.append(q)
        return super().fetch_page(q, page)


class FinerScanTest(unittest.TestCase):
    def engine(self, store=None):
        store = store or MarketStore(":memory:")
        fake = FakeSearchClient()
        eng = MarketEngine(store, fake, categories=lambda d: SPLIT_CATS)
        eng.ensure_segments()
        return eng, fake, store

    def test_sport_is_scanned(self):
        self.assertIn("Sport › Fahrradfahren", {s.label for s in build_segments(SPLIT_CATS)})

    def test_busy_product_segment_splits_and_stays_split(self):
        eng, fake, store = self.engine()
        seg = eng.segments["3002"]
        seg.polls, seg.rate = 8, 12.0
        eng.segments["1242"].polls, eng.segments["1242"].rate = 8, 12.0   # Mode: erst ab 15/Min.
        done = eng.maybe_split()
        self.assertEqual(done, ["Elektronik › Videospiele & Konsolen"])
        self.assertNotIn("3002", eng.segments)
        self.assertEqual({"3025", "3026", "3027"} <= set(eng.segments), True)
        self.assertIn("1242", eng.segments)
        kid = eng.segments["3025"]
        self.assertEqual((kid.base, kid.rate), (3002, 4.0))
        # Bewertung vergleicht weiter im alten Bereich
        self.assertEqual(eng.base_of(3026), 3002)
        self.assertEqual(eng.base_of(1242), 1242)
        # bleibt nach einem Neustart aufgeteilt
        eng.save_state()
        eng2, _, _ = self.engine(store)
        self.assertIn("3025", eng2.segments)
        self.assertNotIn("3002", eng2.segments)

    def test_items_in_subcategory_are_valued_with_the_parent_data(self):
        eng, fake, store = self.engine()
        seg = eng.segments["3002"]
        seg.polls, seg.rate = 8, 12.0
        fake.lists["3002"] = [L(100 + i, 200 + i % 10, "PlayStation 5 Konsole", "PlayStation") for i in range(30)]
        eng.poll_segment(seg)
        eng.maybe_split()
        eng.rebuild_index()
        fake.lists["3025"] = [L(900, 120, "PlayStation 5 Konsole Disc", "PlayStation")]
        eng.poll_segment(eng.segments["3025"])
        item = store.get(900)
        self.assertEqual(item["cat"], 3025)                 # genaue Kategorie gespeichert
        self.assertIsNotNone(item["profit"])                # aber mit den 30 Vergleichsinseraten bewertet
        self.assertGreater(item["profit"], 30)

    def test_targeted_query_for_exchange_value(self):
        eng, fake, store = self.engine()
        t = {"id": "p:nike|sneaker|dunk+low", "kind": "produkt", "name": "Nike Dunk Low", "brand": "Nike",
             "brand_key": "nike", "family": "sneaker", "words": ["dunk", "low"], "cats": [1242]}
        q = eng.query_for(eng.ticker_segment(t))
        self.assertEqual((q.text, q.extra_params["catalog[]"]), ("Nike dunk low", ["1242"]))
        # Marken-ID aus einer Nachprüfung gelernt: dann per Markenfilter statt Suchwort
        store.upsert([{"id": 7, "title": "Nike Dunk Low", "brand": "Nike", "brand_key": "nike", "seg": "1242",
                       "cat": 1242, "size": "42", "cond": "Gut", "price": 50.0, "fee": 3.2, "image": "", "favs": 0,
                       "business": 0}], time.time())
        store.schedule_check([7], time.time() - 1)
        fake.items[7] = ItemDetails(brand_id="53")
        eng.check_some()
        self.assertEqual(eng.brand_ids.get("nike"), "53")
        s = eng.ticker_segment(t)
        q = eng.query_for(s)
        self.assertEqual((q.text, q.extra_params["brand_ids[]"]), ("dunk low", ["53"]))
        self.assertEqual(s.id, "t:p:nike|sneaker|dunk+low")
        # Abfragen landen mit der Kategorie des Werts in der Datenbank
        fake.lists["1242"] = [L(4000 + i, 60, "Nike Dunk Low Panda") for i in range(5)]
        eng.poll_segment(s)
        self.assertEqual(store.get(4000)["seg"], s.id)
        self.assertEqual(store.get(4000)["cat"], 1242)
        self.assertEqual(len(eng.ticker_done), 1)

    def test_watch_list_feeds_targeted_queries(self):
        eng, fake, store = self.engine()
        store.upsert_tickers([{"id": "e:abc", "kind": "eigen", "name": "Air Max 90", "brand": "Nike",
                               "brand_key": "nike", "family": "", "words": ["air", "max90"], "cats": [1242],
                               "pinned": 1}], time.time(), custom=True)
        eng.refresh_watch()
        self.assertEqual(list(eng.tq), ["t:e:abc"])
        self.assertEqual(eng.query_for(eng.tq["t:e:abc"]).text, "Nike air max 90")
        rows = eng.segment_table()
        self.assertTrue(any(r["kind"] == "wert" for r in rows))


def wait_idle(eng, timeout=5.0):
    t0 = time.time()
    while eng.inflight and time.time() - t0 < timeout:
        time.sleep(0.01)


class DealFeedTest(unittest.TestCase):
    """Deals-Seite: neue Deals oben, Deal-Runde für den Knopf, Schwerpunkt neue Inserate bei offener Seite."""

    def engine(self):
        store = MarketStore(":memory:")
        fake = FakeClient()
        eng = MarketEngine(store, fake, categories=lambda d: CATS)
        eng.ensure_segments()
        return eng, fake, store

    def seen_ago(self, store, item_id, seconds):
        with store.lock:
            store._db.execute("UPDATE items SET first_seen = ? WHERE id = ?", (time.time() - seconds, item_id))

    def test_fresh_deals_on_top_newest_first_and_never_twice(self):
        eng, fake, store = self.engine()
        seg = eng.segments["1242"]
        base = [L(1000 + i, 85 + i % 10) for i in range(40)] + [L(2000 + i, 48, "Nike Air Force 1") for i in range(40)]
        fake.lists["1242"] = base
        eng.poll_segment(seg)
        eng.rebuild_index()
        old, mid, new = L(3001, 45, "Nike Dunk Low Panda 43"), L(3002, 44, "Nike Dunk Low Panda 41"), \
            L(3003, 46, "Nike Dunk Low Panda 42")
        fake.lists["1242"] = [new, mid, old] + base
        seg.last_poll = 0
        eng.poll_segment(seg)
        self.seen_ago(store, 3001, 40 * 60)       # vor 40 Min. gefunden
        self.seen_ago(store, 3002, 5 * 60)
        self.seen_ago(store, 3003, 60)
        f = {"max_age_h": 24, "new_min": 15, "new_limit": 12, "since": time.time() - 120}
        res = eng.deals(f)
        self.assertEqual([d["id"] for d in res["fresh"]], [3003, 3002])     # neueste zuerst
        self.assertEqual((res["n_fresh"], res["n_since"]), (2, 1))
        ids = [d["id"] for d in res["items"]]
        self.assertIn(3001, ids)
        self.assertNotIn(3002, ids)                                           # nicht doppelt
        self.assertNotIn(3003, ids)
        # nur Platz für einen: der zweite neue landet unten bei allen Deals statt zu verschwinden
        res = eng.deals({**f, "new_limit": 1})
        self.assertEqual([d["id"] for d in res["fresh"]], [3003])
        self.assertEqual(res["n_fresh"], 2)
        self.assertIn(3002, [d["id"] for d in res["items"]])
        # ohne new_min wie bisher
        res = eng.deals({"max_age_h": 24})
        self.assertEqual(res["fresh"], [])
        self.assertTrue({3001, 3002, 3003} <= {d["id"] for d in res["items"]})

    def test_deal_round_polls_most_promising_due_areas_first(self):
        eng, fake, store = self.engine()
        now = time.time()
        a, b = eng.segments["1242"], eng.segments["3002"]
        fake.lists["1242"] = [L(4000 + i, 50) for i in range(5)]
        fake.lists["3002"] = [L(5000 + i, 50, "PlayStation 5", "Sony") for i in range(3)]
        a.last_poll, a.rate, a.vpi = now - 600, 10.0, 0.5
        b.last_poll, b.rate, b.vpi = now - 600, 10.0, 0.05
        r = eng.deal_round(n=1, now=now)
        self.assertEqual((r["active"], r["total"], r["done"]), (True, 1, 0))
        self.assertEqual(eng.round["ids"], ["1242"])                 # dort ist mehr Gewinn zu erwarten
        self.assertEqual(eng.deal_round(n=1, now=now)["total"], 1)   # zweiter Klick: dieselbe Runde
        self.assertTrue(eng._round_step(now, 30, 30))                 # Tempo ausgeschöpft: wartet …
        self.assertEqual(eng.round["sent"], [])
        self.assertTrue(eng._round_step(now, 0, 30))                  # … dann vor allem anderen
        wait_idle(eng)
        self.assertEqual((eng.round["done"], eng.round["new"]), (1, 5))
        self.assertFalse(eng._round_step(time.time(), 0, 30))         # fertig
        st = eng.round_status()
        self.assertFalse(st["active"])
        self.assertIsNotNone(st["ended"])
        # gleich noch einmal: 1242 wurde gerade abgefragt (Vinted hat dort noch nichts Neues)
        eng.deal_round(n=5)
        self.assertEqual(eng.round["ids"], ["3002"])
        eng._round_step(time.time(), 0, 30)
        wait_idle(eng)
        self.assertFalse(eng._round_step(time.time(), 0, 30))
        self.assertEqual(eng.round["new"], 3)
        # nichts fällig -> keine Runde
        r = eng.deal_round(n=5)
        self.assertEqual((r["active"], r["total"]), (False, 0))

    def test_deal_round_skips_left_out_areas_and_ends_after_time_limit(self):
        eng, fake, store = self.engine()
        now = time.time()
        for s in eng.segments.values():
            s.last_poll, s.rate, s.vpi = now - 600, 10.0, 0.3
        eng.update_config({"skip_segments": ["1242"]})
        eng.deal_round(n=5, now=now)
        self.assertEqual(eng.round["ids"], ["3002"])
        eng.round["started"] = now - 200                              # hängt: nach 90 s ist Schluss
        self.assertFalse(eng._round_step(now, 0, 30))
        self.assertFalse(eng.round_status()["active"])

    def test_open_deals_page_shifts_tempo_to_new_listings(self):
        eng, fake, store = self.engine()
        now = time.time()
        self.assertFalse(eng.focus(now))
        eng.watch(now)
        self.assertTrue(eng.focus(now + 60))
        self.assertFalse(eng.focus(now + 80))            # Seite zu: nach gut einer Minute wieder normal
        eng.update_config({"deal_focus": "false"})
        self.assertIs(eng.config["deal_focus"], False)
        self.assertFalse(eng.focus(now + 10))
        eng.update_config({"deal_focus": True})
        self.assertTrue(eng.focus(now + 10))
        p = eng.pulse()
        self.assertTrue(p["focus"])
        self.assertEqual(p["round"], {"active": False})
        # Nachprüfungen: normal 30 % von 30 Anfragen/Min. = 9, bei offener Deals-Seite die Hälfte
        calls = []
        eng._submit = lambda key, fn, *a, **kw: calls.append(key) or True
        eng.verify = [1]
        eng.watching_until = 0
        eng.checks_done = [time.time() - 5] * 6
        eng.budget_now = 30
        eng._tick()
        self.assertIn("check", calls)
        calls.clear()
        eng.watch()
        eng._tick()
        self.assertNotIn("check", calls)
        self.assertTrue(any(k.startswith("seg:") for k in calls))     # das Tempo geht an neue Inserate


class DealAreaTest(unittest.TestCase):
    """Ist auf der Deals-Seite ein Bereich gewählt, sucht der Scanner neue Deals vor allem dort."""

    def engine(self):
        store = MarketStore(":memory:")
        eng = MarketEngine(store, FakeClient(), categories=lambda d: CATS)
        eng.ensure_segments()
        now = time.time()
        for s in eng.segments.values():
            s.last_poll, s.rate, s.polls = now - 600, 10.0, 20
        eng.segments["1242"].vpi, eng.segments["3002"].vpi = 0.05, 0.5   # Elektronik wäre sonst zuerst dran
        return eng, now

    def test_round_only_in_selected_area(self):
        eng, now = self.engine()
        shoes = eng.segments["1242"].root
        self.assertEqual(shoes, "Herren › Schuhe")
        r = eng.deal_round(n=5, now=now, roots=[shoes])
        self.assertEqual(eng.round["ids"], ["1242"])
        self.assertEqual(r["roots"], [shoes])
        eng.round = {}
        eng.deal_round(n=5, now=now)                     # ohne Auswahl: alle, der ergiebigste zuerst
        self.assertEqual(eng.round["ids"], ["3002", "1242"])

    def test_open_page_with_area_polls_that_area_first(self):
        eng, now = self.engine()
        calls = []
        eng._submit = lambda key, fn, *a, **kw: calls.append(key) or True
        eng.budget_now = 30
        eng._tick()
        segs = [k for k in calls if k.startswith("seg:")]
        self.assertEqual(segs[0], "seg:3002")
        calls.clear()
        eng.watch(roots=["Herren › Schuhe"])
        self.assertEqual(eng.pulse()["focus_roots"], ["Herren › Schuhe"])
        eng._tick()
        segs = [k for k in calls if k.startswith("seg:")]
        self.assertEqual(segs[0], "seg:1242")              # gewählter Bereich zuerst …
        self.assertIn("seg:3002", segs)                    # … übriges Tempo wie sonst


class CoverageTest(unittest.TestCase):
    """Auch Kleidung, Taschen & Co. finden Vergleiche: andere Sprachen, dieselbe Marke im ganzen Bereich,
    kleine Marken gemeinsam – und der gelernte Verkaufspreis hängt nicht an zu billigen Blitzverkäufen."""
    ROOTS = {2051: "Herren › Kleidung", 2052: "Herren › Kleidung", 2053: "Herren › Kleidung"}

    @staticmethod
    def filler(brand, cat, start, n=30):
        """Andere Artikel derselben Gruppe – sonst ist jedes Wort „in fast allen Titeln“ und zählt nicht."""
        kinds = ["Mütze Wolle", "Gürtel Leder", "Schal kariert", "Socken Set", "Hemd Oxford", "Shorts Chino"]
        return [(start + i, brand, cat, "Sehr gut", f"{kinds[i % 6]} {i}", 15 + i % 7) for i in range(n)]

    def test_same_garment_in_other_languages_matches(self):
        self.assertEqual(title_tokens("Maglione Ralph Lauren", "Ralph Lauren", canon=True), ["pullover"])
        self.assertEqual(title_tokens("Pull Ralph Lauren taille M noir", "Ralph Lauren"), ["pull"])  # Börse wie bisher
        tommy = brand_key("Tommy Hilfiger")
        words = ["maglione lana", "pull laine", "trui wol", "jersey lana", "Pullover Wolle"]
        rows = [(i, tommy, 2051, "Sehr gut", f"{words[i % 5]} {i}", 40 + i % 6) for i in range(30)]
        idx = MarketIndex(self.ROOTS).build(rows + self.filler(tommy, 2051, 500, 60), [], [], time.time())
        v = idx.value("Tommy Hilfiger Pullover", "Tommy Hilfiger", 2051, "Gut")
        self.assertEqual(v.method, "ähnlich")
        self.assertGreater(v.n, 5)                      # nicht nur die deutschen Titel
        self.assertTrue(30 <= v.median <= 40)           # Angebote um 42 € × übliches Verhältnis zum Verkaufspreis

    def test_brand_compared_across_the_whole_area(self):
        rows = [(i, "carhartt", 2052, "Sehr gut", f"Carhartt Detroit Jacket {i}", 90 + i % 8) for i in range(20)]
        rows += [(100, "carhartt", 2051, "Sehr gut", "Carhartt Beanie", 20)] + self.filler("carhartt", 2052, 500)
        idx = MarketIndex(self.ROOTS).build(rows, [], [], time.time())
        v = idx.value("Carhartt Detroit Jacket braun", "Carhartt", 2051, "Gut")
        self.assertEqual((v.method, v.group), ("ähnlich", "br"))
        self.assertIn("Herren › Kleidung", v.level)
        self.assertGreater(v.median, 70)

    def test_small_brands_share_a_pool_but_big_brands_do_not(self):
        rows = [(i, f"marke{i}", 2053, "Sehr gut", f"Veste cuir moto {i}", 60 + i % 9) for i in range(24)]
        rows += [(200 + i, "zara", 2053, "Sehr gut", f"Zara T-Shirt basic {i}", 8 + i % 3) for i in range(15)]
        idx = MarketIndex(self.ROOTS).build(rows + self.filler("", 2053, 500, 60), [], [], time.time())
        small = idx.value("Lederjacke Veste cuir", "Kleinmarke", 2053, "Gut")
        self.assertEqual((small.method, small.group), ("ähnlich", "tail"))
        self.assertIn("mit anderen Marken verglichen", small.flags)
        self.assertGreater(small.median, 45)
        nobrand = idx.value("Veste cuir moto noire", "", 2053, "Gut")
        self.assertEqual((nobrand.method, nobrand.group), ("ähnlich", "tail"))  # ohne Marke: mit kleinen Marken
        # Zara ist hier eine große Marke: eine Zara-Lederjacke wird nicht mit fremden kleinen Marken bewertet
        zara = idx.value("Zara Veste cuir", "Zara", 2053, "Gut")
        self.assertNotEqual(zara.method, "ähnlich")
        # die Sammelgruppe zählt weniger als ein Vergleich innerhalb der Marke
        same = MarketIndex(self.ROOTS).build(
            [(i, "schott", 2053, "Sehr gut", f"Veste cuir moto {i}", 60 + i % 9) for i in range(24)]
            + self.filler("schott", 2053, 500, 60), [], [], time.time())
        own = same.value("Schott Veste cuir", "Schott", 2053, "Gut")
        self.assertEqual(own.group, "bc")
        self.assertLess(small.conf, own.conf)

    def test_sale_ratio_ignores_quick_underpriced_sales(self):
        rows = [(i, "nike", 2051, "Sehr gut", f"Nike Tech Fleece Hoodie {i}", 100) for i in range(40)]
        rows += self.filler("nike", 2051, 500, 80)

        def sales(hours, price, n=40):
            return [{"id": 900 + i, "brand_key": "nike", "cat": 2051, "cond": "Sehr gut", "ts": time.time(),
                     "title": "Nike Tech Fleece Hoodie", "price": price, "hours": hours} for i in range(n)]
        quick = MarketIndex(self.ROOTS).build(rows, sales(0.3, 50), [], time.time())
        self.assertAlmostEqual(quick.ratio_all, 0.85, places=2)      # Blitzverkäufe: kein Marktpreis
        slow = MarketIndex(self.ROOTS).build(rows, sales(30, 70), [], time.time())
        self.assertAlmostEqual(slow.ratio_all, 0.70, places=2)
        few = MarketIndex(self.ROOTS).build(rows, sales(30, 70, 10), [], time.time())
        self.assertTrue(0.70 < few.ratio_all < 0.85)                 # wenige: Startwert zählt mit


class AutoProfitTest(unittest.TestCase):
    def test_auto_threshold_lets_cheap_high_return_deals_through(self):
        eng = MarketEngine(MarketStore(":memory:"), FakeClient(), categories=lambda d: CATS)
        eng.ensure_segments()
        rows = []
        for i, (price, profit) in enumerate([(8, 6), (40, 6), (60, 12), (8, 3)]):
            rows.append({"id": i, "status": "aktiv", "basis": json.dumps({"method": "ähnlich", "conf": 0.5}),
                         "title": f"Artikel {i}", "price": price, "fee": 1, "brand_key": "", "profit": profit,
                         "seg": "1242", "cat": 1242, "first_seen": time.time(), "size": "", "brand": ""})
        got = {d["id"] for d in eng._deal_dicts(rows, {"auto_profit": True}, time.time(), set())}
        self.assertEqual(got, {0, 2})   # 6 € auf 8 € = Rendite > 30 %; 6 € auf 40 € nicht; 12 € immer

    def test_overdue_quiet_areas_get_more_urgent(self):
        eng = MarketEngine(MarketStore(":memory:"), FakeClient(), categories=lambda d: CATS)
        eng.ensure_segments()
        s = eng.segments["3002"]
        s.rate, s.vpi, s.polls = 0.5, 0.0, 50
        now = time.time()
        s.last_poll = now - 1.5 * s.max_idle()
        a = s.expected_gain(now, 1000)
        s.last_poll = now - 3 * s.max_idle()
        self.assertGreater(s.expected_gain(now, 1000), a)


class PanelTest(unittest.TestCase):
    """Markenpanel: feste Stichprobe je Marke für die Börse."""

    def test_brand_choice_skips_generic_keeps_members_and_adds_own(self):
        from vinted_snipe.panel import choose_brands
        counts = [("nike", "Nike", 900), ("diverse", "Diverse", 800), ("zara", "Zara", 500), ("h&m", "H&M", 400),
                  ("levis", "Levi's", 300), ("asics", "Asics", 100)]
        got = choose_brands(counts, 2, [], [])
        self.assertEqual([b["key"] for b in got], ["nike", "zara"])          # „Diverse“ ist keine Marke
        # wer im Panel ist, bleibt, solange er unter den 1,5·n häufigsten ist (Kursreihen reißen nicht ab)
        got = choose_brands(counts, 2, [{"key": "h&m", "name": "H&M"}], ["Carhartt WIP"])
        self.assertEqual([b["key"] for b in got], ["carhartt wip", "h&m", "nike"])
        self.assertTrue(got[0]["own"])

    def test_upload_rate_counts_or_uses_id_span(self):
        from vinted_snipe.panel import poll_rate
        self.assertAlmostEqual(poll_rate([], [1, 2, 3, 4, 5, 6], 1800, 200, True), 12.0)   # 6 in 30 Min.
        # alles neu: 50 Inserate über 20.000 IDs bei 200 IDs/s = 100 s → ~1.800 pro Std.
        ids = [1_000_000 + i * 400 for i in range(51)]
        r = poll_rate(ids, ids, None, 200, False)
        self.assertTrue(1500 < r < 2100, r)

    def test_sample_size_is_equal_per_brand(self):
        from vinted_snipe.panel import sample_count
        random.seed(3)
        n = sum(sample_count(6000, 150, 48, 90) for _ in range(4800))     # 100 Tage mit 48 Abrufen
        self.assertTrue(3700 < n < 4300, n)                                # 40 je Marke und Tag
        self.assertEqual(sample_count(6000, 150, 48, 0), 0)

    def test_stats_from_polls_and_checks(self):
        from vinted_snipe.panel import stats
        now = time.time()
        polls, checks = [], []
        for i in range(48):                                                # 2 Tage, stündlich
            ts = now - i * 3600
            polls.append(("nike", ts, 96, 40, 40, 1200.0, 0, json.dumps([[50 + j % 20, "sehr gut"] for j in range(40)])))
        for i in range(200):
            age = (6, 24, 72, 168)[i % 4]
            sold = 1 if (i % 4 == 3 and i % 8 < 4) or (i % 4 == 1 and i % 20 == 1) else 0     # 7 T.: 50 %
            checks.append(("nike", age, sold, 60.0, now - 3600, i, "Sehr gut"))
        rows = stats(polls, checks, [{"key": "nike", "name": "Nike"}], now, 0.85)
        r = rows[0]
        self.assertEqual(r["uploads_day"], 28800)                          # 1.200 pro Std.
        self.assertTrue(50 <= r["ask_med"] <= 70)
        self.assertAlmostEqual(r["sell_7d"], 0.5, places=2)
        self.assertLess(r["sell_7d_lo"], 0.5)
        self.assertEqual([c["age_h"] for c in r["curve"]], [6, 24, 72, 168])
        self.assertEqual(r["quality"], "ausreichend")                     # 35 Verkäufe: knapp unter „gut“
        self.assertIsNotNone(r["kurs"])

    def engine(self):
        class BrandClient(FakeClient):
            def fetch_page(self, q, page):
                self.requests += 1
                if "brand_ids[]" in q.extra_params:
                    self.seen_price_from = q.price_from
                    return self.lists.get("b" + q.extra_params["brand_ids[]"][0], []), {}
                return super().fetch_page(q, page)
        store = MarketStore(":memory:")
        fake = BrandClient()
        eng = MarketEngine(store, fake, categories=lambda d: CATS)
        eng.ensure_segments()
        return eng, fake, store

    def test_brand_poll_records_rate_prices_and_sample(self):
        eng, fake, store = self.engine()
        eng._id_rate = (100.0, time.time())
        eng.brand_ids["nike"] = "53"
        store.upsert([{"id": 1, "title": "Nike Air", "brand": "Nike", "brand_key": "nike", "seg": "1242", "cat": 1242,
                       "size": "", "cond": "Sehr gut", "price": 50, "fee": 3, "image": "", "favs": 0, "business": 0}],
                     time.time())
        eng.config["panel_size"] = 5
        eng.refresh_panel()
        self.assertEqual(list(eng.panel_segs), ["b:nike"])
        seg = eng.panel_segs["b:nike"]
        base = 5_000_000
        fake.lists["b53"] = [L(base + 59000 - i * 1000, 8 + i % 30, "Nike Shirt") for i in range(60)]
        eng.poll_brand(seg)
        self.assertIsNone(fake.seen_price_from)                 # alle Preise, auch unter dem Mindestpreis
        (bk, ts, n, n_new, n_fresh, rate, complete, prices), = store.panel_polls(0)
        self.assertEqual((bk, n, n_new, n_fresh, complete), ("nike", 60, 60, 60, 0))
        self.assertTrue(300 < rate < 420, rate)                  # 1 Inserat je 1.000 IDs, 100 IDs/s → 360 pro Std.
        self.assertEqual(len(json.loads(prices)), 60)
        sample = store.query("SELECT COUNT(*) FROM items WHERE panel=1 AND check_due IS NOT NULL")[0][0]
        self.assertGreater(sample, 0)
        self.assertEqual(store.query("SELECT cat FROM items WHERE id=?", base + 59000)[0][0], 0)
        # zweiter Abruf 30 Min. später: 6 neue, der Rest bekannt → vollständig gezählt
        seg.last_poll = time.time() - 1800
        fake.lists["b53"] = [L(base + 60500 - i * 100, 20, "Nike Shirt") for i in range(6)] + fake.lists["b53"][:54]
        eng.poll_brand(seg)
        last = store.panel_polls(0)[-1]
        self.assertEqual((last[3], last[6]), (6, 1))
        self.assertAlmostEqual(last[5], 12.0, delta=0.5)          # 6 in 30 Min.
        # Inserat zuerst nur übers Panel gesehen, später im Kategorie-Scan: Kategorie wird nachgetragen
        store.upsert([{"id": base + 59000, "title": "Nike Shirt", "brand": "Nike", "brand_key": "nike", "seg": "1242",
                       "cat": 1242, "size": "", "cond": "Sehr gut", "price": 8, "fee": 1, "image": "", "favs": 0,
                       "business": 0}], time.time())
        self.assertEqual(store.query("SELECT cat FROM items WHERE id=?", base + 59000)[0][0], 1242)

    def test_panel_sample_checked_first_and_early_outcome_counts(self):
        eng, fake, store = self.engine()
        now = time.time()
        rows = [{"id": i, "title": "Nike Shirt", "brand": "Nike", "brand_key": "nike", "seg": "b:nike", "cat": 0,
                 "size": "", "cond": "Sehr gut", "price": 30, "fee": 2, "image": "", "favs": 0, "business": 0}
                for i in (11, 12, 13)]
        store.upsert(rows, now - 3600)
        store.schedule_check([13], now - 10)                              # gewöhnliche Stichprobe, fällig
        store.set_panel_sample([(11, now - 5), (12, now + 3 * 86400)])
        self.assertEqual(store.due_checks(now, 1)[0]["id"], 11)           # Panel zuerst
        fake.items[11] = ItemDetails(sold=True, price=28.0)
        eng.check_some()
        self.assertEqual(tuple(store.query("SELECT reason, sold FROM checks WHERE item_id=11")[0]), ("panel", 1))
        # 12 verschwindet vorher aus der Liste und ist verkauft: zählt als verkauft zum geplanten Alter (3 T.)
        store.mark_gone([12], now)
        fake.items[12] = ItemDetails(sold=True, price=30.0)
        eng.check_some()
        reasons = {r[0]: r[1] for r in store.query("SELECT reason, age_h FROM checks WHERE item_id=12")}
        self.assertIn("panel", reasons)
        self.assertAlmostEqual(reasons["panel"], 73, delta=1.5)
        # Panel-Inserate ohne Kategorie bekommen keine Deal-Bewertung
        self.assertEqual(store.to_rescore(0, now + 10), [])

    def test_prune_keeps_items_until_their_sample_check(self):
        store = MarketStore(":memory:")
        now = time.time()
        store.upsert([{"id": i, "title": "x", "brand": "", "brand_key": "", "seg": "1", "cat": 1, "size": "",
                       "cond": "", "price": 20, "fee": 1, "image": "", "favs": 0, "business": 0} for i in (1, 2)],
                     now - 5 * 86400)
        store.set_panel_sample([(1, now + 2 * 86400)])
        store.prune(now, 3)
        self.assertEqual([r[0] for r in store.query("SELECT id FROM items")], [1])


class PanelPickTest(unittest.TestCase):
    def test_panel_pick_runs_even_when_three_requests_are_running(self):
        """Die Markenauswahl darf nicht hinter laufenden Abrufen verhungern (sonst 6 Std. kein Panel)."""
        eng, fake, store = EngineTest().engine()
        eng.inflight.update({"seg:a", "seg:b", "seg:c"})
        self.assertFalse(eng._submit("seg:d", lambda: None))                       # Abrufe: höchstens 3
        done = threading.Event()
        self.assertTrue(eng._submit("local:x", done.set, local=True))              # Rechenauftrag: trotzdem
        self.assertTrue(done.wait(2))
        eng.inflight.clear()


class IdRateTest(unittest.TestCase):
    def test_recent_rate_follows_time_of_day(self):
        from vinted_snipe.boerse import IdClock
        # nachts 100 IDs/s, in den letzten 2 Std. 200 IDs/s
        rows, t, m = [], 0.0, 1_000_000
        for _ in range(60):
            rows.append((t, m)); t += 600; m += 100 * 600
        for _ in range(13):
            rows.append((t, m)); t += 600; m += 200 * 600
        c = IdClock(rows)
        self.assertLess(c.rate, 130)
        self.assertAlmostEqual(c.recent_rate(), 200, delta=1)
