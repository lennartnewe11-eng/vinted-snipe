"""Kurs auf Abruf: Nischen vollständig verfolgen, Verkäufe erkennen, Kurs aus Verkaufspreisen."""
import random
import time
import unittest

from vinted_snipe.exhaustive import CAP
from vinted_snipe.market import MarketEngine
from vinted_snipe.mstore import MarketStore
from vinted_snipe.nische import MIN_SALES, make_spec, merge_leaves, spec_id, title_ok
from vinted_snipe.scraper import ItemDetails, Listing

CATS = [
    {"id": 5, "title": "Herren", "path": "Herren", "depth": 0, "parent": None},
    {"id": 2050, "title": "Kleidung", "path": "Herren › Kleidung", "depth": 1, "parent": 5},
    {"id": 257, "title": "Jeans", "path": "Herren › Kleidung › Jeans", "depth": 2, "parent": 2050},
    {"id": 1206, "title": "Jacken", "path": "Herren › Kleidung › Jacken", "depth": 2, "parent": 2050},
]
BRANDS = {"edwin": "4711", "levi's": "10"}


class FakeVinted:
    """Vinted im Kleinen: Markenfilter, Kategorie, Preis-/Zustandsfilter, unscharfe Textsuche, 960er-Grenze."""

    def __init__(self):
        self.items: dict[int, dict] = {}
        self.next_id = 5_000_000
        self.requests = 0
        self.queries = []

    def add(self, title, price, brand="Edwin", cat=257, cond="Sehr gut", desc=""):
        self.next_id += 1
        self.items[self.next_id] = {"id": self.next_id, "title": title, "price": float(price), "brand": brand,
                                    "cat": cat, "cond": cond, "desc": desc, "state": "aktiv"}
        return self.next_id

    def listing(self, it):
        return Listing(it["id"], it["title"], f"https://www.vinted.de/items/{it['id']}", it["price"],
                       round(it["price"] * 1.05 + 0.7, 2), "EUR", it["brand"], "32", it["cond"], 0, False, False,
                       f"https://img/{it['id']}.jpg")

    def fetch_page(self, q, page):
        self.requests += 1
        self.queries.append(q)
        cats = set(int(c) for c in q.extra_params.get("catalog[]", []))
        bids = set(q.extra_params.get("brand_ids[]", []))
        words = q.text.lower().split()
        hits = []
        for it in self.items.values():
            if it["state"] != "aktiv":
                continue
            if cats and it["cat"] not in cats and not (2050 in cats and it["cat"] in (257, 1206)):
                continue
            if bids and BRANDS.get(it["brand"].lower()) not in bids:
                continue
            text = (it["title"] + " " + it["brand"] + " " + it["desc"]).lower()
            if words and not all(w in text for w in words):
                continue
            if q.price_from is not None and it["price"] < q.price_from:
                continue
            if q.price_to is not None and it["price"] > q.price_to:
                continue
            hits.append(it)
        hits.sort(key=lambda it: -it["id"])
        total = len(hits)
        shown = min(total, CAP)
        chunk = hits[:CAP][(page - 1) * 96: page * 96]
        return [self.listing(it) for it in chunk], {"total_entries": shown, "total_pages": -(-shown // 96)}

    def fetch_item(self, url):
        self.requests += 1
        it = self.items.get(int(url.rsplit("/", 1)[1]))
        if it is None or it["state"] == "entfernt":
            return ItemDetails(gone=True)
        return ItemDetails(sold=it["state"] == "verkauft", closed=it["state"] == "verkauft", price=it["price"],
                           brand_id=BRANDS.get(it["brand"].lower(), ""), category_path=["Herren", "Kleidung", "Jeans"])

    def login_active(self):
        return False


def engine(fake=None):
    fake = fake or FakeVinted()
    eng = MarketEngine(MarketStore(":memory:"), fake, categories=lambda d: CATS)
    eng.ensure_segments()
    return eng, fake


def sweep(eng, nid, limit=200):
    """Einen vollständigen Durchlauf ausführen (im Test ohne Hintergrund-Threads)."""
    n = eng.niche.niches[nid]
    eng.niche.run(nid, "voll")
    k = 1
    while n["state"].get("queue") and k < limit:
        eng.niche.run(nid, "voll")
        k += 1
    return n["state"]


class SpecTest(unittest.TestCase):
    def test_model_words_must_be_in_the_title(self):
        sp = make_spec({"brand": "Edwin", "cats": [257], "model": "505", "excl": "kinder, damen"},
                       {c["id"]: c for c in CATS})
        self.assertEqual(sp["name"], "Edwin › Jeans › 505")
        self.assertTrue(title_ok(sp, "EDWIN 505 Regular Jeans W32"))
        self.assertTrue(title_ok(sp, "Edwin Jeans 505, selvedge"))
        self.assertFalse(title_ok(sp, "Edwin ED-55 Jeans"))            # anderes Modell
        self.assertFalse(title_ok(sp, "Edwin 5050 Jeans"))             # nur als ganzes Wort
        self.assertFalse(title_ok(sp, "Edwin 505 Kinder Jeans"))       # ausgeschlossen
        # Marke und Modell sind Pflicht genug: nur eine Marke ohne Kategorie wäre zu groß
        with self.assertRaises(ValueError):
            make_spec({"brand": "Edwin"}, {})
        self.assertEqual(spec_id(sp), spec_id(make_spec({"brand": "EDWIN", "cats": [257], "model": "505",
                                                          "excl": "damen, kinder"}, {c["id"]: c for c in CATS})))

    def test_neighbouring_small_bands_are_merged(self):
        leaves = [[0.0, 20.0, [], 300], [20.01, 35.0, [], 300], [35.01, 50.0, [], 500], [50.01, None, [], 100]]
        self.assertEqual(merge_leaves(leaves), [[0.0, 35.0, [], 600], [35.01, None, [], 600]])


class SweepTest(unittest.TestCase):
    def setUp(self):
        self.eng, self.v = engine()
        rnd = random.Random(3)
        self.ids = []
        for i in range(2400):                  # über der Grenze von 960: muss in Preisbänder zerlegt werden
            p = rnd.choice([15, 25, 30, 35, 40, 45, 55, 70, 90]) + rnd.choice([0, 0.5, 1, 3])
            self.ids.append(self.v.add(f"Edwin 505 Jeans W{30 + i % 6}", p))
        self.v.add("Edwin ED-55 Jeans", 40)                         # anderes Modell
        self.v.add("Edwin Jeans", 40, desc="wie 505 geschnitten")   # Textsuche trifft, Titel nicht
        self.v.add("Levi's 505 Jeans", 30, brand="Levi's")          # andere Marke
        self.v.add("Edwin 505 Jacke", 60, cat=1206)                 # andere Kategorie
        self.nid = self.eng.niche.create({"brand": "Edwin", "cats": [{"id": 257}], "model": "505"})["id"]

    def members(self):
        return {m["item"] for m in self.eng.store.niche_members(self.nid)}

    def test_full_sweep_finds_every_member_beyond_the_960_cap(self):
        st = sweep(self.eng, self.nid)
        self.assertTrue(st["last_full_complete"])
        self.assertEqual(self.members(), set(self.ids))
        self.assertEqual(self.v.queries[-1].extra_params["brand_ids[]"], ["4711"])   # Marken-ID gelernt
        self.assertGreater(len(st["leaves"]), 2)
        first_pages = st["last_full_pages"]
        # zweiter Durchlauf startet mit den gespeicherten Bändern: kein erneutes Zerlegen, nicht mehr Seiten
        st = sweep(self.eng, self.nid)
        self.assertTrue(st["last_full_complete"])
        self.assertLessEqual(st["last_full_pages"], first_pages)
        self.assertLessEqual(st["last_full_pages"], -(-2400 // 96) + len(st["leaves"]))

    def test_disappeared_members_are_checked_first_and_become_sales(self):
        sweep(self.eng, self.nid)
        sold = self.ids[:8]
        for i in sold:
            self.v.items[i]["state"] = "verkauft"
        self.v.items[self.ids[8]]["state"] = "entfernt"
        st = sweep(self.eng, self.nid)
        self.assertEqual(st["last_gone"], 9)
        # ein Inserat aus einer gewöhnlichen Stichprobe steht hinter den Nischen-Prüfungen
        due = self.eng.store.due_checks(time.time() + 1, limit=20)
        self.assertEqual({d["id"] for d in due[:9]}, set(sold) | {self.ids[8]})
        self.assertTrue(all(d.get("_niche") for d in due[:9]))
        for _ in range(9):
            self.eng.check_some()
        reasons = {r[0] for r in self.eng.store.query("SELECT reason FROM checks")}
        self.assertEqual(reasons, {"nische"})
        d = self.eng.niche.detail(self.nid)
        self.assertEqual(len(d["sales"]), 8)
        self.assertGreaterEqual(d["n60"], MIN_SALES)
        self.assertIsNotNone(d["kurs"])                       # Kurs aus Verkaufspreisen
        paid = sorted(s["paid"] for s in d["sales"])
        self.assertTrue(paid[0] <= d["kurs"] <= paid[-1] * 1.05)
        self.assertTrue(all(s["url"].endswith(f"/items/{s['id']}") for s in d["sales"]))
        self.assertGreater(d["cost"]["so_far"], 0)

    def test_without_sales_no_kurs_but_asking_prices(self):
        sweep(self.eng, self.nid)
        d = self.eng.niche.detail(self.nid)
        self.assertIsNone(d.get("kurs"))
        self.assertEqual(d["ask"]["n"], 2400)
        self.assertTrue(d["ask"]["p25"] <= d["ask"]["med"] <= d["ask"]["p75"])
        self.assertTrue(d["vinted_url"].startswith("https://www.vinted.de/catalog?"))

    def test_members_survive_pruning(self):
        sweep(self.eng, self.nid)
        later = time.time() + 30 * 86400
        self.eng.store.prune(later, keep_days=3)
        left = {r[0] for r in self.eng.store.query("SELECT id FROM items")}
        self.assertTrue(set(self.ids) <= left)

    def test_scheduler_uses_its_share_and_waits_for_the_next_sweep(self):
        started = []
        self.eng._submit = lambda key, fn, *a, **kw: started.append((key, a)) or True
        self.assertEqual(self.eng.niche.tick(time.time(), 0, 30), 1)
        self.assertEqual(started[0], ("niche:" + self.nid, (self.nid, "voll")))
        sweep(self.eng, self.nid)
        started.clear()
        self.eng.niche.done = []
        self.assertEqual(self.eng.niche.tick(time.time(), 0, 30), 0)      # nächster Durchlauf erst später
        self.eng.niche.done = [time.time()] * 6                           # Anteil (20 % von 30/Min.) ausgeschöpft
        self.eng.niche.niches[self.nid]["state"]["next_full"] = 0
        self.assertEqual(self.eng.niche.tick(time.time(), 0, 30), 0)


class BackfillTest(unittest.TestCase):
    def test_existing_items_and_sales_are_taken_over(self):
        eng, v = engine()
        now = time.time()
        rows = []
        for i, (title, cat) in enumerate([("Edwin 505 Jeans", 257), ("Edwin 505 straight", 2050),
                                          ("Edwin Jacke", 1206), ("Edwin 505 Jeans", 1206)]):
            rows.append({"id": 100 + i, "title": title, "brand": "Edwin", "brand_key": "edwin", "seg": "x",
                         "cat": cat, "size": "", "cond": "Sehr gut", "price": 40.0, "fee": 2.7, "image": "",
                         "favs": 0, "business": 0})
        eng.store.upsert(rows, now - 3600)
        eng.store._db.execute("INSERT INTO sales VALUES (900,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
                              (now - 7200, "Edwin 505 Jeans W32", "Edwin", "edwin", 257, None, "32", "Gut", 45.0,
                               50.0, 20.0, 0))
        nid = eng.niche.create({"brand": "Edwin", "cats": [257], "model": "505"})["id"]
        time.sleep(0.3)                               # Nachtragen läuft im Hintergrund
        got = {m["item"] for m in eng.store.niche_members(nid)}
        # Jeans und der grobe Bereich „Herren › Kleidung“ mit passendem Modell – aber keine Jacke
        self.assertEqual(got, {100, 101, 900})
        self.assertEqual(len(eng.niche.detail(nid)["sales"]), 1)


if __name__ == "__main__":
    unittest.main()


class EdgeTest(unittest.TestCase):
    def test_listing_on_two_pages_is_saved_once(self):
        eng, v = engine()
        for i in range(150):
            v.add(f"Edwin 505 Jeans {i}", 30 + i % 7)
        orig = v.fetch_page

        def shifted(q, page):                    # beim Blättern rutscht das letzte Inserat auf Seite 2
            items, pag = orig(q, page)
            if page == 2:
                first, _ = orig(q, 1)
                items = [first[-1]] + items
            return items, pag
        v.fetch_page = shifted
        nid = eng.niche.create({"brand": "Edwin", "cats": [257], "model": "505"})["id"]
        st = sweep(eng, nid)
        self.assertTrue(st["last_full_complete"])
        self.assertEqual(len(eng.store.niche_members(nid)), 150)
        self.assertIsNone(st.get("err"))

    def test_newest_page_catches_quick_sales_between_sweeps(self):
        eng, v = engine()
        ids = [v.add(f"Edwin 505 Jeans {i}", 40) for i in range(60)]
        nid = eng.niche.create({"brand": "Edwin", "cats": [257], "model": "505"})["id"]
        sweep(eng, nid)
        eng.niche.run(nid, "neu")                 # Momentaufnahme der neuesten Seite
        fresh = v.add("Edwin 505 Jeans neu", 45)
        eng.niche.run(nid, "neu")
        self.assertIn(fresh, {m["item"] for m in eng.store.niche_members(nid)})
        v.items[ids[-1]]["state"] = "verkauft"   # schnell verkauft, vor dem nächsten Durchlauf
        v.add("Edwin 505 Jeans neu 2", 45)
        eng.niche.run(nid, "neu")
        due = eng.store.due_checks(time.time() + 1, limit=5)
        self.assertEqual([d["id"] for d in due if d.get("_niche")], [ids[-1]])

    def test_unknown_brand_falls_back_to_text_search(self):
        eng, v = engine()
        v.add("Kapital 505 Jeans", 120, brand="Kapital")
        v.add("Edwin 505 Jeans", 60)
        nid = eng.niche.create({"brand": "Kapital", "cats": [257], "model": "505"})["id"]
        sweep(eng, nid)
        self.assertEqual(v.queries[-1].text, "Kapital 505")
        self.assertNotIn("brand_ids[]", v.queries[-1].extra_params)
        self.assertEqual([m["title"] for m in eng.store.niche_members(nid)], ["Kapital 505 Jeans"])


class ReserveTest(unittest.TestCase):
    def test_general_areas_leave_room_for_a_running_niche(self):
        eng, v = engine()
        for i in range(30):
            v.add(f"Edwin 505 Jeans {i}", 40)
        nid = eng.niche.create({"brand": "Edwin", "cats": [257], "model": "505"})["id"]
        now = time.time()
        self.assertEqual(eng.niche.reserve(now, 30), 15)         # erster Durchlauf: bis zur Hälfte
        sweep(eng, nid)
        eng.niche.done = []
        self.assertEqual(eng.niche.reserve(time.time(), 30), 0)  # nichts fällig: kein Platz freihalten
        eng.niche.niches[nid]["state"]["next_full"] = 0
        self.assertAlmostEqual(eng.niche.reserve(time.time(), 30), 6)   # danach 20 %
