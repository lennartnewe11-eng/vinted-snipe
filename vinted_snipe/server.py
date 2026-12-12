"""Kleiner Webserver mit Oberfläche und JSON-API (nur Standardbibliothek)."""

from __future__ import annotations

import json
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .analysis import REFERENCES, AnalysisOptions, analyze
from .scraper import (
    CONDITIONS,
    DOMAINS,
    SearchQuery,
    VintedClient,
    VintedError,
    build_catalog_url,
    query_from_vinted_url,
)

STATIC = Path(__file__).parent / "static"
CACHE_TTL = 120  # Sekunden
MAX_PAGES = 10


class App:
    def __init__(self, delay: float = 1.0):
        self.client = VintedClient(delay=delay)
        self.lock = threading.Lock()
        self.cache: dict[str, tuple[float, list, dict]] = {}

    def fetch(self, query: SearchQuery, pages: int, refresh: bool):
        key = f"{query.cache_key()}|{pages}"
        now = time.time()
        with self.lock:
            hit = self.cache.get(key)
            if hit and not refresh and now - hit[0] < CACHE_TTL:
                return hit
            listings, pagination = self.client.search(query, pages=pages)
            entry = (time.time(), listings, pagination)
            self.cache[key] = entry
            # alte Einträge aufräumen
            for k in [k for k, v in self.cache.items() if now - v[0] > CACHE_TTL * 5]:
                del self.cache[k]
            return entry


def _num(params: dict, key: str) -> float | None:
    v = (params.get(key) or [""])[0].strip().replace(",", ".")
    if not v:
        return None
    try:
        return float(v)
    except ValueError:
        raise ValueError(f"Ungültige Zahl für {key}: {v!r}")


def _flag(params: dict, key: str, default: bool = False) -> bool:
    v = (params.get(key) or [None])[0]
    return default if v is None else v.lower() in ("1", "true", "on", "yes", "ja")


def handle_search(app: App, params: dict) -> dict:
    vinted_url = (params.get("url") or [""])[0].strip()
    if vinted_url:
        query = query_from_vinted_url(vinted_url)
    else:
        query = SearchQuery(
            text=(params.get("q") or [""])[0].strip(),
            domain=(params.get("domain") or ["de"])[0],
            price_from=_num(params, "price_from"),
            price_to=_num(params, "price_to"),
            conditions=[c for c in params.get("cond", []) if c in CONDITIONS],
            order=(params.get("order") or ["newest_first"])[0],
        )
        if query.domain not in DOMAINS:
            raise ValueError(f"Unbekannte Länderseite: {query.domain}")
    if not query.text and not query.extra_params:
        raise ValueError("Bitte einen Suchbegriff oder eine Vinted-Such-URL angeben.")

    pages = int(_num(params, "pages") or 3)
    pages = max(1, min(MAX_PAGES, pages))
    fetched_at, listings, pagination = app.fetch(query, pages, _flag(params, "refresh"))

    opts = AnalysisOptions(
        query_text=query.text,
        match_all_words=_flag(params, "match_all", True),
        exclude_words=[w for w in (params.get("exclude") or [""])[0].split(",") if w.strip()],
        reference=(params.get("reference") or ["median"])[0],
        group_by_condition=_flag(params, "group_cond"),
        min_discount=_num(params, "min_discount") or 30.0,
    )
    result = analyze(listings, opts)
    result.update(
        query={
            "text": query.text,
            "domain": query.domain,
            "conditions": query.conditions,
            "price_from": query.price_from,
            "price_to": query.price_to,
            "order": query.order,
            "pages": pages,
        },
        vinted_url=build_catalog_url(query, 1),
        total_on_vinted=pagination.get("total_entries"),
        fetched_at=int(fetched_at),
    )
    return result


class Handler(BaseHTTPRequestHandler):
    app: App  # wird in serve() gesetzt

    def log_message(self, fmt, *args):  # ruhigere Konsole
        if self.path.startswith("/api/"):
            print(f"[{self.log_date_time_string()}] {fmt % args}")

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, data: dict):
        self._send(code, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif parsed.path == "/api/meta":
            self._json(200, {
                "domains": {k: {"host": h, "currency": c} for k, (h, c) in DOMAINS.items()},
                "conditions": list(CONDITIONS),
                "references": REFERENCES,
                "max_pages": MAX_PAGES,
            })
        elif parsed.path == "/api/search":
            params = urllib.parse.parse_qs(parsed.query)
            try:
                self._json(200, handle_search(self.app, params))
            except ValueError as e:
                self._json(400, {"error": str(e)})
            except VintedError as e:
                self._json(502, {"error": str(e)})
        else:
            self._send(404, b"Not found", "text/plain")


def serve(host: str = "127.0.0.1", port: int = 8000, open_browser: bool = True, delay: float = 1.0):
    Handler.app = App(delay=delay)
    httpd = ThreadingHTTPServer((host, port), Handler)
    url = f"http://{'localhost' if host in ('127.0.0.1', '0.0.0.0') else host}:{port}/"
    print(f"Vinted Snipe läuft auf {url}  (Beenden mit Strg+C)")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nBeendet.")
    finally:
        httpd.server_close()
