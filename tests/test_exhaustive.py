import random
import statistics
import unittest

from vinted_snipe.exhaustive import CAP, crawl, weighted_stats
from vinted_snipe.scraper import CONDITIONS, Listing, SearchQuery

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
        hits.sort(key=lambda l: -l.id)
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


if __name__ == "__main__":
    unittest.main()
