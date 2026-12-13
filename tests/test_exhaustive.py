import random
import statistics
import unittest

from vinted_snipe.exhaustive import CAP, crawl, crawl_newest, weighted_stats
from vinted_snipe.scraper import CONDITIONS, Listing, SearchQuery, VintedError

COND_LABEL = {"neu_mit_etikett": "Neu mit Etikett", "neu_ohne_etikett": "Neu ohne Etikett",
              "sehr_gut": "Sehr gut", "gut": "Gut", "zufriedenstellend": "Zufriedenstellend"}


class FakeVinted:
    """Simuliert Vinted: höchstens 960 Treffer je Suche, neueste zuerst, Preis-/Zustandsfilter."""

    def __init__(self, n, seed=1, newest_cheaper=False):
        rnd = random.Random(seed)
        self.items = []
        for i in range(n):
            price = float(rnd.choice([5, 10, 15, 20, 20, 25, 30, 40, 60, 90, 150]) + rnd.choice([0, 0, 0.5, 2]))
            if newest_cheaper and i > n * 0.9:
                price = 5.0      # die neuesten Inserate sind auffällig billig -> verzerrte Stichprobe
            cond = rnd.choice(list(CONDITIONS))
            self.items.append(Listing(i + 1, "Polo", f"/items/{i + 1}", price, None, "EUR", "Ralph Lauren", "M",
                                      COND_LABEL[cond], 0, False, False, ""))
            self.items[-1].cond_key = cond
        self.requests = 0

    def fetch_page(self, q: SearchQuery, page: int):
        self.requests += 1
        hits = [l for l in self.items
                if (q.price_from is None or l.price >= q.price_from)
                and (q.price_to is None or l.price <= q.price_to)
                and (not q.conditions or l.cond_key in q.conditions)]
        hits.sort(key=lambda l: -getattr(l, "published", l.id))
        total = len(hits)
        capped = hits[:CAP]
        chunk = capped[(page - 1) * 96: page * 96]
        shown = min(total, CAP)
        return chunk, {"total_entries": shown, "total_pages": -(-shown // 96) if shown else 0}


class CrawlTest(unittest.TestCase):
    def test_small_search_is_loaded_completely(self):
        v = FakeVinted(700)
        r = crawl(v, SearchQuery(text="polo"), budget=50)
        self.assertTrue(r.complete)
        self.assertEqual(len(r.listings), 700)
        self.assertEqual(r.population, 700)

    def test_large_search_is_split_beyond_960(self):
        v = FakeVinted(6000)
        r = crawl(v, SearchQuery(text="polo"), budget=200)
        self.assertGreater(len(r.listings), CAP * 3)        # weit mehr als eine normale Suche
        self.assertTrue(r.population_exact)
        self.assertEqual(r.population, 6000)
        self.assertTrue(r.complete)

    def test_weighted_mean_corrects_biased_sample(self):
        v = FakeVinted(8000, newest_cheaper=True)
        true_mean = statistics.fmean(l.price for l in v.items)
        r = crawl(v, SearchQuery(text="polo"), budget=40)        # Budget reicht nicht für alles
        self.assertFalse(r.complete)
        ws = weighted_stats([(l.price, r.weights[l.id]) for l in r.listings])
        newest_only = statistics.fmean(l.price for l in sorted(v.items, key=lambda l: -l.id)[:960])
        self.assertLess(abs(ws["mean"] - true_mean), abs(newest_only - true_mean) / 3)
        self.assertLess(abs(ws["mean"] - true_mean) / true_mean, 0.1)

    def test_cancel_returns_partial_result(self):
        v = FakeVinted(5000)
        calls = {"n": 0}

        def cancelled():
            calls["n"] += 1
            return calls["n"] > 5
        r = crawl(v, SearchQuery(text="polo"), budget=100, cancelled=cancelled)
        self.assertEqual(r.stopped_reason, "abgebrochen")
        self.assertGreater(len(r.listings), 0)


    def test_timeouts_skip_pages_instead_of_crashing(self):
        v = FakeVinted(5000)
        orig = v.fetch_page

        def flaky(q, page):
            if v.requests in (3, 7):
                v.requests += 1
                raise VintedError("Vinted antwortet nicht (Zeitüberschreitung)")
            return orig(q, page)
        v.fetch_page = flaky
        r = crawl(v, SearchQuery(text="polo"), budget=200)
        self.assertEqual(len(r.errors), 2)
        self.assertNotIn(r.stopped_reason, ("fehler", "vinted_bremst"))
        self.assertGreater(len(r.listings), 4000)

    def test_rate_limit_stops_with_partial_result(self):
        v = FakeVinted(5000)
        orig = v.fetch_page

        def limited(q, page):
            if v.requests >= 10:
                raise VintedError("Vinted hat die Anfrage abgelehnt (HTTP 429).")
            return orig(q, page)
        v.fetch_page = limited
        r = crawl(v, SearchQuery(text="polo"), budget=60)
        self.assertEqual(r.stopped_reason, "vinted_bremst")
        self.assertGreater(len(r.listings), 0)


class NewestTest(unittest.TestCase):
    def _true_newest(self, v, n):
        return [l.id for l in sorted(v.items, key=lambda l: -l.id)[:n]]

    def test_newest_below_cap_uses_one_query(self):
        v = FakeVinted(10000)
        r = crawl_newest(v, SearchQuery(text="polo"), 300)
        self.assertEqual([l.id for l in r.listings], self._true_newest(v, 300))
        self.assertTrue(r.complete)
        self.assertLessEqual(r.pages, 5)      # eine Seite mehr bestätigt: nichts Neueres folgt

    def test_newest_beyond_cap_is_exact(self):
        v = FakeVinted(10000)
        for n in (1000, 2500):
            r = crawl_newest(v, SearchQuery(text="polo"), n)
            self.assertEqual([l.id for l in r.listings], self._true_newest(v, n), n)
            self.assertTrue(r.complete)
            self.assertGreaterEqual(r.population, n)
            self.assertTrue(r.population == 10000 if r.population_exact else r.population <= 10000)
            self.assertLess(r.pages, 10000 / 96)       # deutlich weniger als alles zu laden

    def test_newest_respects_matches(self):
        v = FakeVinted(6000)
        for i, l in enumerate(v.items):
            if i % 3 == 0:
                l.title = "Hemd"
        r = crawl_newest(v, SearchQuery(text="polo"), 1200, matches=lambda l: l.title == "Polo")
        want = [l.id for l in sorted(v.items, key=lambda l: -l.id) if l.title == "Polo"][:1200]
        self.assertEqual([l.id for l in r.listings], want)

    def test_newest_with_bumped_and_delayed_listings(self):
        """Vinted sortiert nach Veröffentlichung: alte, hochgeschobene Inserate stehen oben,
        neue erscheinen mit etwas Verzögerung."""
        rnd = random.Random(7)
        v = FakeVinted(20000)
        for l in v.items:
            l.published = l.id + rnd.uniform(0, 40)              # Veröffentlichung kurz nach Upload
            if rnd.random() < 0.15:
                l.published = rnd.uniform(l.id, 20040)           # hochgeschoben
        for n in (300, 1500, 4000):
            r = crawl_newest(v, SearchQuery(text="polo"), n)
            self.assertEqual([l.id for l in r.listings], self._true_newest(v, n), n)
            self.assertTrue(r.complete)


class RetryTest(unittest.TestCase):
    def test_client_retries_read_timeout(self):
        from vinted_snipe import scraper
        c = scraper.VintedClient(delay=0)
        calls = {"n": 0}

        def fake_open(req, timeout=None):
            calls["n"] += 1
            if calls["n"] < 3:
                raise TimeoutError("The read operation timed out")
            class R:
                def __enter__(s): return s
                def __exit__(s, *a): return False
                def read(s): return b"ok"
            return R()
        c._opener.open = fake_open
        old = scraper.RETRY_WAIT
        scraper.RETRY_WAIT = (0, 0)
        try:
            self.assertEqual(c._get("https://www.vinted.de/"), "ok")
            calls["n"] = -10
            with self.assertRaises(scraper.VintedError):
                c._get("https://www.vinted.de/")
        finally:
            scraper.RETRY_WAIT = old


if __name__ == "__main__":
    unittest.main()
