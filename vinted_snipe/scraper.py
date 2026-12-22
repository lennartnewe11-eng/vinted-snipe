"""Lädt Suchergebnisse von Vinted.

Vinted rendert die Katalogseite mit Next.js. Die Inserate stecken als JSON im
React-Server-Components-Payload (``self.__next_f.push([1, "..."])``). Dieser
Payload wird hier ausgelesen – eine offizielle API gibt es nicht.
"""

from __future__ import annotations

import gzip
import http.client
import http.cookiejar
import json
import re
import threading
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
    badge: str = ""      # Text des Vinted-Badges (z. B. Flamme = gefragt)
    hot: bool = False    # Vinted zeigt die Flamme ("Fire12")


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
    badge = box.get("badge")
    badge_text, hot = "", False
    if isinstance(badge, dict):
        badge_text = str(badge.get("title") or badge.get("content") or "")
        icon = str(badge.get("icon") or "")
        hot = icon.lower().startswith("fire") or "flame" in icon.lower()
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
        badge=badge_text,
        hot=hot,
    )


RETRIES = 2                 # bei Zeitüberschreitung/Verbindungsabbruch so oft erneut versuchen
RETRY_WAIT = (3.0, 8.0)


class _TransientError(Exception):
    """Vorübergehender Netzwerkfehler – wird automatisch wiederholt."""


class HTTPStatusError(VintedError):
    def __init__(self, msg: str, code: int, retry_after: float = 0.0):
        super().__init__(msg)
        self.code = code
        self.retry_after = retry_after        # Sekunden, falls Vinted das mitteilt


class BlockedError(HTTPStatusError):
    """Vinted lässt den Abruf nicht durch, sondern zeigt eine Browser-Prüfung (Cloudflare „challenge“).

    Das ist keine kurze Bremse wegen zu vieler Anfragen: Solange die Prüfung kommt, bringt erneutes
    Abfragen nichts. Wer sie bekommt, sollte lange pausieren und nur einzeln nachsehen, ob sie weg ist."""

    def __init__(self, url: str = "", code: int = 403):
        super().__init__("Vinted blockiert automatische Abrufe: Statt der Seite kommt eine Browser-Prüfung "
                         f"(Cloudflare, HTTP {code}).", code)
        self.url = url


def is_challenge(code: int, headers, body: bytes | str = b"") -> bool:
    """Ist die Antwort die Browser-Prüfung von Cloudflare (oder DataDome) statt der Seite?

    Normale Seiten enthalten manchmal Cloudflare-Skripte (``/cdn-cgi/challenge-platform/``); bei einer
    Antwort mit Status 200 zählt deshalb nur die kurze Prüfseite selbst."""
    try:
        if (headers.get("cf-mitigated") or "").lower() == "challenge":
            return True
    except AttributeError:
        pass
    if isinstance(body, bytes):
        if body[:2] == b"\x1f\x8b":
            try:
                body = gzip.decompress(body)
            except OSError:
                return False
        body = body[:20000].decode("utf-8", errors="replace")
    text = body[:20000]
    if "Enable JavaScript and cookies to continue" in text and len(body) < 50000:
        return True
    if code in (403, 429, 503):
        return "/cdn-cgi/challenge-platform/" in text or "cf-chl" in text or "captcha-delivery.com" in text
    return False


COOKIE_RETRY = 1800      # nach einem gescheiterten Login 30 Min. ohne Login weiterarbeiten


class VintedClient:
    """Hält Cookies pro Länderseite und lädt Katalogseiten."""

    def __init__(self, delay: float = 1.0, timeout: float = 25.0, cookie: str = "", parallel: int = 3):
        self.delay = delay
        self.timeout = timeout
        self.cookie = cookie.strip()
        self._jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self._jar))
        self._opener.addheaders = [
            ("User-Agent", USER_AGENT),
            ("Accept", "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"),
            ("Accept-Language", "de-DE,de;q=0.9,en;q=0.8"),
            ("Accept-Encoding", "gzip"),       # ~4,5x weniger Daten (3,7 MB -> 0,8 MB je Seite)
        ]
        # Mit Login: eigener Opener ohne Cookie-Speicher, damit nur dein Cookie gesendet wird
        self._login_opener = urllib.request.build_opener()
        self._login_opener.addheaders = list(self._opener.addheaders)
        self.cookie_failed_at = 0.0
        self.cookie_error = ""
        self.on_cookie_change = None      # Rückruf, wenn Vinted den Login erneuert (Set-Cookie)
        self._warmed: set[str] = set()
        self._last_request = 0.0
        self._space = threading.Lock()                 # Abstand zwischen zwei Anfragen
        self._slots = threading.Semaphore(max(1, parallel))   # mehrere Anfragen gleichzeitig
        self._lock = threading.Lock()
        self.requests = 0
        self.bytes = 0

    def _reserve_slot(self) -> None:
        """Hält insgesamt ``delay`` Sekunden Abstand zwischen zwei Anfrage-Starts."""
        with self._space:
            now = time.monotonic()
            start = max(now, self._last_request + self.delay)
            self._last_request = start
        if start > now:
            time.sleep(start - now)

    # ---------- Login (Cookie) ----------
    def login_active(self) -> bool:
        """Cookie eingetragen und nicht gerade als abgelaufen erkannt."""
        return bool(self.cookie) and time.time() - self.cookie_failed_at > COOKIE_RETRY

    def _login_failed(self, why: str) -> None:
        """Erst nach zwei Fehlschlägen in 15 Min. gilt das Login als abgelaufen (ein einzelner kann
        auch eine Bremse von Vinted sein)."""
        now = time.time()
        self._login_fails = [t for t in getattr(self, "_login_fails", []) if now - t < 900] + [now]
        if len(self._login_fails) >= 2:
            self.cookie_failed_at = now
            self.cookie_error = why

    def set_cookie(self, cookie: str) -> None:
        self._login_fails = []
        self.cookie = (cookie or "").strip()
        self.cookie_failed_at = 0.0
        self.cookie_error = ""

    def _merge_set_cookie(self, headers) -> None:
        """Wie ein Browser: von Vinted erneuerte Login-Cookies übernehmen."""
        try:
            new = headers.get_all("Set-Cookie") or []
        except AttributeError:
            return
        if not new or not self.cookie:
            return
        jar = {}
        for part in self.cookie.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                jar[k.strip()] = v.strip()
        changed = False
        for line in new:
            first, *attrs = line.split(";")
            if "=" not in first:
                continue
            k, v = (x.strip() for x in first.split("=", 1))
            if k not in jar:          # nur Cookies erneuern, die zu deinem Login gehören
                continue
            expired = not v or any(a.strip().lower() in ("max-age=0", "max-age=-1") for a in attrs)
            if expired:
                continue              # Löschen übernehmen wir nicht – lieber ohne Login weiter
            if jar[k] != v:
                jar[k] = v
                changed = True
        if changed:
            self.cookie = "; ".join(f"{k}={v}" for k, v in jar.items())
            if self.on_cookie_change:
                self.on_cookie_change(self.cookie)

    def _get(self, url: str, anon: bool = False) -> str:
        login = self.login_active() and not anon
        try:
            return self._get_once(url, login)
        except HTTPStatusError as e:
            if login and e.code in (401, 403) and not isinstance(e, BlockedError):
                # Mit Login abgelehnt: ohne Login versuchen. Klappt das, ist das Cookie abgelaufen.
                html = self._get_once(url, False)
                self._login_failed(f"Vinted lehnt das Login ab (HTTP {e.code}) – Cookie vermutlich abgelaufen")
                return html
            raise

    def _get_once(self, url: str, login: bool) -> str:
        if not login:
            self._warm_up_for(url)
        for attempt in range(RETRIES + 1):
            self._reserve_slot()
            with self._slots:
                with self._lock:
                    self.requests += 1
                try:
                    return self._fetch(url, login)
                except _TransientError as e:
                    if attempt == RETRIES:
                        raise VintedError(str(e)) from e
            time.sleep(RETRY_WAIT[attempt])
        raise AssertionError("unreachable")

    def _warm_up_for(self, url: str) -> None:
        host = urllib.parse.urlparse(url).netloc
        for d, (h, _) in DOMAINS.items():
            if h == host and d not in self._warmed and not url.rstrip("/").endswith(h):
                self._warmed.add(d)
                try:
                    self._fetch(f"https://{h}/", False)      # setzt Sitzungs-Cookies
                except (VintedError, _TransientError):
                    self._warmed.discard(d)

    def _fetch(self, url: str, login: bool | None = None) -> str:
        if login is None:
            login = self.login_active()
        req = urllib.request.Request(url)
        if login:
            # Eigenes Vinted-Login: dann zeigt Vinted u. U. Flamme und Angebots-Hinweise
            req.add_header("Cookie", self.cookie)
        opener = self._login_opener if login else self._opener
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                body = resp.read()
                headers = getattr(resp, "headers", None)
                if login and headers is not None:
                    self._merge_set_cookie(headers)
                if headers is not None and (headers.get("Content-Encoding") or "").lower() == "gzip":
                    body = gzip.decompress(body)
                self.bytes += len(body)
                return body.decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            if e.code in (403, 429, 503):
                try:
                    raw = e.read(65536)
                except Exception:
                    raw = b""
                if is_challenge(e.code, e.headers or {}, raw):
                    raise BlockedError(url, e.code) from e
            if e.code in (403, 429):
                try:
                    wait = float((e.headers or {}).get("Retry-After") or 0)
                except (TypeError, ValueError):
                    wait = 0.0
                raise HTTPStatusError(
                    f"Vinted hat die Anfrage abgelehnt (HTTP {e.code}): zu viele Anfragen.", e.code, wait
                ) from e
            raise HTTPStatusError(f"HTTP {e.code} beim Laden von {url}", e.code) from e
        except urllib.error.URLError as e:
            raise _TransientError(f"Vinted nicht erreichbar: {e.reason}") from e
        except (TimeoutError, ConnectionError, http.client.HTTPException, OSError) as e:
            # z. B. "The read operation timed out" mitten im Herunterladen einer Seite
            raise _TransientError(f"Vinted antwortet nicht (Zeitüberschreitung oder Abbruch: {e})") from e

    def _warm_up(self, domain: str) -> None:
        if domain in self._warmed or self.login_active():
            return
        self._get(f"https://{DOMAINS[domain][0]}/", anon=True)  # setzt Session-Cookies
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

    def fetch_page(self, query: SearchQuery, page: int = 1) -> tuple[list[Listing], dict]:
        self._warm_up(query.domain)
        url = build_catalog_url(query, page)
        login = self.login_active()
        html = self._get(url)
        try:
            return parse_catalog_html(html, query.domain)
        except VintedError:
            if not login:
                raise
            # Mit Login kam keine Trefferliste (z. B. Weiterleitung zur Anmeldung): ohne Login versuchen
            res = parse_catalog_html(self._get(url, anon=True), query.domain)
            self._login_failed("Mit deinem Login liefert Vinted keine Trefferliste mehr – Cookie vermutlich abgelaufen")
            return res

    def fetch_homepage(self, domain: str = "de") -> list[Listing]:
        """Vinteds Empfehlungen von der Startseite (mit Login: deine persönlichen)."""
        return parse_homepage_html(self._get(f"https://{DOMAINS[domain][0]}/"), domain)

    def fetch_item(self, url: str) -> "ItemDetails":
        try:
            html = self._get(url)
        except VintedError as e:
            if not isinstance(e, BlockedError) and ("HTTP 404" in str(e) or "HTTP 410" in str(e)):
                return ItemDetails(gone=True)
            raise
        if is_challenge(200, {}, html[:20000]):
            raise BlockedError(url, 200)
        d = parse_item_html(html)
        if not d.is_item:
            # Keine Inseratsdaten (andere Seite, Prüfseite oder geändertes Format): nie als „noch zu haben“
            # werten – sonst stimmen Verkaufsquoten und Börse nicht mehr.
            raise VintedError("Die Inseratsseite enthielt keine Inseratsdaten (anderes Seitenformat).")
        return d

    def fetch_categories(self, domain: str = "de") -> list[dict]:
        self._warm_up(domain)
        html = self._get(f"https://{DOMAINS[domain][0]}/catalog?order=newest_first")
        return parse_categories(html)


@dataclass
class ItemDetails:
    gone: bool = False
    favourites: int | None = None
    upload_text: str = ""          # z. B. "12 Min." / "1 h"
    demand_text: str = ""          # Vinted-Hinweis bei hoher Nachfrage
    offers: int | None = None      # Zahl der Angebote, falls im Hinweis genannt
    reserved: bool = False
    sold: bool = False             # verkauft: nicht mehr kaufbar, Käufer-Status-Baustein
    can_buy: bool | None = None
    brand_id: str = ""
    category_path: list[str] = field(default_factory=list)
    price: float | None = None     # aktueller (bei verkauften: letzter) Preis laut Inseratsseite
    closed: bool = False           # nicht mehr kaufbar (verkauft, ausgeblendet oder reserviert)
    photo: str = ""                # Hauptfoto (Vorschau 310x430)
    is_item: bool = False          # Seite enthielt Inseratsdaten (Reservierung oder Preis)


_OFFER_NUM_RE = re.compile(r"(\d+)\s*(?:\w+\s+){0,3}?(?:Angebot|offre|offer|oferta|offert|aanbod|ofert)", re.I)


def _bracket_end(text: str, start: int) -> int:
    """Index der schließenden Klammer zu text[start] ('[' oder '{'), Zeichenketten beachtet."""
    open_c = text[start]
    close_c = "]" if open_c == "[" else "}"
    depth, i, in_str = 0, start, False
    while i < len(text):
        ch = text[i]
        if in_str:
            if ch == "\\":
                i += 1
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == open_c:
            depth += 1
        elif ch == close_c:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def parse_homepage_html(html: str, domain: str = "de") -> list[Listing]:
    """Vinteds Startseiten-Feed ("Für dich", mit Login persönlich): die eingebetteten Inserate."""
    text = _rsc_text(html)
    host = DOMAINS[domain][0]
    out: list[Listing] = []
    for m in re.finditer(r'"initialData":\{"blocks":\[', text):
        start = m.end() - 1
        end = _bracket_end(text, start)
        if end < 0:
            continue
        try:
            blocks = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            continue
        for b in blocks:
            if not isinstance(b, dict) or b.get("type") != "item" or not isinstance(b.get("entity"), dict):
                continue
            e = dict(b["entity"])
            pr = e.get("pricingDto") if isinstance(e.get("pricingDto"), dict) else {}
            ask = pr.get("seller_original_asking_price") or pr.get("original_asking_price") or pr.get("order_price") or {}
            if not isinstance(e.get("price"), dict) and ask.get("amount"):
                e["price"] = {"amount": ask["amount"], "currencyCode": ask.get("currency_code") or "EUR"}
            tot = pr.get("total_price") or {}
            if not isinstance(e.get("totalItemPrice"), dict) and tot.get("amount"):
                e["totalItemPrice"] = {"amount": tot["amount"]}
            if isinstance(e.get("url"), str):
                e["url"] = e["url"].split("?")[0]
            for k in ("itemBox", "user"):
                if not isinstance(e.get(k), dict):
                    e[k] = {}
            if not isinstance(e["itemBox"].get("badge"), dict):
                e["itemBox"]["badge"] = None
            l = _to_listing(e, host)
            if l:
                out.append(l)
    return out


def parse_item_html(html: str) -> ItemDetails:
    text = _rsc_text(html)
    d = ItemDetails()
    m = re.search(r'"favourite_count":(\d+)', text)
    if m:
        d.favourites = int(m.group(1))
    m = re.search(r'"code":"upload_date","data":\{"title":"[^"]*","value":"([^"]*)"', text)
    if m:
        d.upload_text = m.group(1)
    m = re.search(r'"is_reserved":(true|false)', text)
    d.reserved = bool(m and m.group(1) == "true")
    if m:
        seg = text[max(0, m.start() - 3000): m.start() + 3000]
        cb = re.search(r'"can_buy":(true|false)', seg)
        if cb:
            d.can_buy = cb.group(1) == "true"
    # Verkauft: Vinted zeigt dann den Baustein "buyer_item_status" und man kann nicht mehr kaufen
    d.sold = d.can_buy is False and not d.reserved and '"name":"buyer_item_status"' in text
    m = re.search(r'"price":\{"amount":"([\d.]+)","currency_code":"\w+"\},"reservation"', text) \
        or re.search(r'"price":\{"amount":"([\d.]+)","currency_code"', text)
    if m:
        d.price = float(m.group(1))
    d.closed = '"is_closed":true' in text or d.can_buy is False
    d.is_item = bool(m) or '"is_reserved":' in text or d.favourites is not None
    # Hauptfoto: zuerst die 310x430-Vorschau des Hauptbilds, sonst das og:image
    m = re.search(r'"is_main":true,"thumbnails":\[.*?"url":"(https://images\d?\.vinted\.net/t/[^"]*?/310x430/[^"]+)"', text[:3_000_000]) \
        or re.search(r'<meta property="og:image" content="([^"]+)"', html)
    if m:
        d.photo = m.group(1).replace("\\u0026", "&").replace("&amp;", "&")
    m = re.search(r'"summary_brand","id":"(\d+)"', text)
    if m:
        d.brand_id = m.group(1)
    m = re.search(r'"breadcrumbs":(\[[^\]]*\])', text)
    if m:
        try:
            d.category_path = [b.get("title", "") for b in json.loads(m.group(1))]
        except json.JSONDecodeError:
            pass
    # Hinweis "gefragt / X Angebote" – Plugin high_demand_signal_info oder Info-Banner
    for name in ("high_demand_signal_info", "info_banner"):
        for pm in re.finditer(r'"name":"%s"' % name, text):
            chunk = text[max(0, pm.start() - 1500): pm.start()]
            start = chunk.rfind('{"data":')
            if start < 0:
                continue
            titles = re.findall(r'"(?:title|body|text|value)":"([^"]{3,300})"', chunk[start:])
            if titles:
                d.demand_text = re.sub(r"<[^>]+>", "", " ".join(titles)).strip()
                break
        if d.demand_text:
            break
    if d.demand_text:
        m = _OFFER_NUM_RE.search(d.demand_text)
        if m:
            d.offers = int(m.group(1))
    return d


def parse_categories(html: str) -> list[dict]:
    """Kategorienbaum als flache Liste: id, title, path, depth, parent."""
    text = _rsc_text(html)
    key = '"catalogTree":'
    i = text.find(key)
    if i < 0:
        raise VintedError("Kategorienbaum nicht gefunden.")
    tree, _ = json.JSONDecoder().raw_decode(text, i + len(key))
    out: list[dict] = []

    def walk(nodes, path, parent, depth):
        for n in nodes:
            p = path + [n["title"]]
            out.append({"id": n["id"], "title": n["title"], "path": " › ".join(p),
                        "depth": depth, "parent": parent})
            walk(n.get("catalogs") or [], p, n["id"], depth + 1)

    walk(tree, [], None, 0)
    return out
