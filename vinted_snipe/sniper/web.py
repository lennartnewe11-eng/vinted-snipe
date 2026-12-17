"""Lokale Oberfläche des Snipers (nur auf diesem Rechner erreichbar, Standard http://127.0.0.1:8100)."""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ..analysis import normalize
from ..scraper import CONDITIONS, VintedClient
from .alerts import Notifier
from .engine import SniperEngine
from .fetch import EUR_DOMAINS
from .quelle import PaketError, PaketQuelle
from .store import DEFAULT_DB, SniperStore

STATIC = Path(__file__).resolve().parent.parent / "static"
MAX_UPLOAD = 64 * 1024 * 1024
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]"}


class Sniper:
    """Alles zusammen: Datenbank, Paketquelle, Alarme, Engine."""

    def __init__(self, db_path=None, client: VintedClient | None = None, urlopen=None, start: bool = True):
        self.store = SniperStore(db_path or DEFAULT_DB)
        self.quelle = PaketQuelle(self.store, self.store.path.with_name("sniper-paket.json.gz"), urlopen=urlopen)
        self.notifier = Notifier(lambda: self.store.settings()["alerts"], urlopen=urlopen)
        self.engine = SniperEngine(self.store, client=client, notifier=self.notifier, quelle=self.quelle)
        pkg = self.quelle.cached()
        if pkg is not None:
            self.engine.set_package(pkg, self.store.settings()["paket"].get("source") or "datei")
        if start:
            self.engine.start()
            if self.quelle.due():
                threading.Thread(target=self.engine.refresh_package, daemon=True, name="paket").start()

    # ---------- Einstellungen (ohne Geheimnisse an die Oberfläche) ----------
    def public_settings(self) -> dict:
        s = json.loads(json.dumps(self.store.settings()))
        p = s["paket"]
        p["has_password"] = bool(p.pop("password", ""))
        p["logged_in"] = bool(p.pop("token", ""))
        t = s["alerts"]["telegram"]
        t["has_token"] = bool(t.get("token"))
        t["token"] = ""
        d = s["alerts"]["discord"]
        d["has_url"] = bool(d.get("url"))
        d["url"] = ""
        return s

    def save_settings(self, body: dict) -> dict:
        body = dict(body)
        alerts = body.pop("alerts", None)
        body.pop("paket", None)
        if alerts:
            cur = self.store.settings()["alerts"]
            for ch in ("telegram", "discord", "ntfy"):
                c = alerts.get(ch)
                if not isinstance(c, dict):
                    continue
                # leere Geheimnisse = unverändert lassen (die Oberfläche bekommt sie nie zurück)
                if ch == "telegram" and not c.get("token"):
                    c["token"] = cur["telegram"]["token"]
                if ch == "discord" and not c.get("url"):
                    c["url"] = cur["discord"]["url"]
                if c.get("clear"):
                    c = {k: ("" if k in ("token", "url", "chat", "topic") else v) for k, v in c.items()}
                    c["on"] = False
                c.pop("clear", None)
                body.setdefault("alerts", {})[ch] = c
        self.engine.apply_settings(body)
        return self.public_settings()


class Handler(BaseHTTPRequestHandler):
    app: Sniper = None  # type: ignore[assignment]
    server_version = "VintedSniper"

    def log_message(self, fmt, *args):
        pass

    # ---------- Helfer ----------
    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, data):
        self._send(code, json.dumps(data, ensure_ascii=False, default=str).encode(), "application/json; charset=utf-8")

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        return json.loads(self.rfile.read(min(n, 1_000_000)).decode("utf-8") or "{}")

    def _run(self, fn):
        try:
            self._json(200, fn())
        except (ValueError, KeyError, TypeError, json.JSONDecodeError, PaketError) as e:
            self._json(400, {"error": str(e)})
        except Exception as e:                     # Fehler zeigen statt die Verbindung abzubrechen
            self._json(500, {"error": f"{type(e).__name__}: {e}"})

    def _local_ok(self) -> bool:
        """Nur Aufrufe von dieser Oberfläche: Host muss lokal sein (Schutz vor DNS-Rebinding), Schreibzugriffe
        nur von der eigenen Seite (Schutz vor fremden Webseiten im selben Browser)."""
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].lower()
        if host not in LOCAL_HOSTS and not getattr(self.server, "allow_any_host", False):
            return False
        if self.command == "POST":
            origin = self.headers.get("Origin")
            if origin:
                o = urllib.parse.urlparse(origin)
                if (o.hostname or "").lower() not in {"127.0.0.1", "localhost", "::1"} and \
                        o.netloc != self.headers.get("Host"):
                    return False
            if self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
                return False
        return True

    # ---------- GET ----------
    def do_GET(self):
        if not self._local_ok():
            self._json(403, {"error": "Nur lokal erreichbar."})
            return
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        g = lambda k, d="": (q.get(k) or [d])[0]
        a, eng = self.app, self.app.engine
        if u.path in ("/", "/sniper.html"):
            self._send(200, (STATIC / "sniper.html").read_bytes(), "text/html; charset=utf-8")
        elif u.path == "/api/s/status":
            self._run(eng.status)
        elif u.path == "/api/s/hits":
            def hits():
                rows = a.store.hits(since=float(g("since", "0") or 0), limit=min(500, int(g("limit", "200") or 200)))
                return {"hits": rows, "now": time.time()}
            self._run(hits)
        elif u.path == "/api/s/watches":
            def watches():
                now = time.time()
                return {"active": [w.status(now) for w in sorted(eng.watches.values(), key=lambda w: -w.prio)],
                        "custom": a.store.watches(), "niches": eng.niche_list(), "capacity": eng.capacity()}
            self._run(watches)
        elif u.path == "/api/s/settings":
            self._run(lambda: {"settings": a.public_settings(), "domains": EUR_DOMAINS,
                               "conditions": list(CONDITIONS), "roots": self._roots()})
        elif u.path == "/api/s/lookup":
            self._run(lambda: {"results": eng.val.lookup(g("q"), 15) if eng.val else []})
        elif u.path == "/api/s/brands":
            self._run(lambda: {"brands": self._brands(g("q"))})
        elif u.path == "/api/s/families":
            self._run(lambda: {"families": self._families(g("q"))})
        elif u.path == "/api/s/portfolio":
            self._run(self._portfolio)
        elif u.path == "/api/s/stats":
            self._run(self._stats)
        else:
            self._json(404, {"error": "Nicht gefunden"})

    def _roots(self) -> list[str]:
        pkg = self.app.engine.pkg or {}
        roots = set()
        for n in pkg.get("niches") or []:
            roots.update(n.get("roots") or [])
        return sorted(roots)

    def _brands(self, q: str) -> list[dict]:
        pkg = self.app.engine.pkg or {}
        nq = normalize(q)
        out = []
        for k, b in (pkg.get("brands") or {}).items():
            name = b.get("name") or k
            if not nq or nq in normalize(name):
                out.append({"key": k, "name": name, "id": b.get("id"), "n": b.get("n_tickers", 0)})
        out.sort(key=lambda b: (not normalize(b["name"]).startswith(nq), -b["n"], b["name"]))
        return out[:20]

    def _families(self, q: str) -> list[dict]:
        pkg = self.app.engine.pkg or {}
        nq = normalize(q)
        out = []
        for k, f in (pkg.get("families") or {}).items():
            label = f.get("label") or k
            roots = " / ".join(f.get("roots") or [])
            if not nq or nq in normalize(label) or nq in normalize(roots):
                out.append({"key": k, "label": label, "roots": f.get("roots") or [], "n": len(f.get("cats") or [])})
        out.sort(key=lambda f: (not normalize(f["label"]).startswith(nq), f["label"]))
        return out[:25]

    def _portfolio(self) -> dict:
        rows = self.app.store.portfolio()
        invested = sum((r["buy_price"] or 0) + (r["costs"] or 0) for r in rows)
        sold = [r for r in rows if r["state"] == "verkauft" and r["sold_price"] is not None]
        realized = sum((r["sold_price"] or 0) - (r["buy_price"] or 0) - (r["costs"] or 0) - 0.5 for r in sold)
        open_rows = [r for r in rows if r["state"] != "verkauft"]
        expected = sum((r["value"] or 0) - (r["buy_price"] or 0) - (r["costs"] or 0) - 0.5 for r in open_rows)
        days = [(r["sold"] - r["bought"]) / 86400 for r in sold if r.get("sold") and r.get("bought")]
        return {"rows": rows, "sum": {"n": len(rows), "invested": invested, "realized": realized,
                                      "expected_open": expected, "n_sold": len(sold),
                                      "days_avg": sum(days) / len(days) if days else None}}

    def _stats(self) -> dict:
        now = time.time()
        hours = self.app.store.stats(now, 24)
        tot = {k: sum(h[k] for h in hours) for k in ("polls", "fresh", "new_items", "hits", "alerts", "errors",
                                                     "throttled", "lat_n", "profit")}
        tot["lat_avg"] = (sum(h["lat_sum"] for h in hours) / tot["lat_n"]) if tot["lat_n"] else None
        lat = sorted(a for t, a in self.app.engine.latencies if now - t < 86400)
        buckets = [30, 60, 90, 120, 180, 300, 600, 3600]
        hist = [{"to": b, "n": sum(1 for x in lat if (buckets[i - 1] if i else 0) <= x < b)} for i, b in enumerate(buckets)]
        return {"hours": hours, "total": tot, "latency": {"n": len(lat), "median": lat[len(lat) // 2] if lat else None,
                                                          "p90": lat[int(len(lat) * 0.9)] if lat else None,
                                                          "hist": hist}}

    # ---------- POST ----------
    def do_POST(self):
        if not self._local_ok():
            self._json(403, {"error": "Nur von der Oberfläche auf diesem Rechner erlaubt."})
            return
        u = urllib.parse.urlparse(self.path)
        a, eng = self.app, self.app.engine
        if u.path == "/api/s/paket/datei":
            n = int(self.headers.get("Content-Length") or 0)
            if not n or n > MAX_UPLOAD:
                self._json(400, {"error": "Keine oder zu große Datei."})
                return
            body = self.rfile.read(n)

            def load():
                pkg = a.quelle.from_bytes(body)
                a.store.save_settings({"paket": {"source": "datei"}})
                eng.set_package(pkg, "datei")
                return {"ok": True, "package": eng.package_status()}
            self._run(load)
            return
        try:
            body = self._body()
        except (ValueError, json.JSONDecodeError):
            self._json(400, {"error": "Ungültige Anfrage"})
            return
        if u.path == "/api/s/settings":
            self._run(lambda: {"settings": a.save_settings(body)})
        elif u.path == "/api/s/pause":
            self._run(lambda: (eng.set_paused(bool(body.get("paused"))), eng.status())[1])
        elif u.path == "/api/s/hit":
            self._run(lambda: self._hit_action(body))
        elif u.path == "/api/s/watch":
            self._run(lambda: self._save_watch(body))
        elif u.path == "/api/s/watch/delete":
            self._run(lambda: (a.store.delete_watch(int(body["id"])), eng.rebuild_watches(), {"ok": True})[2])
        elif u.path == "/api/s/watch/toggle":
            self._run(lambda: (a.store.set_watch_enabled(int(body["id"]), bool(body.get("on"))),
                               eng.rebuild_watches(), {"ok": True})[2])
        elif u.path == "/api/s/niche/toggle":
            def toggle():
                off = set(a.store.settings().get("niche_off") or [])
                (off.discard if body.get("on") else off.add)(str(body["ticker"]))
                eng.apply_settings({"niche_off": sorted(off)})
                return {"ok": True}
            self._run(toggle)
        elif u.path == "/api/s/paket/server":
            def server():
                a.quelle.login(str(body.get("server") or ""), str(body.get("name") or ""),
                               str(body.get("password") or "") or a.store.settings()["paket"].get("password") or "")
                r = eng.refresh_package(force=True)
                if not r.get("ok"):
                    raise PaketError(r.get("error") or "Laden fehlgeschlagen")
                return {**r, "package": eng.package_status()}
            self._run(server)
        elif u.path == "/api/s/paket/laden":
            def reload():
                r = eng.refresh_package(force=True)
                if not r.get("ok"):
                    raise PaketError(r.get("error") or "Laden fehlgeschlagen")
                return {**r, "package": eng.package_status()}
            self._run(reload)
        elif u.path == "/api/s/alarm/test":
            self._run(lambda: (a.notifier.test(str(body.get("channel"))), {"ok": True})[1])
        elif u.path == "/api/s/telegram/chat":
            self._run(lambda: a.notifier.telegram_chat(str(body.get("token") or "")
                                                        or a.store.settings()["alerts"]["telegram"]["token"]))
        elif u.path == "/api/s/bewerten":
            self._run(lambda: eng.evaluate_text(str(body.get("title") or ""), float(body.get("price") or 0),
                                                str(body.get("cond") or ""), str(body.get("brand") or ""),
                                                body.get("family") or None))
        elif u.path == "/api/s/portfolio":
            self._run(lambda: self._portfolio_action(body))
        else:
            self._json(404, {"error": "Nicht gefunden"})

    def _hit_action(self, body: dict) -> dict:
        a = self.app
        iid = int(body["id"])
        act = body.get("action")
        h = a.store.hit(iid)
        if not h:
            raise ValueError("Treffer nicht gefunden")
        if act in ("gesehen", "ausgeblendet", "neu"):
            a.store.update_hit(iid, state=act)
        elif act == "gekauft":
            price = float(body.get("price") or (h["est"].get("offer") if h["action"] == "angebot" else h["price"]))
            from ..valuation import buyer_fee
            costs = buyer_fee(price) + float(a.store.settings().get("ship_in") or 0)
            e = h["est"]
            pid = a.store.add_bought({"item_id": iid, "title": h["title"], "url": h["url"], "photo": h["photo"],
                                      "bought": time.time(), "buy_price": price, "costs": round(costs, 2),
                                      "value": e.get("value"), "list_price": e.get("list_price"), "state": "gekauft",
                                      "note": e.get("name")})
            a.store.update_hit(iid, state="gekauft")
            return {"ok": True, "portfolio_id": pid}
        elif act == "pruefen":
            return {"ok": True, "hit": a.engine.verify(iid)}
        else:
            raise ValueError("Unbekannte Aktion")
        return {"ok": True}

    def _save_watch(self, body: dict) -> dict:
        a = self.app
        name = str(body.get("name") or "").strip()
        spec = {"text": str(body.get("text") or "").strip(),
                "brands": [str(b).strip() for b in body.get("brands") or [] if str(b).strip()],
                "fams": [str(f) for f in body.get("fams") or []],
                "price_from": float(body["price_from"]) if body.get("price_from") not in (None, "") else None,
                "price_to": float(body["price_to"]) if body.get("price_to") not in (None, "") else None,
                "conditions": [c for c in body.get("conditions") or [] if c in CONDITIONS],
                "sizes": [str(x).strip() for x in body.get("sizes") or [] if str(x).strip()],
                "exclude": str(body.get("exclude") or ""),
                "min_profit": float(body["min_profit"]) if body.get("min_profit") not in (None, "") else None}
        if not (spec["text"] or spec["brands"] or spec["fams"]):
            raise ValueError("Bitte mindestens einen Suchbegriff, eine Marke oder eine Kategorie angeben.")
        if not name:
            name = " · ".join(filter(None, [", ".join(spec["brands"]), spec["text"]])) or "Eigene Suche"
        wid = a.store.save_watch(name[:80], spec, int(body["id"]) if body.get("id") else None,
                                 bool(body.get("enabled", True)))
        a.engine.rebuild_watches()
        return {"ok": True, "id": wid}

    def _portfolio_action(self, body: dict) -> dict:
        a = self.app
        pid = int(body["id"])
        if body.get("delete"):
            a.store.delete_bought(pid)
            return {"ok": True}
        upd = {k: body[k] for k in ("buy_price", "costs", "list_price", "state", "sold_price", "note") if k in body}
        for k in ("buy_price", "costs", "list_price", "sold_price"):
            if k in upd:
                upd[k] = float(upd[k]) if upd[k] not in (None, "") else None
        if upd.get("state") == "verkauft":
            upd["sold"] = time.time()
        a.store.update_bought(pid, **upd)
        return {"ok": True}


def _warn_if_scanner(port: int = 8000) -> None:
    """Läuft hier auch der Markt-Scanner, teilen sich beide Vinteds Tempo für diese Internetverbindung."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/v3/ping", timeout=1.5) as r:
            if r.status == 200:
                print("⚠ Auf diesem Rechner läuft auch der Markt-Scanner. Beide teilen sich Vinteds Tempo –\n"
                      "  stell im Sniper unter Einstellungen ein niedrigeres Tempo ein oder pausiere den Scanner.")
    except Exception:
        pass


def serve(host: str = "127.0.0.1", port: int = 8100, db_path=None, paket_file: str | None = None,
          server: str | None = None, open_browser: bool = True) -> int:
    app = Sniper(db_path)
    if paket_file:
        try:
            pkg = app.quelle.from_file(paket_file)
            app.store.save_settings({"paket": {"source": "datei"}})
            app.engine.set_package(pkg, "datei")
            print(f"✓ Datenpaket geladen: {paket_file}")
        except PaketError as e:
            print(f"✗ {e}", file=sys.stderr)
            return 2
    if server:
        app.store.save_settings({"paket": {"source": "server", "server": server.rstrip("/")}})
    Handler.app = app
    try:
        httpd = ThreadingHTTPServer((host, port), Handler)
    except OSError as e:
        print(f"✗ Port {port} ist belegt ({e}). Läuft der Sniper schon? Sonst: --port 8101", file=sys.stderr)
        return 2
    httpd.daemon_threads = True
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{port}"
    print(f"Vinted Sniper läuft: {url}  (Beenden mit Strg + C)")
    if app.engine.val is None:
        print("Noch kein Datenpaket: In der Oberfläche unter Einstellungen den Server eintragen oder eine Datei laden.")
    _warn_if_scanner()
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nBeendet.")
    finally:
        app.engine.stop()
        try:
            app.engine._save_clocks(time.time())        # gelernter Takt gilt nach dem Neustart weiter
        except Exception:
            pass
    return 0
