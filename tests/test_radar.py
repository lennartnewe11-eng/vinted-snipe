import json
import random
import time
import unittest

from vinted_snipe.feed import expand_spec
from vinted_snipe.predict import FEATURES, PRIOR, SellModel, brand_sell_rates, sell_label
from vinted_snipe.radar import PICKS_KEY, RadarEngine, SourceClock, disappeared
from vinted_snipe.scraper import ItemDetails, Listing, parse_homepage_html, parse_item_html
from vinted_snipe.store import Store


def L(i, price, title="Nike Dunk Low Panda", brand="Nike", favs=0):
    return Listing(i, title, f"https://www.vinted.de/items/{i}", price, price + 1, "EUR", brand, "42",
                   "Sehr gut", favs, False, False, "")


def rsc_page(payload: str) -> str:
    return f"<script>self.__next_f.push([1,{json.dumps(payload)}])</script>"


class FakeClient:
    """Simuliert Vinteds "Neueste"-Liste: neueste zuerst, 96 pro Seite."""

    def __init__(self):
        self.items: list[Listing] = []
        self.sold: set[int] = set()
        self.picks: list[Listing] = []
        self.requests = 0
        self.cookie = ""
        self.delay = 0
        self.item_calls: list[str] = []

    def fetch_page(self, q, page):
        self.requests += 1
        live = [l for l in self.items if l.id not in self.sold]
        return live[(page - 1) * 96: page * 96], {}

    def fetch_item(self, url):
        self.item_calls.append(url)
        i = int(url.rsplit("/", 1)[1])
        return ItemDetails(sold=i in self.sold, can_buy=i not in self.sold)

    def fetch_homepage(self, domain):
        return list(self.picks)

    def login_active(self):
        return bool(self.cookie)


class ClockTest(unittest.TestCase):
    def test_learns_period_and_polls_sparingly_around_refresh(self):
        c = SourceClock()
        self.assertTrue(c.due(0))
        c.seen(0, changed=False)
        self.assertFalse(c.due(10))
        self.assertFalse(c.due(31))
        self.assertTrue(c.due(46))                 # Takt unbekannt: alle 45 s
        c.seen(100, changed=True)                  # erste Erneuerung (Lücke > 20 s: etwas davor ansetzen)
        self.assertEqual(c.last_change, 92)
        c.seen(229, changed=False)
        c.seen(235, changed=True)                  # zwischen 229 und 235 erneuert -> 232
        self.assertEqual(c.last_change, 232)
        self.assertAlmostEqual(c.period, 0.75 * 125 + 0.25 * 140)
        exp = 232 + c.period
        self.assertFalse(c.due(exp - 30))          # weit vor der Erneuerung: kein Abruf
        self.assertTrue(c.due(exp - 0.5))          # kurz davor
        c.seen(exp - 0.5, changed=False)
        self.assertFalse(c.due(exp + 3))
        self.assertTrue(c.due(exp + 8))            # danach alle 8 s
        # eine verpasste Erneuerung (Lücke = 2 Takte) verfälscht den Takt nicht
        p = c.period
        c.last_poll = 0
        c.seen(c.last_change + 2 * p, changed=True)
        self.assertLess(abs(c.period - p), 2)

    def test_about_two_polls_per_refresh(self):
        c = SourceClock()
        polls, t, refresh = 0, 0.0, 50.0
        last_seen_refresh = -1
        while t < 3600:
            if c.due(t):
                polls += 1
                n = int((t - refresh) // 125) if t >= refresh else -1
                c.seen(t, changed=n > last_seen_refresh)
                last_seen_refresh = max(last_seen_refresh, n)
            t += 1
        self.assertLess(polls / (3600 / 125), 2.6)

    def test_quiet_source_stops_after_three_polls(self):
        c = SourceClock()
        c.seen(0, changed=False)
        c.seen(100, changed=True)
        c.seen(222, changed=False)
        c.seen(228, changed=True)                  # Takt bekannt, danach kommt nichts Neues mehr
        polls, t = 0, 230.0
        while t < 230 + 10 * 125:
            if c.due(t):
                polls += 1
                c.seen(t, changed=False)
            t += 1
        self.assertLessEqual(polls, 10 * 3 + 1)     # höchstens 3 pro Erneuerung, nicht 8
        self.assertGreaterEqual(polls, 10 * 2)      # aber jede Erneuerung wird geprüft


class DisappearedTest(unittest.TestCase):
    def test_detects_removed_item_inside_window(self):
        prev = list(range(100, 0, -1))             # 100 … 1, neueste zuerst
        cur = [103, 102, 101] + [i for i in prev if i != 90][:97]
        self.assertEqual(disappeared(prev, cur), [90])

    def test_items_pushed_out_at_the_end_are_not_sold(self):
        prev = list(range(100, 0, -1))
        cur = list(range(110, 100, -1)) + prev[:90]          # 10 neue schieben 10 alte heraus
        self.assertEqual(disappeared(prev, cur), [])


class ParserTest(unittest.TestCase):
    def test_sold_flag(self):
        sold = '{"item":{"id":1,"is_reserved":false,"can_buy":false}},{"name":"buyer_item_status","data":{}}'
        live = '{"item":{"id":1,"is_reserved":false,"can_buy":true}}'
        self.assertTrue(parse_item_html(rsc_page(sold)).sold)
        self.assertFalse(parse_item_html(rsc_page(live)).sold)
        reserved = '{"item":{"id":1,"is_reserved":true,"can_buy":false}},{"name":"buyer_item_status"}'
        d = parse_item_html(rsc_page(reserved))
        self.assertTrue(d.reserved)
        self.assertFalse(d.sold)

    def test_homepage_picks(self):
        entity = {"id": 77, "title": "Carhartt Jacke", "url": "/items/77-carhartt?ref=home", "price": "$undefined",
                  "pricingDto": {"seller_original_asking_price": {"amount": "35.0", "currency_code": "EUR"},
                                 "total_price": {"amount": "37.5"}},
                  "itemBox": {"firstLine": "Carhartt", "secondLine": "L · Sehr gut", "badge": "$undefined"},
                  "favouriteCount": 4, "user": "$undefined"}
        payload = '"initialData":{"blocks":' + json.dumps(
            [{"type": "item", "entity": entity}, {"type": "banner", "entity": {}}]) + ',"nextPageToken":"x"}'
        got = parse_homepage_html(rsc_page(payload), "de")
        self.assertEqual(len(got), 1)
        l = got[0]
        self.assertEqual((l.id, l.price, l.total_price, l.brand, l.size, l.condition, l.favourites),
                         (77, 35.0, 37.5, "Carhartt", "L", "Sehr gut", 4))
        self.assertEqual(l.url, "https://www.vinted.de/items/77-carhartt")


class ModelTest(unittest.TestCase):
    def test_prior_ranks_bargains_and_demand_higher(self):
        m = SellModel()
        base = {"discount_pct": 0, "likes_per_hour": 0, "favs": 0, "age_min": 5, "price": 30}
        hot = dict(base, discount_pct=40, likes_per_hour=12, favs=3)
        from vinted_snipe.predict import features
        self.assertGreater(m.predict(features(hot, {}, 0.25)), m.predict(features(base, {}, 0.25)) + 0.2)
        self.assertEqual(sell_label(0.7), "sehr wahrscheinlich schnell weg")

    def test_learns_from_outcomes(self):
        rnd = random.Random(1)
        m = SellModel()
        i_promo = FEATURES.index("promoted")
        for _ in range(600):
            x = [rnd.random() for _ in FEATURES]
            x[0] = 1.0
            x[i_promo] = float(rnd.random() < 0.5)
            m.update(x, 1 if x[i_promo] else 0)       # Gesetz der Simulation: nur "promoted" verkauft sich
        self.assertGreater(m.w[i_promo], PRIOR["promoted"] + 2)
        s = m.summary()
        self.assertEqual(s["observations"], 600)
        self.assertGreater(s["accuracy"], 0.8)
        restored = SellModel.from_state(m.to_state())
        self.assertEqual(restored.w, m.w)

    def test_brand_rates_are_shrunk(self):
        rates, base = brand_sell_rates([("Nike", 1)] * 20 + [("Zara", 0)] * 20 + [("Rare", 1)])
        self.assertGreater(rates["nike"], 0.7)
        self.assertLess(rates["zara"], 0.2)
        self.assertLess(rates["rare"], rates["nike"])        # ein einzelner Verkauf zählt wenig


class RadarTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.eng = RadarEngine(self.store)
        self.fake = FakeClient()
        self.eng.client = self.fake
        spec = {"terms": ["dunk"]}
        self.eng.update_config({"sources": [spec], "enabled": False, "auto_searches": False})
        self.sq = expand_spec(spec)[0]

    def test_poll_marks_disappeared_as_gone_and_confirms_sale(self):
        self.fake.items = [L(i, 80) for i in range(300, 100, -1)]
        self.eng.poll_source(self.sq)
        self.fake.items = [L(i, 80) for i in range(303, 300, -1)] + self.fake.items
        self.fake.sold = {290}
        self.eng.poll_source(self.sq)
        row = self.store.get_listings([290])[290]
        self.assertEqual(row["sold_state"], "weg")
        self.assertIsNotNone(row["gone_at"])
        # nach 2,5 Min. bestätigt die Inseratsseite den Verkauf
        with self.store.lock:
            self.store._db.execute("UPDATE listings SET gone_at=? WHERE id=290", (time.time() - 200,))
        self.eng._confirm_gone()
        self.assertEqual(self.store.get_listings([290])[290]["sold_state"], "verkauft")
        # wieder aufgetaucht (z. B. Kauf abgebrochen): Zustand wird zurückgesetzt
        self.store.upsert_listings([L(290, 80)], "de", self.sq.key, from_new_feed=True, baseline=True)
        self.assertIsNone(self.store.get_listings([290])[290]["sold_state"])

    def test_feed2_ranks_and_shows_missed(self):
        now = time.time()
        pool = [L(i, 80) for i in range(1, 12)] + [L(50, 35, favs=6), L(51, 78), L(52, 40)]
        self.store.upsert_listings(pool, "de", self.sq.key, from_new_feed=True, baseline=True, now=now - 600)
        self.store.mark_gone([52], now - 60)
        self.eng.refresh_references()
        res = self.eng.feed2({})
        ids = [d["id"] for d in res["items"]]
        self.assertEqual(ids[0], 50)                       # günstig + viele Likes = schnell weg
        self.assertNotIn(51, ids)                          # kein Deal: ausgeblendet
        self.assertGreater(res["items"][0]["p_fast"], 0.3)
        self.assertEqual([d["id"] for d in res["missed"]], [52])
        self.assertIn("sold_after_min", res["missed"][0])
        everything = self.eng.feed2({"deals_only": False})
        self.assertIn(51, [d["id"] for d in everything["items"]])

    def test_observations_are_labeled_and_model_learns(self):
        now = time.time()
        self.store.upsert_listings([L(1, 30), L(2, 30)], "de", self.sq.key, from_new_feed=True,
                                   baseline=True, now=now - 120)
        self.eng._record_observations()
        self.assertEqual(self.store.observed_ids([1, 2]), {1, 2})
        # schon nach 2 Min. verkauft: wird trotzdem erst nach Ablauf der Stunde gelernt
        self.store.mark_gone([1], now - 60)
        self.store.set_sold_state(1, "verkauft")
        self.eng._resolve_observations(item_checks=True)
        self.assertEqual(self.eng.model.n, 0)
        # eine Stunde später: 1 verkauft, 2 noch da
        with self.store.lock:
            self.store._db.execute("UPDATE observations SET ts=ts-3700")
        self.fake.sold = {1}
        self.eng._resolve_observations(item_checks=True)
        self.assertEqual(self.eng.model.n, 2)
        labels = {o["listing_id"]: o["label"] for o in self.store._db.execute(
            "SELECT listing_id, label FROM observations").fetchall()}
        self.assertEqual(labels, {1: 1, 2: 0})
        self.assertEqual(self.store.get_listings([1])[1]["sold_state"], "verkauft")
        self.assertIsNotNone(self.store.get_setting("sell_model"))

    def test_picks_enter_feed_and_profile(self):
        self.fake.picks = [L(900, 20, "Carhartt Detroit Jacket", "Carhartt")]
        self.eng.poll_picks()
        row = self.store.get_listings([900])[900]
        self.assertEqual(row["pick"], 1)
        self.assertIn(PICKS_KEY, row["sources"])
        prof = self.eng.profile()
        self.assertGreater(prof.score(vars(L(901, 20, "Carhartt Detroit Jacket", "Carhartt")))[0], 0)
        res = self.eng.feed2({"deals_only": False})
        self.assertIn("Vinted-Empfehlung", res["items"][0]["source_labels"])


if __name__ == "__main__":
    unittest.main()


class ExploreTest(unittest.TestCase):
    def test_matching_accepts_translations(self):
        sq = expand_spec({"brands": ["Ralph Lauren"], "terms": ["pullover"]})[0]
        self.assertTrue(sq.matches("Pull col rond Ralph Lauren", "Ralph Lauren"))
        self.assertTrue(sq.matches("Maglione Ralph Lauren", "Ralph Lauren"))
        self.assertFalse(sq.matches("Chemise Ralph Lauren", "Ralph Lauren"))
        self.assertFalse(sq.matches("Pullman Bus Ralph", "Ralph Lauren"))      # nur die Marke reicht nicht

    def test_candidates(self):
        from vinted_snipe.explore import candidates
        from vinted_snipe.profile import Profile
        own = expand_spec({"brands": ["Ralph Lauren"], "terms": ["pullover"]}, "suche")
        titles = ["Pull Ralph Lauren"] * 5 + ["Maglione Ralph Lauren"] * 3 + ["Trui Ralph Lauren"]
        prof = Profile(brands={"carhartt": 1.0}, brand_names={"carhartt": "Carhartt"})
        got = {f.sq.label: f.kind for f in candidates(own, prof, titles, "de", set())}
        self.assertEqual(got.get("Ralph Lauren pull"), "uebersetzung")      # häufigste Übersetzung
        self.assertEqual(got.get("Ralph Lauren maglione"), "uebersetzung")
        self.assertEqual(got.get("Tommy Hilfiger pullover"), "marke")
        self.assertEqual(got.get("Ralph Lauren"), "breiter")
        self.assertEqual(got.get("Carhartt pullover"), "geschmack")
        # mit einer reinen Marken-Suche "Ralph Lauren" sind Übersetzungen dieser Marke überflüssig
        own2 = own + expand_spec({"brands": ["Ralph Lauren"]}, "suche")
        labels = {f.sq.label for f in candidates(own2, prof, titles, "de", set())}
        self.assertNotIn("Ralph Lauren pull", labels)
        self.assertIn("Tommy Hilfiger pullover", labels)
        blocked = {f.sq.key for f in candidates(own, prof, titles, "de", set()) if f.sq.label == "Ralph Lauren pull"}
        self.assertNotIn("Ralph Lauren pull", {f.sq.label for f in candidates(own, prof, titles, "de", blocked)})

    def test_explorer_prefers_productive_fillers_but_tries_new_ones(self):
        from vinted_snipe.explore import Explorer, Filler
        mk = lambda t: Filler(expand_spec({"terms": [t]})[0], "marke", "")
        a, b, c = mk("a"), mk("b"), mk("c")
        ex = Explorer()
        ex.set_candidates([a, b, c])
        t = 1000.0
        for i in range(10):
            ex.polled(a.sq.key, 5, t - 3000 + i)
            ex.polled(b.sq.key, 5, t - 3000 + i)
        ex.set_good({a.sq.key: 8.0, b.sq.key: 0.0}, {})
        self.assertEqual(ex.next(t, set()).sq.key, c.sq.key)          # noch nie probiert
        ex.polled(c.sq.key, 0, t)
        self.assertEqual(ex.next(t, set()).sq.key, a.sq.key)          # c gerade abgefragt; a bringt mehr als b
        self.assertIsNone(ex.next(t, {a.sq.key, b.sq.key}))
        state = Explorer(ex.state(t))
        self.assertEqual(len(state.stats[a.sq.key].polls), 10)


class ScanTest(unittest.TestCase):
    def test_radar_scans_own_searches_and_fills_gaps_within_budget(self):
        store = Store(":memory:")
        eng = RadarEngine(store)
        fake = FakeClient()
        fake.items = [L(i, 40, "Pull Ralph Lauren", "Ralph Lauren") for i in range(500, 400, -1)]
        eng.client = fake
        eng.brand_id = lambda name, domain: None
        eng.update_config({"sources": [{"brands": ["Ralph Lauren"], "terms": ["pullover"]}],
                           "auto_searches": False, "scan_rate": 40})
        eng.pool.shutdown(wait=True)

        class Inline:        # Aufträge sofort ausführen statt im Thread
            def submit(self, fn):
                fn()
        eng.pool = Inline()
        eng._tick()
        own_key = eng.active_sources()[0].key
        self.assertIn(own_key, eng.own_polls)
        fillers = eng.explorer.summary(time.time())
        self.assertTrue(any(f["kind"] == "uebersetzung" for f in fillers))
        self.assertGreater(sum(f["polls"] for f in fillers), 0)            # Lücken genutzt
        # eigene Suche hat Vorrang; über dem Tempo-Limit werden keine Lückenfüller mehr gestartet
        before = fake.requests
        eng._req_hist = [(time.time() - 60, fake.requests - 100)]
        eng.clocks[own_key].force = False
        eng._tick()
        self.assertEqual(fake.requests, before)
        res = eng.feed2({"deals_only": False})
        self.assertTrue(res["items"])
        self.assertTrue(any(l.startswith("passend: ") or l == "Ralph Lauren pullover"
                            for d in res["items"] for l in d["source_labels"]))
        ov = eng.scan_overview()
        self.assertEqual(ov["own"][0]["label"], "Ralph Lauren pullover")
        key = ov["fillers"][0]["key"]
        eng.block_filler(key)
        eng.refresh_fillers()
        self.assertNotIn(key, eng.explorer.fillers)


class LoginFallbackTest(unittest.TestCase):
    """Abgelaufenes Vinted-Cookie: ohne Login weiterscannen statt bei jeder Anfrage zu scheitern."""

    def client(self, responses):
        from vinted_snipe import scraper
        c = scraper.VintedClient(delay=0, cookie="session=alt; access_token_web=abc")
        calls = []

        def fake_fetch(url, login=None):
            login = c.login_active() if login is None else login
            calls.append(login)
            r = responses(url, login)
            if isinstance(r, Exception):
                raise r
            return r
        c._fetch = fake_fetch
        c._warmed = {"de"}
        return c, calls

    def test_rejected_login_falls_back_and_remembers(self):
        from vinted_snipe.scraper import HTTPStatusError, SearchQuery
        ok = "<html>ok</html>"
        c, calls = self.client(lambda url, login: HTTPStatusError("abgelehnt", 403) if login else ok)
        self.assertEqual(c._get("https://www.vinted.de/catalog"), ok)
        self.assertEqual(calls, [True, False])
        self.assertTrue(c.login_active())                   # ein Fehlschlag kann auch Bremse sein
        c._get("https://www.vinted.de/catalog")
        self.assertFalse(c.login_active())                  # zweiter: Login gilt als abgelaufen
        self.assertIn("abgelaufen", c.cookie_error)
        c._get("https://www.vinted.de/catalog")
        self.assertEqual(calls[-1], False)                  # danach gleich ohne Login
        c.set_cookie("session=neu")
        self.assertTrue(c.login_active())                   # neues Cookie: wieder mit Login

    def test_login_page_without_items_falls_back(self):
        from vinted_snipe.scraper import SearchQuery
        import vinted_snipe.scraper as sc
        good = sc.parse_catalog_html
        listing_html = "ITEMS"

        def fake_parse(html, domain="de"):
            if html != listing_html:
                raise sc.VintedError("Keine Inserate im Seiteninhalt gefunden")
            return [L(1, 10)], {}
        sc.parse_catalog_html = fake_parse
        try:
            c, calls = self.client(lambda url, login: "<html>Anmelden</html>" if login else listing_html)
            items, _ = c.fetch_page(SearchQuery(text="x"), 1)
            c.fetch_page(SearchQuery(text="x"), 1)
        finally:
            sc.parse_catalog_html = good
        self.assertEqual([l.id for l in items], [1])
        self.assertFalse(c.login_active())

    def test_refreshed_cookies_are_kept(self):
        from vinted_snipe.scraper import VintedClient

        class H:
            def get_all(self, name):
                return ["access_token_web=neu; Path=/; HttpOnly", "fremd=1; Path=/", "session=; Max-Age=0"]
        c = VintedClient(cookie="session=alt; access_token_web=abc")
        got = []
        c.on_cookie_change = got.append
        c._merge_set_cookie(H())
        self.assertEqual(c.cookie, "session=alt; access_token_web=neu")
        self.assertEqual(got, [c.cookie])


class BackoffTest(unittest.TestCase):
    def test_pauses_everything_when_vinted_throttles(self):
        from vinted_snipe.scraper import HTTPStatusError
        eng = RadarEngine(Store(":memory:"))
        fake = FakeClient()
        eng.client = fake
        eng.brand_id = lambda name, domain: None
        eng.update_config({"sources": [{"terms": ["hemd"]}], "auto_searches": False})
        eng.pool.shutdown(wait=True)

        class Inline:
            def submit(self, fn):
                fn()
        eng.pool = Inline()

        def throttled(q, page):
            fake.requests += 1
            raise HTTPStatusError("Vinted hat die Anfrage abgelehnt (HTTP 429).", 429)
        fake.fetch_page = throttled
        eng._tick()
        self.assertGreaterEqual(eng.pause_until - time.time(), 50)
        n = fake.requests
        for c in eng.clocks.values():
            c.force = True
        eng._tick()
        self.assertEqual(fake.requests, n)                  # in der Pause keine einzige Anfrage
        self.assertIn("Pause", eng.status["phase"])
        self.assertGreater(eng.pulse()["paused_for"], 0)


class SourcesTest(unittest.TestCase):
    def test_edit_delete_block_and_adopt(self):
        eng = RadarEngine(Store(":memory:"))
        eng.client = FakeClient()
        eng.store.add_event("search", None, {"brands": ["Moncler"], "terms": [], "domain": "de"})
        eng.invalidate_profile()
        ov = eng.sources_overview()
        self.assertEqual([a["label"] for a in ov["auto"]], ["Moncler"])
        # übernehmen & Kategorie "Herren" ergänzen: das automatische Original wird abgewählt
        key = ov["auto"][0]["key"]
        ov = eng.save_source({"brands": ["Moncler"], "categories": [{"id": 5, "title": "Herren"}]},
                             block_keys=[key])
        self.assertEqual(len(ov["manual"]), 1)
        self.assertEqual(ov["auto"], [])
        sq = [s for s in eng.active_sources() if s.origin == "manuell"][0]
        self.assertEqual(sq.query.extra_params, {"catalog[]": ["5"]})
        # bearbeiten
        ov = eng.save_source({"brands": ["Moncler", "Stone Island"], "categories": [{"id": 5, "title": "Herren"}]},
                             index=0)
        self.assertEqual(len(ov["manual"][0]["queries"]), 2)
        with self.assertRaises(ValueError):
            eng.save_source({"brands": [], "terms": []})
        ov = eng.delete_source(0)
        self.assertEqual(ov["manual"], [])
        ov = eng.block_auto(None, clear=True)
        self.assertEqual([a["label"] for a in ov["auto"]], ["Moncler"])
