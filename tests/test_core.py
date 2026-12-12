import json
import unittest

from vinted_snipe.analysis import AnalysisOptions, DisplayFilter, analyze, parse_size_list, price_stats
from vinted_snipe.scraper import (
    Listing,
    SearchQuery,
    build_catalog_url,
    parse_catalog_html,
    query_from_vinted_url,
)


def fake_item(i, price, title="Nike Dunk Low", brand="Nike", second="42 · Sehr gut"):
    return {
        "id": i,
        "productItem": {
            "id": i, "title": title, "url": f"/items/{i}-x", "favouriteCount": 2,
            "price": {"amount": f"{price:.2f}", "currencyCode": "EUR"},
            "totalItemPrice": {"amount": f"{price + 1:.2f}", "currencyCode": "EUR"},
            "isPromoted": False, "thumbnailUrl": "https://img/x.webp",
            "user": {"id": 1, "isBusiness": False},
            "itemBox": {"firstLine": brand, "secondLine": second},
        },
    }


def fake_html(items, page=1):
    payload = ('0:["x"]\n1:{"catalog":{"items":{"items":' + json.dumps(items)
               + ',"pagination":{"current_page":%d,"per_page":96,"total_entries":500,"total_pages":6}}}}' % page)
    # Vinted verteilt den Payload auf mehrere push-Aufrufe
    half = len(payload) // 2
    pushes = "".join(
        f"<script>self.__next_f.push([1,{json.dumps(part)}])</script>"
        for part in (payload[:half], payload[half:])
    )
    return f"<html><body>{pushes}</body></html>"


def listing(i, price, title="Nike Dunk Low", condition="Sehr gut", size="42"):
    return Listing(i, title, f"https://www.vinted.de/items/{i}", price, price + 1, "EUR",
                   "Nike", size, condition, 0, False, False, "")


class ParserTest(unittest.TestCase):
    def test_parses_items_and_pagination(self):
        html = fake_html([fake_item(1, 40), fake_item(2, 12.5, second="Neu, mit Etikett")])
        listings, pag = parse_catalog_html(html, "de")
        self.assertEqual(len(listings), 2)
        self.assertEqual(pag["total_entries"], 500)
        a, b = listings
        self.assertEqual(a.price, 40.0)
        self.assertEqual(a.size, "42")
        self.assertEqual(a.condition, "Sehr gut")
        self.assertEqual(a.url, "https://www.vinted.de/items/1-x")
        self.assertEqual(b.size, "")
        self.assertEqual(b.condition, "Neu, mit Etikett")


class UrlTest(unittest.TestCase):
    def test_build_url(self):
        q = SearchQuery(text="nike dunk", price_to=50, conditions=["sehr_gut", "gut"])
        url = build_catalog_url(q, 2)
        self.assertIn("search_text=nike+dunk", url)
        self.assertIn("page=2", url)
        self.assertIn("price_to=50", url)
        self.assertIn("status_ids%5B%5D=2", url)
        self.assertIn("status_ids%5B%5D=3", url)

    def test_parse_vinted_url(self):
        q = query_from_vinted_url(
            "https://www.vinted.fr/catalog?search_text=levis%20501&brand_ids[]=10&status_ids[]=6&page=3&price_to=30")
        self.assertEqual(q.domain, "fr")
        self.assertEqual(q.text, "levis 501")
        self.assertEqual(q.conditions, ["neu_mit_etikett"])
        self.assertEqual(q.price_to, 30)
        self.assertEqual(q.extra_params, {"brand_ids[]": ["10"]})


class AnalysisTest(unittest.TestCase):
    def test_stats(self):
        s = price_stats([10, 20, 30, 40, 1000])
        self.assertEqual(s.median, 30)
        self.assertEqual(s.mean, 220)
        self.assertEqual(s.outliers, 1)
        self.assertEqual(s.mean_clean, 25)

    def test_deals_and_relevance(self):
        items = [listing(i, p) for i, p in enumerate([40, 42, 38, 45, 40, 20, 5], 1)]
        items.append(listing(99, 1, title="Adidas Samba"))  # passt nicht zur Suche
        r = analyze(items, AnalysisOptions(query_text="nike dunk", min_discount=30))
        self.assertEqual(r["relevant"], 7)
        self.assertEqual(r["reference_price"], 40)
        deals = {d["id"] for d in r["items"] if d["is_deal"]}
        self.assertEqual(deals, {6, 7})
        sus = {d["id"] for d in r["items"] if d["suspicious"]}
        self.assertEqual(sus, {7})

    def test_relevance_ignores_apostrophes_and_accents(self):
        items = [listing(1, 20, title="Levi’s 501 Jeans"), listing(2, 20, title="Pull Hermès")]
        self.assertEqual(analyze(items, AnalysisOptions(query_text="levis 501"))["relevant"], 1)
        self.assertEqual(analyze(items, AnalysisOptions(query_text="hermes"))["relevant"], 1)

    def test_reference_per_condition(self):
        items = [listing(i, 100, condition="Neu, mit Etikett") for i in range(10)]
        items += [listing(100 + i, 30, condition="Gut") for i in range(10)]
        items.append(listing(500, 60, condition="Neu, mit Etikett"))
        r = analyze(items, AnalysisOptions(query_text="nike", group_by_condition=True))
        d = next(x for x in r["items"] if x["id"] == 500)
        self.assertEqual(d["reference_price"], 100)
        self.assertTrue(d["is_deal"])

    def test_display_filter_sizes(self):
        self.assertEqual(parse_size_list("38, 38,5; M"), {"38", "38.5", "m"})
        r = analyze([listing(1, 5, size="38"), listing(2, 5, size="38.5"), listing(3, 50, size="38")],
                    AnalysisOptions(query_text="nike"))
        shown = DisplayFilter(only_deals=False, size_contains="38,5").apply(r["items"])
        self.assertEqual([d["id"] for d in shown], [2])


if __name__ == "__main__":
    unittest.main()
