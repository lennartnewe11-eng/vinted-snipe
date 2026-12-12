"""Lädt Suchergebnisse von Vinted.

Vinted rendert die Katalogseite mit Next.js. Die Inserate stecken als JSON im
React-Server-Components-Payload (``self.__next_f.push([1, "..."])``). Dieser
Payload wird hier ausgelesen – eine offizielle API gibt es nicht.
"""

from __future__ import annotations

import http.cookiejar
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)

# Länderseite -> (Domain, Währung)
DOMAINS: dict[str, tuple[str, str]] = {
    "de": ("www.vinted.de", "EUR"),
    "at": ("www.vinted.at", "EUR"),
    "fr": ("www.vinted.fr", "EUR"),
    "it": ("www.vinted.it", "EUR"),
    "es": ("www.vinted.es", "EUR"),
    "nl": ("www.vinted.nl", "EUR"),
    "be": ("www.vinted.be", "EUR"),
    "lu": ("www.vinted.lu", "EUR"),
    "pt": ("www.vinted.pt", "EUR"),
    "pl": ("www.vinted.pl", "PLN"),
    "cz": ("www.vinted.cz", "CZK"),
    "uk": ("www.vinted.co.uk", "GBP"),
}

# Vinted-Zustands-IDs (status_ids[])
CONDITIONS: dict[str, int] = {
    "neu_mit_etikett": 6,
    "neu_ohne_etikett": 1,
    "sehr_gut": 2,
    "gut": 3,
    "zufriedenstellend": 4,
}

SORT_ORDERS = {"newest_first", "relevance"}
PER_PAGE = 96

_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')
_ITEMS_KEY = '"items":{"items":'
_PAGINATION_KEY = '"pagination":'


class VintedError(RuntimeError):
    """Vinted war nicht erreichbar oder die Seite hatte ein unbekanntes Format."""


@dataclass
class Listing:
    id: int
    title: str
    url: str
    price: float
    total_price: float | None
    currency: str
    brand: str
    size: str
    condition: str
    favourites: int
    promoted: bool
    business_seller: bool
    image: str


@dataclass
class SearchQuery:
    text: str = ""
    domain: str = "de"
    price_from: float | None = None
    price_to: float | None = None
    conditions: list[str] = field(default_factory=list)
    order: str = "newest_first"
    # Weitere Vinted-Filter als rohe URL-Parameter, z. B. {"catalog[]": ["1231"]}
    extra_params: dict[str, list[str]] = field(default_factory=dict)

    def cache_key(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)


def query_from_vinted_url(url: str) -> SearchQuery:
    """Übernimmt eine kopierte Vinted-Such-URL (inkl. aller Filter)."""
    parsed = urllib.parse.urlparse(url.strip())
    host = parsed.netloc.lower()
    domain = next((k for k, (h, _) in DOMAINS.items() if h == host or h[4:] == host), None)
    if domain is None:
        raise ValueError(f"Unbekannte Vinted-Domain: {host or url!r}")
    params = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
    q = SearchQuery(domain=domain)
    q.text = params.pop("search_text", [""])[0]
    if "price_from" in params:
        q.price_from = float(params.pop("price_from")[0])
    if "price_to" in params:
        q.price_to = float(params.pop("price_to")[0])
    if "order" in params:
        order = params.pop("order")[0]
        q.order = order if order in SORT_ORDERS else "newest_first"
    status_ids = params.pop("status_ids[]", [])
    by_id = {v: k for k, v in CONDITIONS.items()}
    q.conditions = [by_id[int(s)] for s in status_ids if s.isdigit() and int(s) in by_id]
    for drop in ("page", "currency", "time", "search_id", "search_by_image_uuid"):
        params.pop(drop, None)
    q.extra_params = params
    return q


def build_catalog_url(query: SearchQuery, page: int = 1) -> str:
    host, currency = DOMAINS[query.domain]
    params: list[tuple[str, str]] = []
    if query.text:
        params.append(("search_text", query.text))
    params.append(("page", str(page)))
    params.append(("order", query.order if query.order in SORT_ORDERS else "newest_first"))
    if query.price_from is not None:
        params.append(("price_from", _fmt_num(query.price_from)))
    if query.price_to is not None:
        params.append(("price_to", _fmt_num(query.price_to)))
    if query.price_from is not None or query.price_to is not None:
        params.append(("currency", currency))
    for cond in query.conditions:
        params.append(("status_ids[]", str(CONDITIONS[cond])))
    for key, values in sorted(query.extra_params.items()):
        for v in values:
            params.append((key, v))
    return f"https://{host}/catalog?{urllib.parse.urlencode(params)}"


def _fmt_num(x: float) -> str:
    return str(int(x)) if float(x).is_integer() else f"{x:.2f}"


def _rsc_text(html: str) -> str:
    return "".join(json.loads(chunk) for chunk in _PUSH_RE.findall(html))


def parse_catalog_html(html: str, domain: str = "de") -> tuple[list[Listing], dict]:
    """Liest Inserate und Paginierung aus einer Katalogseite."""
    text = _rsc_text(html)
    start = text.find(_ITEMS_KEY)
    if start < 0:
        raise VintedError(
            "Keine Inserate im Seiteninhalt gefunden – Vinted hat evtl. das Seitenformat "
            "geändert oder die Anfrage blockiert."
        )
    decoder = json.JSONDecoder()
    raw_items, end = decoder.raw_decode(text, start + len(_ITEMS_KEY))
    pagination: dict = {}
    rest = text[end : end + 400]
    p = rest.find(_PAGINATION_KEY)
    if p >= 0:
        try:
            pagination, _ = decoder.raw_decode(rest, p + len(_PAGINATION_KEY))
        except json.JSONDecodeError:
            pagination = {}
    host = DOMAINS.get(domain, DOMAINS["de"])[0]
    listings = [l for l in (_to_listing(r, host) for r in raw_items) if l is not None]
    return listings, pagination


def _to_listing(raw: dict, host: str) -> Listing | None:
    item = raw.get("productItem") or raw
    try:
        price = float(item["price"]["amount"])
    except (KeyError, TypeError, ValueError):
        return None
    box = item.get("itemBox") or {}
    second = [p.strip() for p in str(box.get("secondLine") or "").split("·") if p.strip()]
    condition = second[-1] if second else ""
    size = " · ".join(second[:-1]) if len(second) > 1 else ""
    total = item.get("totalItemPrice") or {}
    try:
        total_price = float(total["amount"])
    except (KeyError, TypeError, ValueError):
        total_price = None
    url = str(item.get("url") or "")
    if url.startswith("/"):
        url = f"https://{host}{url}"
    return Listing(
        id=int(item["id"]),
        title=str(item.get("title") or ""),
        url=url,
        price=price,
        total_price=total_price,
        currency=str(item["price"].get("currencyCode") or ""),
        brand=str(box.get("firstLine") or ""),
        size=size,
        condition=condition,
        favourites=int(item.get("favouriteCount") or 0),
        promoted=bool(item.get("isPromoted")),
        business_seller=bool((item.get("user") or {}).get("isBusiness")),
        image=str(item.get("thumbnailUrl") or ""),
    )


class VintedClient:
    """Hält Cookies pro Länderseite und lädt Katalogseiten."""

    def __init__(self, delay: float = 1.0, timeout: float = 25.0):
        self.delay = delay
        self.timeout = timeout
        self._jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self._jar))
        self._opener.addheaders = [
            ("User-Agent", USER_AGENT),
            ("Accept", "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"),
            ("Accept-Language", "de-DE,de;q=0.9,en;q=0.8"),
        ]
        self._warmed: set[str] = set()
        self._last_request = 0.0

    def _get(self, url: str) -> str:
        wait = self.delay - (time.monotonic() - self._last_request)
        if wait > 0:
            time.sleep(wait)
        self._last_request = time.monotonic()
        try:
            with self._opener.open(url, timeout=self.timeout) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            if e.code in (403, 429):
                raise VintedError(
                    f"Vinted hat die Anfrage abgelehnt (HTTP {e.code}). Kurz warten und "
                    "weniger Seiten laden."
                ) from e
            raise VintedError(f"HTTP {e.code} beim Laden von {url}") from e
        except urllib.error.URLError as e:
            raise VintedError(f"Vinted nicht erreichbar: {e.reason}") from e

    def _warm_up(self, domain: str) -> None:
        if domain in self._warmed:
            return
        self._get(f"https://{DOMAINS[domain][0]}/")  # setzt Session-Cookies
        self._warmed.add(domain)

    def search(self, query: SearchQuery, pages: int = 3) -> tuple[list[Listing], dict]:
        """Lädt bis zu ``pages`` Seiten (je 96 Inserate), ohne Duplikate."""
        if query.domain not in DOMAINS:
            raise ValueError(f"Unbekannte Länderseite: {query.domain}")
        self._warm_up(query.domain)
        seen: set[int] = set()
        results: list[Listing] = []
        pagination: dict = {}
        for page in range(1, max(1, pages) + 1):
            html = self._get(build_catalog_url(query, page))
            listings, pag = parse_catalog_html(html, query.domain)
            if page == 1:
                pagination = pag
            for l in listings:
                if l.id not in seen:
                    seen.add(l.id)
                    results.append(l)
            total_pages = pag.get("total_pages") or 0
            if len(listings) < PER_PAGE or (total_pages and page >= total_pages):
                break
        return results, pagination
