import math
import time
import unittest

from vinted_snipe.boerse import (Boerse, Doc, Families, IdClock, Matcher, brand_words, change, day_add, day_of,
                                 day_start,
                                 discover, index_series, kurs_series, render_name, ticker_tokens)
from vinted_snipe.mstore import MarketStore
from vinted_snipe.scraper import ItemDetails

CATS = [
    {"id": 5, "title": "Herren", "path": "Herren", "depth": 0, "parent": None},
    {"id": 1231, "title": "Schuhe", "path": "Herren › Schuhe", "depth": 1, "parent": 5},
    {"id": 1242, "title": "Sneaker", "path": "Herren › Schuhe › Sneaker", "depth": 2, "parent": 1231},
    {"id": 16, "title": "Damen", "path": "Damen", "depth": 0, "parent": None},
    {"id": 1049, "title": "Schuhe", "path": "Damen › Schuhe", "depth": 1, "parent": 16},
    {"id": 2632, "title": "Sneaker", "path": "Damen › Schuhe › Sneaker", "depth": 2, "parent": 1049},
    {"id": 2994, "title": "Elektronik", "path": "Elektronik", "depth": 0, "parent": None},
    {"id": 3002, "title": "Videospiele & Konsolen", "path": "Elektronik › Videospiele & Konsolen", "depth": 1,
     "parent": 2994},
]


def doc(title, brand="Nike", fam="sneaker", price=50.0, cat=1242, root="Herren"):
    from vinted_snipe.valuation import brand_key
    return Doc(brand_key(brand), brand, fam, root, cat, tuple(ticker_tokens(title, brand)), price, price,
               "sehr gut", title)


class WordsTest(unittest.TestCase):
    def test_brand_words_include_joined_parts(self):
        self.assertTrue({"apple", "iphone", "13", "iphone13", "appleiphone13"} <= brand_words("Apple iPhone 13"))
        # das Modell steckt schon in der Marke: kein Wort "iphone13" mehr übrig
        self.assertNotIn("iphone13", ticker_tokens("iPhone 13 128GB blau", "Apple iPhone 13"))
        self.assertIn("iphone13", ticker_tokens("iPhone 13 128GB blau", "Apple"))

    def test_names_use_the_usual_spelling(self):
        from collections import Counter
        surface = {"ps": Counter({"PS": 5}), "force": Counter({"Force": 9}), "air": Counter({"Air": 9})}
        joined = {"ps4": Counter({"PS4": 7, "ps4": 2}), "force1": Counter({"force1": 1})}
        split = Counter({"ps4": 1, "force1": 9})
        order = {"air": 0.1, "force1": 0.2}
        self.assertEqual(render_name("PlayStation", ["ps4"], surface, {}, joined, split), "PlayStation PS4")
        self.assertEqual(render_name("Nike", ["air", "force1"], surface, order, joined, split), "Nike Air Force 1")
        self.assertEqual(render_name("Levi's", ["levis501"], {}, {}), "Levi's 501")


class DiscoverTest(unittest.TestCase):
    def docs(self):
        ds = []
        for i in range(30):
            ds.append(doc(f"Nike Dunk Low Panda {40 + i % 5}", price=80 + i % 7))
            ds.append(doc(f"Nike Air Force 1 weiß {40 + i % 4}", price=55 + i % 5))
            ds.append(doc(f"Nike Sneaker schwarz {i}", price=30 + i % 9))
            ds.append(doc(f"adidas Samba OG {38 + i % 6}", brand="adidas", price=70 + i % 6))
        return ds

    def test_finds_products_and_brand_values(self):
        found = discover(self.docs(), 1.0)
        names = {t["name"] for t in found}
        self.assertIn("Nike Dunk Low", names)
        self.assertIn("Nike Air Force 1", names)
        self.assertIn("adidas Samba", {n.replace(" OG", "") for n in names})
        kinds = {t["id"]: t["kind"] for t in found}
        self.assertEqual(kinds["m:nike|sneaker"], "marke")
        # Allerweltswörter werden keine Produkte
        self.assertFalse(any(set(t["words"]) & {"sneaker", "schwarz", "weiss"} for t in found))

    def test_known_values_stay(self):
        first = discover(self.docs(), 1.0)
        dunk = next(t for t in first if t["name"] == "Nike Dunk Low")
        again = discover(self.docs()[:60], 1.0, existing={t["id"]: t for t in first})
        self.assertIn(dunk["id"], {t["id"] for t in again})


class MatcherTest(unittest.TestCase):
    def test_product_brand_and_custom(self):
        tickers = [
            {"id": "p:nike|sneaker|dunk+low", "kind": "produkt", "brand_key": "nike", "family": "sneaker",
             "words": ["dunk", "low"]},
            {"id": "m:nike|sneaker", "kind": "marke", "brand_key": "nike", "family": "sneaker", "words": []},
            {"id": "e:1", "kind": "eigen", "brand_key": "", "families": [], "words": ["air", "max"],
             "excl": ["kinder"], "price_min": 20, "price_max": None},
        ]
        m = Matcher(tickers)
        d = doc("Nike Dunk Low Panda")
        self.assertEqual(set(m.match(d.bk, d.fam, d.toks, d.title, d.brand, 80)),
                         {"p:nike|sneaker|dunk+low", "m:nike|sneaker"})
        d = doc("Nike Air Max 90 Kinder")
        self.assertNotIn("e:1", m.match(d.bk, d.fam, d.toks, d.title, d.brand, 50))    # ausgeschlossenes Wort
        d = doc("Nike Air Max 90")
        self.assertIn("e:1", m.match(d.bk, d.fam, d.toks, d.title, d.brand, 50))
        self.assertNotIn("e:1", m.match(d.bk, d.fam, d.toks, d.title, d.brand, 10))    # unter Mindestpreis


class KursTest(unittest.TestCase):
    def ticks(self, meds, n=20, p25=0.85, p75=1.15):
        day = "2026-12-01"
        out = []
        for m in meds:
            out.append({"day": day, "n_new": n, "ask_med": m, "ask_p25": m * p25, "ask_p75": m * p75,
                        "n_sold": 0, "sold_med": None, "hours_med": None})
            day = day_add(day, 1)
        return out

    def test_stable_prices_give_a_flat_kurs(self):
        ser = kurs_series(self.ticks([100] * 10), ratio=0.8)
        self.assertAlmostEqual(ser[-1]["kurs"], 80, delta=0.5)
        self.assertLess(abs(change(ser, 1)), 0.005)
        self.assertLess(ser[-1]["lo"], 80)
        self.assertGreater(ser[-1]["hi"], 80)

    def test_noise_is_smoothed_but_a_real_shift_shows(self):
        noisy = kurs_series(self.ticks([100, 130, 90, 125, 95, 120, 100, 115]), ratio=1.0)
        raw = [100, 130, 90, 125, 95, 120, 100, 115]
        raw_moves = max(abs(b / a - 1) for a, b in zip(raw, raw[1:]))
        moves = max(abs(b["kurs"] / a["kurs"] - 1) for a, b in zip(noisy, noisy[1:]))
        self.assertLess(moves, raw_moves / 3)
        shift = kurs_series(self.ticks([100] * 10 + [70] * 10), ratio=1.0)
        self.assertLess(shift[-1]["kurs"], 80)                 # neues Niveau erreicht
        self.assertLess(change(shift, 14), -0.2)               # gegenüber vor dem Sprung

    def test_sales_count_more_than_asks(self):
        t = self.ticks([100] * 5, n=5)
        for r in t:
            r.update(n_sold=5, sold_med=60.0)
        ser = kurs_series(t, ratio=1.0)
        self.assertLess(ser[-1]["kurs"], 75)                   # Verkäufe ziehen stärker

    def test_index_chains_member_changes(self):
        a = [{"day": f"2026-12-0{i}", "kurs": 100.0} for i in range(1, 4)]
        b = [{"day": "2026-12-01", "kurs": 50.0}, {"day": "2026-12-02", "kurs": 55.0}, {"day": "2026-12-03", "kurs": 55.0}]
        idx = index_series({"a": a, "b": b}, {"a": 1.0, "b": 1.0})
        self.assertEqual(idx[0]["kurs"], 100.0)
        self.assertAlmostEqual(idx[-1]["kurs"], 100 * math.exp(math.log(1.1) / 2), delta=0.05)


class IdClockTest(unittest.TestCase):
    def test_age_from_id(self):
        t = 1_800_000_000.0
        clock = IdClock([(t, 1_000_000), (t + 7200, 1_000_000 + 7200 * 140)])
        self.assertAlmostEqual(clock.rate, 140, delta=1)
        self.assertLess(clock.age_h(1_000_000 + 7200 * 140 - 1000, t + 7300), 0.1)
        self.assertGreater(clock.age_h(1_000_000 - 140 * 3600 * 10, t + 7300), 9)


class BoerseTest(unittest.TestCase):
    def setUp(self):
        self.store = MarketStore(":memory:")
        self.b = Boerse(self.store, cats=lambda: CATS, ratio=lambda: 0.8, floor=lambda: 10)
        self.now = day_start(day_of(time.time())) + 12 * 3600
        self.next_id = 10_000_000_000

    def add(self, title, price, day_offset, brand="Nike", cat=1242, cond="Sehr gut", n=1):
        rows = []
        for _ in range(n):
            self.next_id += 140 * 60            # Inserate kommen im Minutentakt (frisch)
            rows.append({"id": self.next_id, "title": title, "brand": brand, "brand_key": brand.lower(), "seg": str(cat),
                         "cat": cat, "size": "42", "cond": cond, "price": price, "fee": 1.0, "image": "", "favs": 0,
                         "business": 0})
        self.store.upsert(rows, self.now + day_offset * 86400)
        return rows

    def fill(self):
        for d in (-2, -1, 0):
            for i in range(12):
                self.add(f"Nike Dunk Low Panda {40 + i % 4}", 80 + i % 5, d + i / 100)
                self.add(f"Nike Air Force 1 {40 + i % 4}", 50 + i % 3, d + i / 100)
                self.add(f"Nike Sneaker {i}", 35 + i % 4, d + i / 100)

    def test_refresh_overview_detail(self):
        self.fill()
        # ein Verkauf und ein günstiges Angebot heute
        sold = self.add("Nike Dunk Low Panda 42", 70, 0)[0]
        self.store.record_check(self.store.get(sold["id"]), ItemDetails(sold=True, can_buy=False, price=70.0),
                                self.now + 3600)
        cheap = self.add("Nike Dunk Low Panda 43", 45, 0.01)[0]
        st = self.b.refresh(now=self.now + 7200)
        self.assertGreater(st["n_found"], 0)
        ov = self.b.overview()
        names = {r["name"]: r for r in ov["tickers"]}
        self.assertIn("Nike Dunk Low", names)
        dunk = names["Nike Dunk Low"]
        self.assertEqual(dunk["n_days"], 3)
        self.assertAlmostEqual(dunk["kurs"], 82 * 0.8, delta=6)
        self.assertTrue(any(i["id"] == "i:alle" for i in ov["indices"]) or len(ov["indices"]) == 0)
        d = self.b.detail(dunk["id"])
        self.assertEqual(len(d["series"]), 3)
        self.assertTrue(d["sales"] and d["sales"][0]["url"].endswith(f"/items/{sold['id']}"))
        self.assertIn(cheap["id"], [o["id"] for o in d["offers"]])
        # Tageswerte werden dauerhaft gespeichert: ein zweiter Lauf ändert die alten Tage nicht
        before = self.store.ticks_all([dunk["id"]])[dunk["id"]][0]
        self.b.refresh(now=self.now + 9000)
        self.assertEqual(self.store.ticks_all([dunk["id"]])[dunk["id"]][0], before)

    def test_old_listings_do_not_count_as_offers(self):
        self.fill()
        # beim Start gesehen, aber schon vor Tagen eingestellt (kleine ID): teuer und unverkauft
        rows = [{"id": 1000 + i, "title": "Nike Dunk Low Panda 42", "brand": "Nike", "brand_key": "nike",
                 "seg": "1242", "cat": 1242, "size": "42", "cond": "Sehr gut", "price": 300.0, "fee": 1.0,
                 "image": "", "favs": 0, "business": 0} for i in range(40)]
        self.store.upsert(rows, self.now)
        self.b.refresh(now=self.now + 7200)
        dunk = next(r for r in self.b.overview()["tickers"] if r["name"] == "Nike Dunk Low")
        self.assertLess(dunk["ask_med"], 100)

    def test_custom_value_pin_watch_and_delete(self):
        self.fill()
        self.b.refresh(now=self.now + 7200)
        t = self.b.save_custom({"words": "air force 1", "brand": "Nike", "families": ["sneaker"],
                                "family_labels": ["Sneaker"], "price_min": "20"})
        self.assertTrue(t["id"].startswith("e:"))
        self.assertEqual(set(t["cats"]), {1242, 2632})
        self.b._recompute_one(t["id"])
        ser = self.b.detail(t["id"])["series"]
        self.assertTrue(ser)
        self.assertAlmostEqual(ser[-1]["kurs"], 51 * 0.8, delta=5)
        self.assertEqual(self.b.query_text(t), "air force 1")
        prod = next(r for r in self.b.overview()["tickers"] if r["kind"] == "produkt")
        self.b.pin(prod["id"], True)
        watch = [x["id"] for x in self.b.watch_list(auto=0)]
        self.assertEqual(set(watch), {t["id"], prod["id"]})
        self.b.delete(t["id"])
        self.assertIsNone(self.store.ticker(t["id"]))
        self.b.delete(prod["id"])                               # gefundene Werte werden nur ausgeblendet
        self.assertTrue(self.store.ticker(prod["id"])["hidden"])
        self.assertNotIn(prod["id"], [r["id"] for r in self.b.overview()["tickers"]])

    def test_family_list(self):
        fams = {f["key"]: f for f in self.b.family_list()}
        self.assertEqual(fams["sneaker"]["roots"], ["Damen", "Herren"])


class QueryTextTest(unittest.TestCase):
    def test_words_follow_the_name(self):
        q = lambda **t: Boerse.query_text(None, t)
        self.assertEqual(q(name="Nintendo Switch OLED", brand="Nintendo", words=["oled", "switch"]), "switch oled")
        self.assertEqual(q(name="Nike Air Force 1", brand="Nike", words=["force1", "air"]), "air force 1")
        self.assertEqual(q(name="PlayStation PS4", brand="PlayStation", words=["ps4"]), "ps4")
        self.assertEqual(q(name="", brand="Nike", words=["dunk", "low"]), "dunk low")


CATS_SPLIT = CATS + [
    {"id": 3025, "title": "Spielkonsolen", "path": "Elektronik › Videospiele & Konsolen › Spielkonsolen",
     "depth": 2, "parent": 3002},
    {"id": 3026, "title": "Zubehör", "path": "Elektronik › Videospiele & Konsolen › Zubehör", "depth": 2,
     "parent": 3002},
]


class SplitAreaTest(unittest.TestCase):
    """Nach dem Aufteilen eines Scan-Bereichs haben neue Inserate eine genauere Kategorie."""

    def test_family_chain(self):
        f = Families(CATS_SPLIT)
        self.assertEqual(f.chain(3025), ("videospiele & konsolen",))
        self.assertEqual(f.chain(3002), ())                       # Hauptbereich zählt nicht
        self.assertEqual(f.of(3026)[0], "videospiele & konsolen › zubehor")
        self.assertIn("videospiele & konsolen", f.family_ancestors()["spielkonsolen"])

    def test_values_of_parent_category_keep_getting_data(self):
        m = Matcher([{"id": "m:ps", "kind": "marke", "brand_key": "playstation", "family": "videospiele & konsolen"},
                     {"id": "e:1", "kind": "eigen", "brand_key": "playstation", "words": ["ps5"],
                      "families": ["videospiele & konsolen"]}])
        d = doc("PlayStation PS5 Konsole", brand="PlayStation", fam="spielkonsolen", cat=3025, root="Elektronik")
        self.assertEqual(m.match_doc(d), [])                      # ohne Oberkategorie: keine Zuordnung
        d.anc = ("videospiele & konsolen",)
        self.assertEqual(sorted(m.match_doc(d)), ["e:1", "m:ps"])

    def test_ticks_continue_after_split(self):
        store = MarketStore(":memory:")
        b = Boerse(store, cats=lambda: CATS_SPLIT, ratio=lambda: 0.8, floor=lambda: 10)
        now = day_start(day_of(time.time())) + 12 * 3600
        nid = [10_000_000_000]

        def add(title, price, day, cat):
            nid[0] += 140 * 60
            store.upsert([{"id": nid[0], "title": title, "brand": "PlayStation", "brand_key": "playstation",
                           "seg": str(cat), "cat": cat, "size": "", "cond": "Sehr gut", "price": price, "fee": 1.0,
                           "image": "", "favs": 0, "business": 0}], now + day * 86400)
        for d in (-3, -2, -1):
            for i in range(12):
                add(f"PlayStation 5 Konsole {i}", 380 + i, d + i / 100, 3002)
                add(f"PlayStation 4 Pro Konsole {i}", 150 + i, d + i / 100, 3002)
        for i in range(12):                                       # aufgeteilt: jetzt „Spielkonsolen“
            add(f"PlayStation 5 Konsole {i}", 380 + i, i / 100, 3025)
        b.refresh(now=now + 7200)
        today = day_of(now)
        parent = [t for t in store.tickers() if t["family"] == "videospiele & konsolen"]
        self.assertTrue(parent)
        ticks = store.ticks_all([t["id"] for t in parent])
        brand = next(t for t in parent if t["kind"] == "marke")
        self.assertEqual(ticks[brand["id"]][-1]["day"], today)
        self.assertEqual(ticks[brand["id"]][-1]["n_new"], 12)

    def test_index_hands_over_to_subcategory_values(self):
        b = Boerse(MarketStore(":memory:"), cats=lambda: CATS_SPLIT)
        par = {"id": "m:p", "kind": "marke", "brand_key": "playstation", "family": "videospiele & konsolen"}
        kid = {"id": "m:k", "kind": "marke", "brand_key": "playstation", "family": "spielkonsolen"}
        days = [day_add("2026-12-01", i) for i in range(10)]
        series = {"m:p": [{"day": d, "kurs": 100.0 + i} for i, d in enumerate(days)],
                  "m:k": [{"day": d, "kurs": 200.0} for d in days[6:]]}
        out = b._handover([par, kid], series)
        self.assertEqual([x["day"] for x in out["m:p"]], days[:6])
        self.assertEqual(len(out["m:k"]), 4)


if __name__ == "__main__":
    unittest.main()
