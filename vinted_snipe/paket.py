"""Datenpaket für den Sniper der Kunden: Preiswissen aus den gesammelten Marktdaten.

Der Sniper läuft beim Kunden, fragt Vinted selbst ab und behält seine Ergebnisse für sich. Von hier
bekommt er nur dieses Paket (gzip-JSON, einige hundert KB):

* **Werte** (Produkte wie „Nike · Dunk Low“ und Marken je Kategorie) mit Kurs = geschätzt *bezahlter*
  Verkaufspreis in sehr gutem Zustand, Spanne, Verkäufe, Tempo, relative Nachfrage,
* **verkaufte Vergleichsartikel** für Modellpreise („Edwin 505“): nur Titelwörter, bezahlter Preis
  (auf sehr gut umgerechnet), Alter in Tagen – ohne Titel, IDs, Links oder Verkäufer,
* **Nischen**: wo in den letzten Tagen die meisten profitablen Inserate auftauchten, samt fertiger
  Suchabfrage (Kategorien, Marke, Höchstpreis) – damit der Kunde ohne eigenes Marktwissen startet,
* Hilfsdaten: Kategorie → Familie, Zustandsfaktoren, Wort → Kategorie (für Suchen ohne Kategorie),
  Marken mit Vinted-Marken-ID, Tempo der Inserats-IDs (für die Messung der Verzögerung).
"""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import threading
import time
from collections import Counter, defaultdict

from .boerse import FRESH_H, brand_words
from .valuation import GENERIC_BRANDS, paid_price
from .sniper.model import Costs, Valuator, _words, max_buy_price

FORMAT = 1
VALID_DAYS = 14
COMPS_DAYS = 60
COMPS_PER_GROUP = 150         # verkaufte Vergleichsartikel je Marke × Kategorie
ASKS_PER_GROUP = 120          # dazu frische Angebote (zählen weniger, über das Verhältnis Verkauf/Angebot)
ASK_DAYS = 3
NICHE_DAYS = 3
NICHE_CAP = 300_000          # so viele Inserate höchstens für die Nischen-Auswertung
NICHE_MIN_PROFIT = 8.0
FAMWORDS_MAX = 20_000


def _rank(values: dict[str, float]) -> dict[str, float]:
    """Perzentil-Rang 0..1 (gleiche Werte gleicher Rang)."""
    if not values:
        return {}
    order = sorted(values.values())
    n = len(order)
    import bisect
    return {k: (bisect.bisect_left(order, v) + bisect.bisect_right(order, v)) / (2 * n) for k, v in values.items()}


def build_package(store, boerse, brand_ids: dict | None = None, offer="auto", ship_in: float = 4.5,
                  domain: str = "de", now: float | None = None, niche_cap: int = NICHE_CAP) -> dict:
    now = now or time.time()
    brand_ids = brand_ids or {}
    ov = boerse.overview()
    rows = {r["id"]: r for r in ov.get("tickers") or []}
    fam = boerse.fam()
    cond = boerse.cond()
    tickers = []
    for t in store.tickers():
        if t["kind"] not in ("produkt", "marke") or t.get("hidden"):
            continue
        r = rows.get(t["id"])
        if not r or not r.get("kurs") or not t.get("brand_key") or t["brand_key"] in GENERIC_BRANDS:
            continue
        tickers.append({
            "id": t["id"], "kind": t["kind"], "bk": t["brand_key"], "brand": t.get("brand") or t["brand_key"],
            "fam": t["family"], "words": t.get("words") or [], "name": t.get("name") or t["id"],
            "cats": [int(c) for c in t.get("cats") or []], "roots": t.get("roots") or [],
            "kurs": r["kurs"], "lo": r.get("lo"), "hi": r.get("hi"), "ask_med": r.get("ask_med"),
            "ask_p25": r.get("ask_p25"), "ask_p75": r.get("ask_p75"), "sales_30d": r.get("sales_30d") or 0,
            "sales_7d": r.get("sales_7d") or 0, "seen_day": r.get("seen_day") or 0,
            "hours_med": r.get("hours_med"), "chg7": r.get("chg7"), "chg30": r.get("chg30"),
            "n_days": r.get("n_days") or 0})
    # Nachfrage: Anteil erkannter Verkäufe an den neuen Inseraten und Tempo – als Rang unter allen Werten
    share = {t["id"]: t["sales_30d"] / max(1.0, t["seen_day"] * 30) for t in tickers if t["seen_day"]}
    speed = {t["id"]: -t["hours_med"] for t in tickers if t.get("hours_med") is not None}
    rs, rh = _rank(share), _rank(speed)
    for t in tickers:
        a, b = rs.get(t["id"]), rh.get(t["id"])
        t["demand"] = round(0.7 * a + 0.3 * b, 3) if a is not None and b is not None else \
            round(a, 3) if a is not None else 0.5
    # Kategorien
    used = {t["fam"] for t in tickers}
    catmap, families = {}, {}
    for cid in fam.by_id:
        key, label, root = fam.of(cid)
        catmap[str(cid)] = key
        if key in used:
            f = families.setdefault(key, {"label": label, "roots": [], "cats": []})
            if root and root not in f["roots"]:
                f["roots"].append(root)
            f["cats"].append(int(cid))
    anc = {k: sorted(v) for k, v in fam.family_ancestors().items() if k in used or v & used}
    # Marken
    brands: dict[str, dict] = {}
    for t in tickers:
        b = brands.setdefault(t["bk"], {"name": t["brand"], "id": brand_ids.get(t["bk"]), "n_tickers": 0})
        b["n_tickers"] += 1
    pkg = {
        "format": FORMAT, "generated": now, "valid_until": now + VALID_DAYS * 86400, "domain": domain,
        "offer": offer, "ratio": round(float(ov.get("ratio") or 0.85), 3), "cond": cond,
        "id_rate": round(boerse.id_clock().recent_rate(), 1), "days": ov.get("days") or 0,
        "tickers": tickers, "families": families, "catmap": catmap, "anc": anc, "brands": brands,
    }
    pkg["comps"] = _comps(store, boerse, set(brands), cond, offer, now, pkg["ratio"])
    pkg["famwords"] = _famwords(store, boerse, now)
    pkg["niches"] = _niches(pkg, store, boerse, ship_in, now, niche_cap)
    pkg["stats"] = {"tickers": len(tickers), "comps": sum(len(v) for v in pkg["comps"].values()),
                    "niches": len(pkg["niches"]), "sales": store.query("SELECT COUNT(*) FROM sales")[0][0]}
    return pkg


def _comps(store, boerse, brands: set[str], cond, offer, now, ratio: float = 0.85) -> dict[str, list]:
    """Vergleichsartikel je Marke × Kategorie: [Modellwörter, Preis (bezahlt, sehr gut), Alter in Tagen,
    Stunden bis Verkauf, 1 = verkauft / 0 = Angebot]. Angebote werden mit dem Verhältnis Verkaufs- zu
    Angebotspreis umgerechnet – sie machen Modellpreise auch dort möglich, wo es kaum Verkäufe gibt."""
    out: dict[str, list] = defaultdict(list)
    for r in store.query("SELECT title, brand, brand_key, cat, cond, price, size, hours, ts FROM sales "
                         "WHERE ts >= ? AND brand_key != '' ORDER BY ts DESC LIMIT 200000",
                         now - COMPS_DAYS * 86400):
        title, brand, bk, cat, cnd, price, size, hours, ts = tuple(r)
        if bk not in brands:
            continue
        d = boerse.doc((0, title, brand, bk, cat, cnd, price, size), cond)
        if not d or not d.toks:
            continue
        key = f"{bk}|{d.fam}"
        if len(out[key]) >= COMPS_PER_GROUP:
            continue
        paid = paid_price(d.raw, offer) / cond.get(d.cg, 1.0)
        out[key].append([list(d.toks), round(paid, 1), int((now - ts) / 86400),
                         round(hours, 1) if hours is not None else None, 1])
    asks: dict[str, int] = defaultdict(int)
    clock = boerse.id_clock()
    for r in store.query("SELECT id, title, brand, brand_key, cat, cond, price_first, size, first_seen FROM items "
                         "WHERE first_seen >= ? AND brand_key != '' ORDER BY first_seen DESC LIMIT 400000",
                         now - ASK_DAYS * 86400):
        iid, title, brand, bk, cat, cnd, price, size, fs = tuple(r)
        if bk not in brands or clock.age_h(iid, fs) > FRESH_H:
            continue
        d = boerse.doc((iid, title, brand, bk, cat, cnd, price, size), cond)
        if not d or not d.toks:
            continue
        key = f"{bk}|{d.fam}"
        if asks[key] >= ASKS_PER_GROUP:
            continue
        asks[key] += 1
        out[key].append([list(d.toks), round(d.price * ratio, 1), int((now - fs) / 86400), None, 0])
    return dict(out)


def _famwords(store, boerse, now) -> dict[str, list]:
    """Wort → Familien, in denen es auffällig oft vorkommt (log. Verhältnis zur Grundrate)."""
    fam = boerse.fam()
    cnt: dict[str, Counter] = defaultdict(Counter)
    prior: Counter = Counter()
    for title, brand, cat in store.query("SELECT title, brand, cat FROM items WHERE first_seen >= ? AND cat > 0 "
                                         "ORDER BY first_seen DESC LIMIT 200000", now - 3 * 86400):
        f = fam.of(cat)[0]
        prior[f] += 1
        bw = brand_words(brand or "")
        for w in set(_words(title)):
            if len(w) >= 3 and w not in bw and not w.isdigit():
                cnt[w][f] += 1
    total = sum(prior.values())
    if not total:
        return {}
    words = sorted(((sum(c.values()), w) for w, c in cnt.items() if sum(c.values()) >= 15), reverse=True)
    out = {}
    for n, w in words[:FAMWORDS_MAX]:
        best = []
        for f, c in cnt[w].most_common(4):
            lp = math.log((c + 0.5) / (n + 1)) - math.log(prior[f] / total)
            if lp > 0.3:
                best.append([f, round(lp, 2)])
        if best:
            out[w] = best[:3]
    return out


def _niches(pkg: dict, store, boerse, ship_in: float, now: float, cap: int) -> list[dict]:
    """Je Wert: wie viele Inserate der letzten Tage mit Gewinn gekauft werden konnten – nach derselben
    Bewertung, die beim Kunden die Alarme auslöst."""
    val = Valuator(pkg)
    costs = Costs(ship_in=ship_in, min_profit=NICHE_MIN_PROFIT)
    clock = boerse.id_clock()
    fam = boerse.fam()
    since = now - NICHE_DAYS * 86400
    rows = store.query("SELECT id, title, brand, cat, cond, price_first, size, first_seen FROM items "
                       "WHERE first_seen >= ? AND brand_key != '' ORDER BY first_seen DESC LIMIT ?", since, cap)
    if not rows:
        return []
    span = max(0.25, (now - min(r[7] for r in rows)) / 86400)
    agg: dict[str, dict] = defaultdict(lambda: {"n": 0, "deals": 0, "profit": 0.0, "prices": []})
    for r in rows:
        iid, title, brand, cat, cnd, price, size, fs = tuple(r)
        if clock.age_h(iid, fs) > FRESH_H:
            continue
        e = val.estimate({"title": title, "brand": brand, "price": price, "cond": cnd, "size": size},
                         fam_hint=fam.of(cat)[0], costs=costs)
        if not e or not e.ticker:
            continue
        a = agg[e.ticker]
        a["n"] += 1
        if e.profit >= NICHE_MIN_PROFIT and e.conf >= 0.45:
            a["deals"] += 1
            a["profit"] += e.profit
            a["prices"].append(price)
    out = []
    for tid, a in agg.items():
        t = val.tickers.get(tid)
        if not t or not a["deals"]:
            continue
        deals_day = a["deals"] / span
        avg = a["profit"] / a["deals"]
        best_value = t["kurs"] * max(val.cond.values())
        price_to = math.ceil(max_buy_price(best_value, Costs(ship_in=ship_in, min_profit=5.0)))
        if price_to < 3:
            continue
        b = pkg["brands"].get(t["bk"]) or {}
        # Produkte über den Namen suchen („PlayStation 5“, „Nike Dunk Low“), Marken über Vinteds Markenfilter
        query = {"text": (t["name"] if t["kind"] == "produkt" else "" if b.get("id") else t["brand"]),
                 "brand_id": b.get("id") if t["kind"] == "marke" else None,
                 "cats": t["cats"], "price_from": max(2, math.floor(0.12 * t["kurs"])), "price_to": price_to}
        out.append({"ticker": tid, "name": t["name"], "family": (pkg["families"].get(t["fam"]) or {}).get("label"),
                    "roots": t["roots"], "kurs": t["kurs"], "deals_day": round(deals_day, 2),
                    "listed_day": round(a["n"] / span, 1), "avg_profit": round(avg, 1),
                    "deal_share": round(a["deals"] / a["n"], 3),
                    "score": round(deals_day * avg * (0.6 + 0.4 * t.get("demand", 0.5)), 2), "query": query})
    out.sort(key=lambda x: -x["score"])
    return out[:400]


def encode(pkg: dict) -> tuple[bytes, str]:
    raw = json.dumps(pkg, ensure_ascii=False, separators=(",", ":")).encode()
    body = gzip.compress(raw, 6)
    return body, hashlib.sha1(body).hexdigest()[:16]


def decode(body: bytes) -> dict:
    if body[:2] == b"\x1f\x8b":
        body = gzip.decompress(body)
    pkg = json.loads(body.decode("utf-8"))
    if pkg.get("format") != FORMAT:
        raise ValueError("Unbekanntes Format des Datenpakets – bitte das Programm aktualisieren.")
    return pkg


class PaketCache:
    """Hält das aktuelle Paket fertig gepackt bereit und baut es im Hintergrund regelmäßig neu."""

    def __init__(self, build, every: float = 3 * 3600):
        self._build = build
        self.every = every
        self.body: bytes | None = None
        self.etag = ""
        self.built = 0.0
        self.error = ""
        self.took = 0.0
        self._lock = threading.Lock()
        self._running = False

    def get(self, now: float | None = None) -> tuple[bytes | None, str]:
        now = now or time.time()
        if (self.body is None or now - self.built > self.every) and not self._running:
            threading.Thread(target=self.rebuild, daemon=True, name="paket").start()
        return self.body, self.etag

    def rebuild(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
        try:
            t0 = time.time()
            self.body, self.etag = encode(self._build())
            self.built, self.took, self.error = time.time(), round(time.time() - t0, 1), ""
        except Exception as e:                 # nicht den Server mitreißen; Fehler anzeigen
            self.error = f"{type(e).__name__}: {e}"
        finally:
            self._running = False

    def status(self) -> dict:
        return {"built": self.built or None, "bytes": len(self.body) if self.body else 0, "etag": self.etag,
                "error": self.error or None, "took": self.took, "running": self._running}
