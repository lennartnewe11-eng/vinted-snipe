"""Webserver mit Oberfläche und JSON-API (nur Standardbibliothek)."""

from __future__ import annotations

import csv
import io
import json
import signal
import sys
import threading
import time
import urllib.parse
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .feed import DEFAULT_CONFIG, DEPTHS, SORTS
from .insights import overview
from .konten import Konten, konten_path
from .market import MarketEngine
from .mstore import MarketStore, market_db_path
from .paket import PaketCache, build_package
from .radar import RadarEngine
from .scraper import CONDITIONS, DOMAINS, VintedClient, VintedError, query_from_vinted_url
from .store import DEFAULT_DB, Store

STATIC = Path(__file__).parent / "static"


class App:
    def __init__(self, db_path=DEFAULT_DB, delay: float = 1.0, start_feed: bool = True):
        self.store = Store(db_path)
        self.engine = RadarEngine(self.store, delay=delay)
        self._cat_lock = threading.Lock()
        self.jobs: dict[str, dict] = {}
        # Version 3: Markt-Scanner (eigene Datenbank market.db). Er hat einen eigenen Vinted-Zugang,
        # der nie ein Login-Cookie sendet: zehntausende Abrufe am Tag sollen nicht an deinem Konto
        # hängen (Vinteds AGB verbieten automatisierte Abrufe, Folge kann eine Kontosperrung sein).
        # Es läuft immer nur einer von beiden Scannern, damit Vinted nicht bremst.
        self.mstore = MarketStore(market_db_path(db_path))
        self.market = MarketEngine(self.mstore, VintedClient(delay=delay), categories=self.categories)
        self.mode = self.mstore.get_setting("mode", "markt")
        self._insights: tuple[float, dict] | None = None
        self.build = ""
        self.wach = None                   # Wachhalter (Mac wach halten), setzt serve()
        # Server-Betrieb: Konten mit Passwort. Ohne Konto läuft alles wie bisher, aber nur lokal.
        self.konten = Konten(konten_path(db_path))
        self.network = False               # True, wenn aus dem Netz erreichbar (setzt serve())
        self.sales_seen = None             # erkannte Verkäufe laut letzter Statusabfrage (für den Ping)
        # Im Netz ohne Konto (z. B. frisch auf der NAS): Einrichtungscode aus dem Protokoll, mit dem man
        # im Browser das erste Admin-Konto anlegt. Ohne den Code kommt niemand hinein.
        self.setup_code: str | None = None
        # Datenpaket für den Sniper der Kunden: wird im Hintergrund gebaut und alle 3 Std. erneuert
        self.paket = PaketCache(self.build_paket)
        if start_feed:
            self.set_mode(self.mode)

    def set_mode(self, mode: str) -> dict:
        if mode not in ("markt", "radar"):
            raise ValueError("Unbekannter Modus")
        self.mode = mode
        self.mstore.set_setting("mode", mode)
        if mode == "markt":
            self.engine.stop()
            self.market.start()
        else:
            self.market.stop()
            self.engine.start()
        return {"mode": mode}

    def build_paket(self) -> dict:
        mk = self.market
        return build_package(self.mstore, mk.boerse, mk.brand_ids, offer=mk.config.get("offer_discount", "auto"),
                             ship_in=float(mk.config.get("ship_in", 4.5)), domain=mk.config.get("domain", "de"))

    def insights(self) -> dict:
        now = time.time()
        if self._insights and now - self._insights[0] < 60:
            return self._insights[1]
        from .market import _host
        data = overview(self.mstore, self.market.segments, now, host="www." + _host(self.market.config["domain"]),
                        offer=self.market.config.get("offer_discount", "auto"))
        data["accuracy"] = self.market.index.accuracy
        data["ratio"] = round(self.market.index.ratio_all, 2)
        self._insights = (now, data)
        return data

    def start_search(self, spec: dict, depth: str) -> str:
        """Startet eine Suche im Hintergrund; Fortschritt über /api/search/status."""
        for j in self.jobs.values():
            if j["status"] == "running":
                j["cancel"] = True        # nur eine Suche gleichzeitig
        job_id = uuid.uuid4().hex[:10]
        job = {"id": job_id, "status": "running", "progress": {}, "result": None, "error": None,
               "cancel": False, "started": time.time()}
        self.jobs[job_id] = job

        def work():
            try:
                job["result"] = self.engine.search(
                    spec, depth=depth, progress=lambda p: job.__setitem__("progress", p),
                    cancelled=lambda: job["cancel"])
                job["status"] = "done"
            except (ValueError, VintedError) as e:
                job["error"], job["status"] = str(e), "error"
            except Exception as e:   # unerwartet: trotzdem melden
                job["error"], job["status"] = f"Interner Fehler: {e}", "error"
                raise
        threading.Thread(target=work, name=f"search-{job_id}", daemon=True).start()
        # alte Jobs aufräumen
        for k in [k for k, j in self.jobs.items() if time.time() - j["started"] > 3600]:
            del self.jobs[k]
        return job_id

    def categories(self, domain: str) -> list[dict]:
        key = f"categories:{domain}"
        with self._cat_lock:
            cached = self.store.get_setting(key)
            if cached and time.time() - cached["ts"] < 7 * 86400:
                return cached["items"]
            items = self.market.client.fetch_categories(domain)      # ohne Login
            self.store.set_setting(key, {"ts": time.time(), "items": items})
            return items


def _catalog_url(q) -> str:
    from .scraper import build_catalog_url
    return build_catalog_url(q, 1)


def _filters(params: dict) -> dict:
    g = lambda k: (params.get(k) or [""])[0]
    return {
        "min_discount": g("min_discount"),
        "max_discount": g("max_discount"),
        "max_age_h": g("max_age_h") or 24,
        "max_price": g("max_price"),
        "min_likes": g("min_likes"),
        "sizes": g("sizes"),
        "conditions": [c for c in params.get("cond", []) if c in CONDITIONS],
        "only_hot": g("only_hot") in ("1", "true"),
        "only_flame": g("only_flame") in ("1", "true"),
        "unseen": g("unseen") in ("1", "true"),
        "mark_seen": g("mark_seen") in ("1", "true"),
        "hide_business": g("hide_business") in ("1", "true"),
        "hide_promoted": g("hide_promoted") in ("1", "true"),
        "hide_pushed": g("hide_pushed") in ("1", "true"),
        "hide_suspicious": g("hide_suspicious") in ("1", "true"),
    }


def _public_config(cfg: dict) -> dict:
    out = dict(cfg)
    out["cookie"] = bool(cfg.get("cookie"))   # Cookie nie zurückgeben
    return out


# Ohne Anmeldung erreichbar
PUBLIC_GET = {"/login", "/api/v3/ping"}
PUBLIC_POST = {"/api/v3/login", "/api/v3/logout"}
# Was Kunden dürfen (alles andere nur Admins): lesen, Deal-Runden, eigene Nischen, eigenes Passwort
KUNDE_GET = {"/", "/markt.html", "/api/v3/deals", "/api/v3/deals/round", "/api/v3/pulse", "/api/v3/market",
             "/api/v3/boerse", "/api/v3/boerse/panel", "/api/v3/boerse/families", "/api/v3/boerse/detail",
             "/api/v3/nischen", "/api/v3/nischen/detail", "/api/v3/nischen/kategorien",
             "/api/v3/nischen/marken", "/api/v3/config", "/api/v3/ich", "/api/v3/segments",
             "/api/v4/paket", "/api/v4/paket/status"}
KUNDE_POST = {"/api/v3/deals/round", "/api/v3/run", "/api/v3/nischen/neu", "/api/v3/nischen/loeschen",
              "/api/v3/nischen/jetzt", "/api/v3/ich/passwort"}
# Einstellungen, die Kunden sehen dürfen (keine Pfade, keine Sicherungen)
KUNDE_CONFIG = ("domain", "min_price", "max_price", "ship_in", "offer_discount", "mode")
COOKIE = "vs_session"


class Handler(BaseHTTPRequestHandler):
    app: App
    user: dict | None = None

    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _paket(self) -> None:
        """Datenpaket für den Sniper: gzip-JSON, mit ETag (unverändert: 304, ohne Daten)."""
        body, etag = self.app.paket.get()
        if body is None:
            err = self.app.paket.error
            self._json(503, {"error": f"Datenpaket konnte nicht erstellt werden: {err}" if err else
                             "Das Datenpaket wird gerade erstellt – bitte in einer Minute erneut versuchen.",
                             "retry": 60})
            return
        if "datei=1" in (urllib.parse.urlparse(self.path).query or ""):
            # zum Speichern als Datei (Browser): gepackt lassen, nicht als Übertragung entpacken
            self.send_response(200)
            self.send_header("Content-Type", "application/gzip")
            self.send_header("Content-Disposition", f'attachment; filename="vinted-paket-{time.strftime("%Y-%m-%d")}.json.gz"')
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        if (self.headers.get("If-None-Match") or "").strip('" ') == etag:
            self.send_response(304)
            self.send_header("ETag", f'"{etag}"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Encoding", "gzip")
        self.send_header("ETag", f'"{etag}"')
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, data):
        self._send(code, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8") or "{}")

    def _run(self, fn):
        try:
            self._json(200, fn())
        except PermissionError as e:
            self._json(403, {"error": str(e)})
        except (ValueError, KeyError, json.JSONDecodeError) as e:
            self._json(400, {"error": str(e)})
        except VintedError as e:
            self._json(502, {"error": str(e)})

    # ---------- Anmeldung und Rechte ----------
    def _token(self) -> str | None:
        from http.cookies import SimpleCookie
        try:
            c = SimpleCookie(self.headers.get("Cookie") or "")
        except Exception:
            return None
        m = c.get(COOKIE)
        return m.value if m else None

    def _client_addr(self) -> str:
        # Über einen Tunnel (z. B. Cloudflare) kommt alles von 127.0.0.1: dann die weitergereichte Adresse
        # – aber nur dann: sonst könnte jeder im Netz die Sperre nach Fehlversuchen mit einer erfundenen
        # Adresse umgehen.
        peer = self.client_address[0]
        if peer not in ("127.0.0.1", "::1"):
            return peer
        fwd = self.headers.get("CF-Connecting-IP") or (self.headers.get("X-Forwarded-For") or "").split(",")[0]
        return fwd.strip() or peer

    def _secure(self) -> bool:
        return (self.headers.get("X-Forwarded-Proto") or "").lower() == "https"

    def _cookie(self, value: str, max_age: int) -> str:
        return (f"{COOKIE}={value}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}"
                + ("; Secure" if self._secure() else ""))

    def _authorize(self, method: str, path: str) -> bool:
        """Darf diese Anfrage durch? Sonst Antwort schicken und False zurückgeben."""
        kt = self.app.konten
        if not kt.count():
            if self.app.network:
                # Im Netz und noch kein Konto: nur die Einrichtung (erstes Admin-Konto mit Code)
                self.user = None
                if (method == "GET" and path in ("/einrichten", "/api/v3/ping")) or \
                        (method == "POST" and path == "/api/v3/einrichten"):
                    return True
                if method == "GET" and not path.startswith("/api/"):
                    self.send_response(302)
                    self.send_header("Location", "/einrichten")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    self._json(401, {"error": "Zuerst einrichten: Admin-Konto anlegen.", "setup": True})
                return False
            # Noch kein Konto, nur auf diesem Rechner: wie bisher ohne Anmeldung
            self.user = {"name": None, "role": "admin", "open": True}
            return True
        if (path in PUBLIC_GET and method == "GET") or (path in PUBLIC_POST and method == "POST"):
            self.user = kt.session(self._token())
            return True
        self.user = kt.session(self._token())
        if not self.user:
            if method == "GET" and not path.startswith("/api/"):
                nxt = urllib.parse.quote(self.path, safe="")
                self.send_response(302)
                self.send_header("Location", f"/login?next={nxt}")
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self._json(401, {"error": "Bitte anmelden.", "login": True})
            return False
        if self.user["role"] == "admin":
            return True
        allowed = KUNDE_GET if method == "GET" else KUNDE_POST
        if path in allowed:
            return True
        if method == "GET" and not path.startswith("/api/"):
            self.send_response(302)
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._json(403, {"error": "Dafür fehlen die Rechte (nur Admin)."})
        return False

    def _same_origin(self) -> bool:
        """Schreibende Anfragen nur von der eigenen Seite (Schutz gegen fremde Webseiten)."""
        origin = self.headers.get("Origin")
        if not origin or origin == "null":
            return origin is None
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or ""
        return urllib.parse.urlparse(origin).netloc.lower() == host.lower()

    def _setup(self) -> None:
        """Erstes Admin-Konto im Netz anlegen – nur mit dem Einrichtungscode aus dem Protokoll."""
        import hmac
        kt = self.app.konten
        addr = self._client_addr()
        try:
            body = self._body()
            if kt.count():
                raise ValueError("Es gibt schon ein Konto – bitte anmelden.")
            wait = kt.locked_for(addr)
            if wait:
                self._json(429, {"error": f"Zu viele Fehlversuche – bitte in {wait} Sekunden erneut versuchen."})
                return
            code = "".join(str(body.get("code") or "").split()).upper()
            if not self.app.setup_code or not hmac.compare_digest(code, self.app.setup_code):
                kt._fails.setdefault(addr, []).append(time.time())
                raise ValueError("Der Einrichtungscode stimmt nicht. Er steht im Protokoll des Containers.")
            user = kt.add(str(body.get("name") or ""), str(body.get("password") or ""), "admin")
            self.app.setup_code = None
            self.app.market.niche.adopt(user["name"])
            token, user = kt.login(user["name"], str(body.get("password") or ""), addr)
        except (ValueError, json.JSONDecodeError) as e:
            self._json(400, {"error": str(e)})
            return
        data = json.dumps({"ok": True, "name": user["name"]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Set-Cookie", self._cookie(token, 30 * 86400))
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _is_kunde(self) -> bool:
        return bool(self.user) and self.user.get("role") == "kunde"

    def _owner(self) -> str | None:
        return self.user.get("name") if self.user else None

    def _ich(self) -> dict:
        u = self.user or {}
        mine = self.app.market.niche.owned(u.get("name")) if u.get("name") else None
        return {"name": u.get("name"), "role": u.get("role"), "auth": not u.get("open"),
                "max_niches": u.get("max_niches"), "niches": len(mine) if mine is not None else None,
                "network": self.app.network, "accounts": self.app.konten.count()}

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(u.query)
        g = lambda k, d="": (params.get(k) or [d])[0]
        if not self._authorize("GET", u.path):
            return
        eng = self.app.engine
        mk = self.app.market
        if u.path == "/einrichten":
            if self.app.konten.count():
                self.send_response(302)
                self.send_header("Location", "/login")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send(200, (STATIC / "einrichten.html").read_bytes(), "text/html; charset=utf-8")
        elif u.path == "/login":
            if self.user and not self.user.get("open"):
                self.send_response(302)
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send(200, (STATIC / "login.html").read_bytes(), "text/html; charset=utf-8")
        elif u.path == "/api/v3/ping":
            # Für „dienst status/start“: läuft hier Vinted Snipe? Ohne Anmeldung, daher nur das Nötigste.
            # Muss sofort antworten (die Abfrage wartet nur 3 s): keine Zählungen in der großen Datenbank,
            # die Zahl der Verkäufe stammt aus der letzten Statusabfrage der Oberfläche.
            self._json(200, {"phase": mk.status.get("phase") or "startet", "rate": mk.status.get("rate", 0),
                             "sales": self.app.sales_seen, "blocked": mk.block_info(),
                             "build": self.app.build, "network": self.app.network,
                             "system": {"dienst": bool((self.app.wach.status() if self.app.wach else {}).get("dienst"))}})
        elif u.path == "/api/v3/ich":
            self._json(200, self._ich())
        elif u.path == "/api/v4/paket":
            self._paket()
        elif u.path == "/api/v4/paket/status":
            self._json(200, self.app.paket.status())
        elif u.path == "/api/v3/nutzer":
            self._json(200, {"users": self.app.konten.list()})
        elif u.path in ("/", "/markt.html"):
            self._send(200, (STATIC / "markt.html").read_bytes(), "text/html; charset=utf-8")
        elif u.path in ("/radar", "/app.html"):
            self._send(200, (STATIC / "app.html").read_bytes(), "text/html; charset=utf-8")
        elif u.path == "/api/v3/deals":
            def run():
                f = {k: g(k) for k in ("max_age_h", "min_profit", "min_roi", "max_buy", "min_conf", "sort",
                                       "new_min", "new_limit", "since")}
                f["roots"] = [r for r in params.get("root", []) if r]
                f["hide_risky"] = g("hide_risky", "1") in ("1", "true")
                f["similar_only"] = g("similar_only", "1") in ("1", "true")
                if g("watch") == "1":          # Seite ist sichtbar: Schwerpunkt neue Inserate
                    mk.watch(roots=f["roots"])
                return mk.deals(f, limit=int(g("limit", "120")))
            self._run(run)
        elif u.path == "/api/v3/deals/round":
            self._run(mk.round_status)
        elif u.path == "/api/v3/pulse":
            def run():
                p = {**mk.pulse(), "mode": self.app.mode, "build": self.app.build,
                     "system": self.app.wach.status() if self.app.wach else {}}
                self.app.sales_seen = p.get("sales")
                if self._is_kunde():           # Rechner-Details gehen Kunden nichts an
                    p["system"] = {}
                    p.pop("login", None)
                return p
            self._run(run)
        elif u.path == "/api/v3/market":
            self._run(self.app.insights)
        elif u.path == "/api/v3/segments":
            self._run(lambda: {"segments": mk.segment_table(), "splits": mk.split_log[-20:]})
        elif u.path == "/api/v3/boerse":
            def run():
                ov = mk.boerse.overview()
                targeted = {q.query.get("ticker"): q for q in list(mk.tq.values()) if q.query}
                return {**ov, "busy": "boerse" in mk.inflight,
                        "targeted": {tid: {"polls": q.polls, "rate": round(q.rate, 2)} for tid, q in targeted.items()}}
            self._run(run)
        elif u.path == "/api/v3/boerse/panel":
            self._run(lambda: mk.panel_overview())
        elif u.path == "/api/v3/boerse/families":
            self._run(lambda: {"families": mk.boerse.family_list()})
        elif u.path == "/api/v3/boerse/detail":
            def run():
                d = mk.boerse.detail(g("id"))
                q = mk.tq.get("t:" + g("id"))
                if q is not None:
                    d["targeted"] = {"text": q.query.get("text"), "polls": q.polls, "items": q.items,
                                     "url": _catalog_url(mk.query_for(q))}
                return d
            self._run(run)
        elif u.path == "/api/v3/nischen":
            self._run(lambda: mk.niche.overview(owner=self._owner() if self._is_kunde() else None,
                                                viewer=self._owner()))
        elif u.path == "/api/v3/nischen/detail":
            def run():
                if self._is_kunde() and not mk.niche.is_owner(g("id"), self._owner()):
                    raise ValueError("Nische nicht gefunden")
                return mk.niche.detail(g("id"))
            self._run(run)
        elif u.path == "/api/v3/nischen/kategorien":
            self._run(lambda: {"cats": mk.niche.find_categories(g("q"))})
        elif u.path == "/api/v3/nischen/marken":
            self._run(lambda: {"brands": mk.niche.find_brands(g("q"))})
        elif u.path == "/api/v3/config":
            cfg = {**mk.config, "mode": self.app.mode, "backup_dir_effective": mk.backup_dir(),
                   "last_backup": mk.backup_info}
            if self._is_kunde():
                cfg = {k: cfg.get(k) for k in KUNDE_CONFIG}
            self._json(200, cfg)
        elif u.path == "/api/v3/export":
            what = g("what", "sales")
            if what not in ("sales", "history"):
                self._json(400, {"error": "unbekannter Export"})
                return
            cols, rows = self.app.mstore.export_rows(what, offer=mk.config.get("offer_discount", "auto"))
            from .market import _host
            host = "www." + _host(mk.config["domain"])
            buf = io.StringIO()
            w = csv.writer(buf, delimiter=";")
            w.writerow(cols + ["link"])
            for r in rows:
                w.writerow(list(r) + [f"https://{host}/items/{r[0]}"])
            data = ("\ufeff" + buf.getvalue()).encode("utf-8")      # BOM: Excel erkennt Umlaute
            name = f"vinted-{'verkaeufe' if what == 'sales' else 'verlauf'}-{time.strftime('%Y-%m-%d')}.csv"
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif u.path in ("/klassisch", "/index.html"):
            self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif u.path == "/api/v2/feed":
            def run():
                f = _filters(params)
                f["max_age_h"] = g("max_age_h") or 3
                f["deals_only"] = g("deals_only", "1") in ("1", "true")
                f["sort"] = g("sort", "score")
                return eng.feed2(f, limit=int(g("limit", "120")))
            self._run(run)
        elif u.path == "/api/v2/pulse":
            self._json(200, eng.pulse())
        elif u.path == "/api/v2/scan":
            self._run(eng.scan_overview)
        elif u.path == "/api/v2/sources":
            self._run(eng.sources_overview)
        elif u.path == "/api/meta":
            self._json(200, {"domains": {k: {"host": h, "currency": c} for k, (h, c) in DOMAINS.items()},
                             "conditions": list(CONDITIONS), "sorts": list(SORTS), "depths": DEPTHS})
        elif u.path == "/api/categories":
            self._run(lambda: self.app.categories(g("domain", "de")))
        elif u.path == "/api/feed":
            self._run(lambda: eng.feed(_filters(params), sort=g("sort", "score")))
        elif u.path == "/api/saved":
            self._run(lambda: {"items": eng.saved()})
        elif u.path == "/api/config":
            self._json(200, _public_config(eng.config))
        elif u.path == "/api/profile":
            self._run(lambda: eng.profile().summary())
        elif u.path == "/api/status":
            self._json(200, eng.public_status())
        elif u.path == "/api/search/status":
            job = self.app.jobs.get(g("job"))
            if not job:
                self._json(404, {"error": "Suche nicht gefunden"})
            else:
                self._json(200, {k: v for k, v in job.items() if k != "cancel"})
        elif u.path == "/api/history":
            self._run(lambda: {"history": self.app.store.fav_history(int(g("id")))})
        else:
            self._send(404, b"Not found", "text/plain")

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if not self._same_origin():
            self._json(403, {"error": "Anfrage von fremder Seite abgelehnt."})
            return
        if not self._authorize("POST", u.path):
            return
        eng = self.app.engine
        mk = self.app.market
        kt = self.app.konten
        if u.path == "/api/v3/login":
            try:
                body = self._body()
                token, user = kt.login(str(body.get("name") or ""), str(body.get("password") or ""),
                                       self._client_addr())
            except PermissionError as e:
                self._json(429, {"error": str(e)})
                return
            except (ValueError, json.JSONDecodeError) as e:
                self._json(401, {"error": str(e)})
                return
            data = json.dumps({"ok": True, "name": user["name"], "role": user["role"]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Set-Cookie", self._cookie(token, 30 * 86400))
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return
        if u.path == "/api/v3/einrichten":
            self._setup()
            return
        if u.path == "/api/v3/logout":
            kt.logout(self._token())
            data = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Set-Cookie", self._cookie("", 0))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if u.path == "/api/v3/ich/passwort":
            def run():
                if not self.user or not self.user.get("name"):
                    raise ValueError("Ohne Konto gibt es kein Passwort zu ändern.")
                body = self._body()
                if not kt.verify(self.user["name"], str(body.get("old") or "")):
                    raise ValueError("Das bisherige Passwort stimmt nicht.")
                kt.set_password(self.user["name"], str(body.get("new") or ""))
                return {"ok": True, "relogin": True}
            self._run(run)
            return
        if u.path.startswith("/api/v3/nutzer/"):
            def run():
                body = self._body()
                act = u.path.rsplit("/", 1)[1]
                name = str(body.get("name") or "")
                first = not kt.count()
                if act == "neu":
                    mx = body.get("max_niches")
                    role = "admin" if first else str(body.get("role") or "kunde")
                    user = kt.add(name, str(body.get("password") or ""), role,
                                  None if mx in (None, "") else int(mx))
                    if first and self.app.konten.count() == 1:
                        # erstes Konto (Admin), angelegt auf diesem Rechner: der Besitzer der bisher
                        # ohne Konto angelegten Nischen und gleich angemeldet
                        mk.niche.adopt(user["name"])
                    return {"user": user, "first": first}
                if act == "loeschen":
                    if self.user and name.lower() == (self.user.get("name") or "").lower():
                        raise ValueError("Das eigene Konto kann nicht gelöscht werden.")
                    kt.delete(name)
                    mk.niche.release_all(name)
                    return {"ok": True}
                if act == "passwort":
                    kt.set_password(name, str(body.get("password") or ""))
                    return {"ok": True}
                if act == "aendern":
                    mx = body.get("max_niches")
                    return {"user": kt.update(name, role=body.get("role") or None,
                                              max_niches=None if mx in (None, "") else int(mx))}
                raise ValueError("unbekannte Aktion")
            self._run(run)
            return
        if u.path == "/api/v3/config":
            def run():
                cfg = mk.update_config(self._body())
                self.app._insights = None          # Markt-Übersicht gleich mit neuen Einstellungen
                return cfg
            self._run(run)
            return
        if u.path == "/api/v3/backup":
            self._run(lambda: mk.backup(full=bool(self._body().get("full"))))
            return
        if u.path == "/api/v3/mode":
            self._run(lambda: self.app.set_mode(str(self._body().get("mode"))))
            return
        if u.path.startswith("/api/v3/boerse/"):
            def run():
                body = self._body()
                act = u.path.rsplit("/", 1)[1]
                b = mk.boerse
                if act == "custom":
                    t = b.save_custom(body)
                    mk.last_watch = 0.0
                    return {"ticker": t}
                if act == "pin":
                    b.pin(str(body.get("id")), bool(body.get("on")))
                    mk.last_watch = 0.0
                    return {"ok": True}
                if act == "delete":
                    b.delete(str(body.get("id")))
                    mk.last_watch = 0.0
                    return {"ok": True}
                if act == "refresh":
                    mk.last_boerse = 0.0
                    mk._wake.set()
                    return {"ok": True}
                raise ValueError("unbekannte Aktion")
            self._run(run)
            return
        if u.path.startswith("/api/v3/nischen/"):
            def run():
                body = self._body()
                act = u.path.rsplit("/", 1)[1]
                nid = str(body.get("id"))
                owner = self._owner()
                if act == "neu":
                    if self._is_kunde():
                        mx = self.user.get("max_niches") or 0
                        if not mk.niche.can_add(owner, body, mx):
                            raise PermissionError(f"Dein Konto kann höchstens {mx} Kurse verfolgen. "
                                                  "Lösche einen anderen oder frag nach mehr.")
                    return {"niche": mk.niche.create(body, owner=owner)}
                if act == "loeschen":
                    if self._is_kunde():
                        if not mk.niche.is_owner(nid, owner):
                            raise ValueError("Nische nicht gefunden")
                        mk.niche.release(nid, owner)      # nur für sich; andere verfolgen sie weiter
                    else:
                        mk.niche.delete(nid)
                    return {"ok": True}
                if act == "jetzt":
                    if self._is_kunde() and not mk.niche.is_owner(nid, owner):
                        raise ValueError("Nische nicht gefunden")
                    mk.niche.refresh(nid)
                    return {"ok": True}
                raise ValueError("unbekannte Aktion")
            self._run(run)
            return
        if u.path in ("/api/v3/run", "/api/v3/deals/round"):
            body = self._body()
            if self.app.mode != "markt":        # das alte Radar läuft: der Markt-Scanner steht
                self._json(200, {"active": False, "total": 0, "off": True})
                return
            roots = [str(r) for r in (body.get("roots") or []) if r]
            self._run(lambda: mk.deal_round(roots=roots))   # sofort die ergiebigsten Bereiche abfragen
            return
        if u.path == "/api/search":
            def run():
                body = self._body()
                spec = body.get("spec") or {}
                if body.get("url"):
                    q = query_from_vinted_url(body["url"])
                    spec = {**spec, "terms": [q.text] if q.text else spec.get("terms", []),
                            "domain": q.domain, "conditions": q.conditions,
                            "categories": [{"id": int(c), "title": c} for c in q.extra_params.get("catalog[]", [])]}
                return {"job": self.app.start_search(spec, body.get("depth") or "schnell")}
            self._run(run)
        elif u.path == "/api/search/cancel":
            def run():
                job = self.app.jobs.get(self._body().get("job"))
                if job:
                    job["cancel"] = True
                return {"ok": True}
            self._run(run)
        elif u.path == "/api/config":
            def run():
                body = self._body()
                if not isinstance(body.get("cookie"), str) or not body["cookie"].strip():
                    body.pop("cookie", None)     # leer = unverändert lassen
                if body.pop("clear_cookie", False):
                    body["cookie"] = ""
                return _public_config(eng.update_config(body))
            self._run(run)
        elif u.path == "/api/sources/add":
            def run():
                spec = self._body().get("spec") or {}
                cfg = eng.config
                cfg["sources"].append(spec)
                return _public_config(eng.update_config({"sources": cfg["sources"]}))
            self._run(run)
        elif u.path == "/api/event":
            def run():
                b = self._body()
                if b.get("type") not in ("click", "save", "unsave", "hide"):
                    raise ValueError("Unbekannter Typ")
                if b["type"] == "unsave":
                    with self.app.store.lock:
                        self.app.store._db.execute("DELETE FROM events WHERE type='save' AND listing_id=?",
                                                   (b.get("listing_id"),))
                else:
                    self.app.store.add_event(b["type"], b.get("listing_id"))
                eng.invalidate_profile()
                return {"ok": True}
            self._run(run)
        elif u.path == "/api/profile/reset":
            def run():
                self.app.store.clear_events()
                eng.invalidate_profile()
                return {"ok": True}
            self._run(run)
        elif u.path == "/api/v2/sources/save":
            def run():
                b = self._body()
                idx = b.get("index")
                return eng.save_source(b.get("spec") or {}, None if idx is None else int(idx), b.get("block_keys"))
            self._run(run)
        elif u.path == "/api/v2/sources/delete":
            self._run(lambda: eng.delete_source(int(self._body().get("index", -1))))
        elif u.path == "/api/v2/sources/block":
            def run():
                b = self._body()
                return eng.block_auto(b.get("keys"), clear=bool(b.get("clear")))
            self._run(run)
        elif u.path == "/api/v2/settings":
            def run():
                b = self._body()
                eng.update_config({k: v for k, v in b.items() if k in eng.SETTING_KEYS})
                return eng.sources_overview()
            self._run(run)
        elif u.path in ("/api/v2/scan/adopt", "/api/v2/scan/block"):
            def run():
                key = str(self._body().get("key") or "")
                return eng.adopt_filler(key) if u.path.endswith("adopt") else eng.block_filler(key)
            self._run(run)
        elif u.path == "/api/feed/run":
            eng.run_now()
            self._json(200, {"ok": True})
        else:
            self._send(404, b"Not found", "text/plain")


def lan_addresses() -> list[str]:
    """IPv4-Adressen dieses Rechners im Heimnetz (für die Anzeige „im Netz erreichbar unter …“)."""
    import socket
    ips: list[str] = []
    try:                                   # Trick: Route nach außen bestimmen, ohne etwas zu senden
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return [ip for ip in ips if not ip.startswith("127.")]


class Server(ThreadingHTTPServer):
    # Unter Windows erlaubt SO_REUSEADDR einem zweiten Programm, denselben Port zu belegen – dort aus
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True

    def handle_error(self, request, client_address):
        # Gegenseite hat die Verbindung schon geschlossen (z. B. Seite neu geladen): kein Fehler
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def serve(host: str = "127.0.0.1", port: int = 8000, open_browser: bool = True, delay: float = 1.0,
          db_path=DEFAULT_DB, service: bool = False, keep_awake: bool = True):
    from . import dienst
    if service:
        dienst.redirect_output()
    url = f"http://{'localhost' if host in ('127.0.0.1', '0.0.0.0') else host}:{port}/"
    # Läuft schon eine Instanz (z. B. der Hintergrunddienst)? Dann nicht doppelt scannen.
    if dienst.port_open(port, "127.0.0.1" if host in ("0.0.0.0", "") else host):
        inst = dienst.running_instance(port)
        if not inst:
            print(f"Port {port} ist belegt. Starte mit einem anderen Port, z. B.: {dienst.cmd_prefix()} web --port 8080")
            raise SystemExit(1)
        if service:
            print("Vinted Snipe läuft schon (vermutlich in einem Terminal-Fenster) – der Dienst wartet.")
            raise SystemExit(1)
        print(f"Vinted Snipe läuft schon im Hintergrund: {url}")
        if inst.get("build") and inst.get("build") != dienst.build_id():
            print("Hinweis: Im Hintergrund läuft eine andere Programmversion als diese hier. Aktualisieren mit:\n"
                  f"  {dienst.cmd_prefix()} dienst start")
        if open_browser:
            webbrowser.open(url)
        return
    network = host not in ("127.0.0.1", "localhost", "::1")
    Handler.app = App(db_path=db_path, delay=delay)
    Handler.app.build = dienst.build_id()
    Handler.app.network = network
    if network and not Handler.app.konten.count():
        # Aus dem Netz erreichbar nur mit Konten. Fehlt noch eins, legt man das erste Admin-Konto im
        # Browser an – mit diesem Code, den nur sieht, wer an das Protokoll kommt.
        import secrets
        Handler.app.setup_code = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(8))
        print("=" * 60)
        print("EINRICHTUNG: Noch kein Konto. Im Browser die Adresse dieses Geräts öffnen,")
        print("Port %d, und mit diesem Code das Admin-Konto anlegen:" % port)
        print(f"    Einrichtungscode: {Handler.app.setup_code}")
        print("=" * 60)
    httpd = Server((host, port), Handler)
    Handler.app.wach = dienst.wachhalter(service=service, enabled=keep_awake)   # erst, wenn der Port sicher ist
    Handler.app.wach.start()
    print(f"Vinted Snipe läuft auf {url}" + ("  (Hintergrunddienst)" if service else "  (Beenden mit Strg+C)"))
    if network:
        for ip in lan_addresses():
            print(f"Im Netz erreichbar: http://{ip}:{port}/")
    print(f"Daten: {Handler.app.store.path}")
    print(f"Sicherungen: {Handler.app.market.backup_dir()}")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    def _quit(*_):                      # Terminal geschlossen o. Ä.: sauber beenden (inkl. Sicherung)
        raise KeyboardInterrupt
    if service and sys.platform == "win32":   # Windows: „dienst stop“ legt eine Datei an → sauber beenden
        import _thread
        from .dienst_win import watch_stop_flag
        watch_stop_flag(_thread.interrupt_main)
    for name in ("SIGTERM", "SIGHUP", "SIGBREAK"):
        if hasattr(signal, name):
            try:
                signal.signal(getattr(signal, name), _quit)
            except (ValueError, OSError):
                pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nBeendet.")
    finally:
        Handler.app.wach.stop()            # Ruhezustand wieder erlauben
        Handler.app.engine.stop()
        Handler.app.market.stop()
        try:                               # beim Beenden noch einmal sichern
            info = Handler.app.market.backup()
            if info:
                print(f"Gesichert: {info['path']}")
        except Exception as e:             # Sicherung darf das Beenden nicht verhindern
            print(f"Sicherung fehlgeschlagen: {e}")
        httpd.server_close()
