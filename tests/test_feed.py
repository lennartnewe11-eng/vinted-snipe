import json
import time
import unittest

from vinted_snipe.feed import FeedEngine, apply_filters, diversify, enrich, expand_spec, newest_n, parse_upload_text
from vinted_snipe.pricing import PriceIndex
from vinted_snipe.profile import Profile, build_profile
from vinted_snipe.scraper import Listing, parse_catalog_html, parse_item_html
from vinted_snipe.store import Store


def L(i, price, title="Nike Dunk Low Panda", brand="Nike", size="42", cond="Sehr gut", favs=0):
    return Listing(i, title, f"https://www.vinted.de/items/{i}", price, price + 1, "EUR", brand, size,
                   cond, favs, False, False, "")


def rsc_page(payload: str) -> str:
    return f"<script>self.__next_f.push([1,{json.dumps(payload)}])</script>"


class SpecTest(unittest.TestCase):
    def test_brands_times_terms(self):
        srcs = expand_spec({"brands": ["Nike", "Adidas"], "terms": ["sneaker", "jacke"],
                            "categories": [{"id": 1242, "title": "Sneaker"}]})
        self.assertEqual(len(srcs), 4)
        self.assertEqual({s.query.text for s in srcs},
                         {"Nike sneaker", "Nike jacke", "Adidas sneaker", "Adidas jacke"})
        self.assertTrue(all(s.query.extra_params == {"catalog[]": ["1242"]} for s in srcs))
        self.assertEqual(len({s.key for s in srcs}), 4)

    def test_brand_filter_and_terms(self):
        nike = expand_spec({"brands": ["Nike"]})[0]
        self.assertTrue(nike.matches("Dunk Low", "Nike"))
        self.assertFalse(nike.matches("Samba OG", "adidas"))
        levis = expand_spec({"terms": ["levis 501"], "exclude": ["kinder"]})[0]
        self.assertTrue(levis.matches("Levi’s 501 Jeans", "Levi's"))
        self.assertFalse(levis.matches("Levis 501 Kinder", "Levi's"))
        self.assertFalse(levis.matches("Levis 511", "Levi's"))

    def test_category_only(self):
        srcs = expand_spec({"categories": [{"id": 5, "title": "X"}]})
        self.assertEqual(len(srcs), 1)
        self.assertEqual(srcs[0].query.text, "")


class ParseTest(unittest.TestCase):
    def test_upload_text(self):
        self.assertEqual(parse_upload_text("wenigen Sek."), 10)
        self.assertEqual(parse_upload_text("12 Min."), 720)
        self.assertEqual(parse_upload_text("1 h"), 3600)
        self.assertEqual(parse_upload_text("3 Tagen"), 3 * 86400)
        self.assertIsNone(parse_upload_text(""))

    def test_flame_badge_in_catalog(self):
        item = {"id": 7, "productItem": {"id": 7, "title": "Dunk", "url": "/items/7",
                "price": {"amount": "20.0", "currencyCode": "EUR"}, "favouriteCount": 9,
                "itemBox": {"firstLine": "Nike", "secondLine": "42 · Gut",
                            "badge": {"title": "Beliebt", "icon": "Fire12"}}}}
        html = rsc_page('1:{"items":{"items":' + json.dumps([item]) + '}}')
        listings, _ = parse_catalog_html(html)
        self.assertTrue(listings[0].hot)
        self.assertEqual(listings[0].badge, "Beliebt")

    def test_item_page_demand_and_upload(self):
        payload = ('{"data":{"favourite_count":12,"item_id":"7"},"name":"favourite","section":"content"}'
                   '{"code":"upload_date","data":{"title":"Hochgeladen","value":"8 Min."},"type":"text"}'
                   '{"data":{"item_id":"7","title":"Gefragt: 3 Angebote in den letzten 24 Stunden"},'
                   '"exposures":[],"name":"high_demand_signal_info","section":"sidebar"}'
                   '"is_reserved":false')
        d = parse_item_html(rsc_page(payload))
        self.assertEqual(d.favourites, 12)
        self.assertEqual(d.upload_text, "8 Min.")
        self.assertIn("3 Angebote", d.demand_text)
        self.assertEqual(d.offers, 3)


class PricingTest(unittest.TestCase):
    def test_similar_listings_reference(self):
        pool = [vars(L(i, 80 + i)) | {"id": i} for i in range(1, 9)]           # Dunk Panda ~ 80 €
        pool += [vars(L(100 + i, 15, title="Nike Socken Weiß")) for i in range(10)]  # anderes Produkt
        idx = PriceIndex(pool)
        med, mean, n, method = idx.reference(vars(L(999, 40)))
        self.assertGreaterEqual(n, 4)
        self.assertTrue(75 < med < 90, med)
        self.assertTrue(method.startswith("aehnlich"))


class ProfileTest(unittest.TestCase):
    def test_learns_brand_size_and_words(self):
        now = time.time()
        listings = {1: vars(L(1, 60, title="Nike Dunk Low Panda")), 2: vars(L(2, 70, title="Nike Dunk High")),
                    3: vars(L(3, 20, title="Zara Kleid Blumen", brand="Zara", size="S"))}
        events = [{"ts": now, "type": "save", "listing_id": 1, "payload": {}},
                  {"ts": now, "type": "click", "listing_id": 2, "payload": {}},
                  {"ts": now, "type": "hide", "listing_id": 3, "payload": {}}]
        p = build_profile(events, listings, now)
        good, why = p.score(vars(L(9, 55, title="Nike Dunk Low Grey Fog")))
        bad, _ = p.score(vars(L(10, 20, title="Zara Kleid Sommer", brand="Zara", size="S")))
        self.assertGreater(good, 0.3)
        self.assertLess(bad, 0)
        self.assertIn("Marke Nike", why)
        self.assertNotIn("nike", p.words)        # Markenname ist kein "Begriff"
        self.assertEqual(Profile().score(vars(L(1, 1)))[0], 0.0)


class StoreAndFeedTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")

    def test_new_detection_and_likes(self):
        ids = self.store.upsert_listings([L(1, 10, favs=0)], "de", "k", from_new_feed=True, baseline=False)
        self.assertEqual(ids, [1])
        self.store.upsert_listings([L(1, 10, favs=4)], "de", "k", from_new_feed=True, baseline=True)
        row = self.store.get_listings([1])[1]
        self.assertEqual((row["favs"], row["first_favs"], row["seen_in_new"]), (4, 0, 0))
        self.assertEqual([f for _, f in self.store.fav_history(1)], [0, 4])
        self.store.upsert_listings([L(2, 10)], "de", "k", from_new_feed=True, baseline=True)
        self.assertEqual(self.store.get_listings([2])[2]["seen_in_new"], 1)

    def test_feed_ranking_and_filters(self):
        eng = FeedEngine(self.store)
        spec = {"terms": ["dunk"]}
        eng.update_config({"sources": [spec], "enabled": False})
        key = expand_spec(spec)[0].key
        now = time.time()
        pool = [L(i, 80) for i in range(1, 10)] + [L(50, 30, favs=6), L(51, 79)]
        self.store.upsert_listings(pool, "de", key, from_new_feed=True, baseline=True, now=now - 600)
        eng.refresh_references()
        res = eng.feed({"min_discount": 20, "max_age_h": 24})
        self.assertEqual([d["id"] for d in res["items"]], [50])
        top = res["items"][0]
        self.assertGreater(top["discount_pct"], 50)
        self.assertTrue(top["is_hot"])                     # 6 Likes in 10 Min.
        self.assertEqual(apply_filters(res["items"], {"max_price": 20}), [])

    def test_flame_and_median_range_filters(self):
        eng = FeedEngine(self.store)
        spec = {"terms": ["dunk"]}
        eng.update_config({"sources": [spec], "enabled": False})
        key = expand_spec(spec)[0].key
        now = time.time()
        pool = [L(i, 80) for i in range(1, 10)] + [L(60, 60), L(61, 40), L(62, 10)]
        self.store.upsert_listings(pool, "de", key, from_new_feed=True, baseline=True, now=now - 600)
        self.store.update_details(61, hot=1)          # Vinted-Flamme
        eng.refresh_references()
        ids = lambda f: sorted(d["id"] for d in eng.feed({"max_age_h": 24, **f})["items"])
        # 60 € = 25 %, 40 € = 50 %, 10 € = 87,5 % unter Median 80 €
        self.assertEqual(ids({"min_discount": 20, "max_discount": 60}), [60, 61])
        self.assertEqual(ids({"min_discount": 40}), [61, 62])
        self.assertEqual(ids({"only_flame": True}), [61])
        self.assertEqual(eng.public_status()["flames_24h"], 1)

    def test_flame_under_two_hours_is_pinned_on_top(self):
        eng = FeedEngine(self.store)
        spec = {"terms": ["dunk"]}
        eng.update_config({"sources": [spec], "enabled": False})
        key = expand_spec(spec)[0].key
        now = time.time()
        pool = [L(i, 80) for i in range(1, 10)] + [L(60, 20, favs=8)]
        self.store.upsert_listings(pool, "de", key, from_new_feed=True, baseline=True, now=now - 600)
        self.store.upsert_listings([L(70, 78)], "de", key, from_new_feed=True, baseline=True, now=now - 300)
        self.store.upsert_listings([L(71, 75)], "de", key, from_new_feed=True, baseline=True, now=now - 5400)
        self.store.upsert_listings([L(72, 50)], "de", key, from_new_feed=True, baseline=True, now=now - 4 * 3600)
        for i in (70, 71, 72):
            self.store.update_details(i, hot=1)
        eng.refresh_references()
        for sort in ("score", "discount", "price", "likes", "newest"):
            items = eng.feed({"max_age_h": 24}, sort=sort)["items"]
            order = [d["id"] for d in items]
            # Flamme + unter 2 Std.: 70 (5 Min.) vor 71 (90 Min.), immer ganz oben
            self.assertEqual(order[:2], [70, 71], sort)
            self.assertFalse(items[2]["top"])          # 72 hat Flamme, ist aber 4 Std. alt
        # bei gleichem Preis steht das neuere Inserat weiter oben
        a, b = enrich([dict(self.store.get_listings([1])[1], first_seen=now - 600),
                       dict(self.store.get_listings([2])[2], first_seen=now - 3 * 86400)],
                      Profile(), self.store.id_clock(), now)
        self.assertGreater(a["score"], b["score"])



class TasteTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.eng = FeedEngine(self.store)
        spec = {"terms": ["hemd"]}
        self.eng.update_config({"sources": [spec], "enabled": False, "auto_searches": False})
        self.key = expand_spec(spec)[0].key
        now = time.time()
        rows = [L(1, 40, "Ralph Lauren Polo Hemd blau", "Ralph Lauren", "M"),
                L(2, 40, "Ralph Lauren Polo Hemd weiß", "Ralph Lauren", "M"),
                L(3, 40, "Zara Hemd Leinen beige", "Zara", "M"),
                L(4, 40, "Shein Hemd Leinen beige", "Shein", "M"),
                L(5, 40, "Shein Hemd Leinen weiß", "Shein", "M"),
                L(6, 40, "Lacoste Polo Hemd grün", "Lacoste", "M")]
        self.store.upsert_listings(rows, "de", self.key, from_new_feed=True, baseline=True, now=now - 600)

    def scores(self):
        self.eng.invalidate_profile()
        return {d["id"]: d for d in self.eng.feed({"max_age_h": 24})["items"]}

    def test_similar_to_saved_rises_similar_to_hidden_falls(self):
        before = self.scores()
        self.store.add_event("save", 1)
        self.store.add_event("hide", 4)
        after = self.scores()
        self.assertGreater(after[2]["score"], before[2]["score"])      # wie gemerktes Polo
        self.assertLess(after[5]["score"], before[5]["score"])         # wie ausgeblendetes Shein-Hemd
        self.assertNotIn(4, after)                                     # ausgeblendet
        self.assertTrue(any("ähnlich wie dein gemerkten" in r for r in after[2]["reasons"]))
        self.assertGreater(after[2]["score"], after[3]["score"])

    def test_wrong_size_of_same_kind_ranks_lower(self):
        self.store.upsert_listings([L(20, 40, "Ralph Lauren Polo Hemd rot", "Ralph Lauren", "M"),
                                    L(21, 40, "Ralph Lauren Polo Hemd rot", "Ralph Lauren", "XXL"),
                                    L(22, 40, "Ralph Lauren Polo Hemd rot", "Ralph Lauren", "164")],
                                   "de", self.key, from_new_feed=True, baseline=True, now=time.time() - 600)
        self.store.add_event("save", 1)
        sc = self.scores()
        self.assertGreater(sc[20]["score"], sc[21]["score"] + 3)      # M passt, XXL nicht
        self.assertNotIn(22, sc)                                       # 164 = Kindergröße: ausgeblendet
        shown = {d["id"]: d for d in self.eng.feed({"max_age_h": 24, "hide_kids": False})["items"]}
        self.assertGreater(shown[20]["score"], shown[22]["score"])

    def test_saved_items_become_sources(self):
        self.store.add_event("save", 1)
        self.store.add_event("save", 2)
        self.eng.invalidate_profile()
        specs = self.eng.saved_specs(self.eng.profile())
        self.assertEqual(specs[0], {"brands": ["Ralph Lauren"], "terms": ["polo"]})
        origins = {s.origin for s in self.eng.active_sources()}
        self.assertIn("gemerkt", origins)

    def test_seen_but_ignored_moves_down(self):
        base = self.scores()[3]["score"]
        for k in range(5):
            self.store.record_impressions([3], now=time.time() + k * 700)
        self.assertLess(self.scores()[3]["score"], base)
        unseen = self.eng.feed({"max_age_h": 24, "unseen": True})["items"]
        self.assertNotIn(3, [d["id"] for d in unseen])

    def test_diversify_separates_near_duplicates(self):
        mk = lambda i, t, b, sc: {"id": i, "title": t, "brand": b, "size": "M", "price": 40, "score": sc}
        items = [mk(1, "Nike Dunk Low Panda", "Nike", 90), mk(2, "Nike Dunk Low Panda", "Nike", 89),
                 mk(3, "Nike Dunk Low Panda", "Nike", 88), mk(4, "Carhartt Jacke Detroit", "Carhartt", 85)]
        order = [d["id"] for d in diversify(items)]
        self.assertEqual(order[0], 1)
        self.assertLess(order.index(4), 3)

    def test_newest_depth_parsing(self):
        self.assertEqual(newest_n("neueste_1000"), 1000)
        self.assertIsNone(newest_n("gruendlich"))


if __name__ == "__main__":
    unittest.main()
