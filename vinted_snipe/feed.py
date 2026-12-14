"""Feed: beobachtet neue Inserate dauerhaft und bewertet Preis, Nachfrage und persönliche Passung."""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
import traceback
from dataclasses import dataclass

from .analysis import normalize, parse_size_list, price_stats
from .words import is_junk, is_kids, term_in
from .exhaustive import crawl, crawl_newest, weighted_histogram, weighted_stats
from .pricing import PriceIndex, _brand_key, compute_references, source_medians
from .profile import Profile, build_profile
from .scraper import CONDITIONS, DOMAINS, PER_PAGE, SearchQuery, VintedClient, VintedError
from .store import Store

DEFAULT_CONFIG = {
    "enabled": True,
    "interval": 120,          # Sekunden zwischen zwei Runden
    "domain": "de",
    "sources": [],            # gespeicherte Suchen (Spec-Dicts)
    "auto_searches": True,    # letzte Suchen automatisch beobachten
    "auto_brands": True,      # Lieblingsmarken aus dem Profil beobachten
    "auto_saved": True,       # zu gemerkten Inseraten passende Suchen beobachten
    "picks": True,            # mit Login: Vinteds Empfehlungen von der Startseite einbeziehen
    "label_checks": 2,        # Inseratsseiten je Wartung, um die Verkaufs-Prognose zu lernen
    "max_sources": 10,        # Abfragen pro Runde (klassischer Feed)
    "explore": True,          # Radar: zwischendurch passende Suchen scannen (Lückenfüller)
    "scan_rate": 30,          # Radar: höchstens so viele Anfragen pro Minute
    "explore_blocked": [],
    "hide_kids": True,        # Kinderartikel ausblenden (Kindergrößen, Kinder-Wörter, Kinder-Kategorie)
    "auto_blocked": [],       # automatisch beobachtete Suchen, die der Nutzer nicht will    # Radar: Lückenfüller, die der Nutzer nicht mehr will
    "detail_checks": 4,       # Inseratsseiten pro Runde (Likes, Angebote, Upload-Zeit)
    "cookie": "",             # optional: eigenes Vinted-Login
    "use_login": False,       # Login nur auf ausdrücklichen Wunsch verwenden (Risiko: Kontosperrung)
}


def login_cookie(cfg: dict) -> str:
    """Das Cookie, das tatsächlich gesendet wird: nur wenn der Login ausdrücklich eingeschaltet ist.
    Vinteds AGB verbieten automatisierte Abrufe; mit Login hängen sie an deinem Konto."""
    return (cfg.get("cookie") or "").strip() if cfg.get("use_login") else ""

MAX_COMBOS = 12
MAX_RESULT_ITEMS = 1500

# Seiten (à 96 Inserate) je Abfrage
DEPTHS = {"schnell": 2, "gruendlich": 30, "sehr_gruendlich": 100, "maximal": 400}
NEWEST = (100, 250, 500, 960, 2000, 5000)      # "nur die neuesten N" je Abfrage


def newest_n(depth: str) -> int | None:
    """'neueste_1000' -> 1000, sonst None."""
    if depth.startswith("neueste_"):
        try:
            return max(10, min(20000, int(depth.split("_", 1)[1])))
        except ValueError:
            return None
    return None


# ---------------------------------------------------------------------------
# Suchspezifikation -> einzelne Vinted-Abfragen
# ---------------------------------------------------------------------------

@dataclass
class SourceQuery:
    key: str
    label: str
    query: SearchQuery
    brand: str = ""
    term: str = ""
    exclude: tuple[str, ...] = ()
    origin: str = "manuell"      # manuell | suche | marke | gemerkt | passend
    strict_term: bool = True     # ohne Kategorie müssen alle Suchwörter im Titel stehen
    spec: dict | None = None     # die (bereinigte) Suche, aus der diese Abfrage stammt

    def matches(self, title: str, brand: str) -> bool:
        hay = normalize(f"{title} {brand}")
        if self.brand:
            bk, lb = _brand_key(self.brand), _brand_key(brand)
            brand_words = normalize(self.brand).split()
            if not ((lb and (bk in lb or lb in bk)) or all(w in hay for w in brand_words)):
                return False
        if self.term and self.strict_term:
            words = [w for w in normalize(self.term).replace("'", "").split() if len(w) >= 2]
            if not all(term_in(hay, w) for w in words):      # auch übersetzt ("pull" für "pullover")
                return False
        return not any(normalize(w) in hay for w in self.exclude if w.strip())


def clean_spec(spec: dict) -> dict:
    def lst(key):
        v = spec.get(key) or []
        if isinstance(v, str):
            v = [x for x in re.split(r"[,\n]", v)]
        return [str(x).strip() for x in v if str(x).strip()]

    cats = []
    for c in spec.get("categories") or []:
        if isinstance(c, dict) and c.get("id"):
            cats.append({"id": int(c["id"]), "title": str(c.get("title") or c["id"])})
        elif str(c).isdigit():
            cats.append({"id": int(c), "title": str(c)})

    def num(key):
        v = spec.get(key)
        try:
            return float(str(v).replace(",", ".")) if v not in (None, "") else None
        except ValueError:
            return None

    domain = spec.get("domain") or "de"
    return {
        "terms": lst("terms"),
        "brands": lst("brands"),
        "categories": cats,
        "conditions": [c for c in lst("conditions") if c in CONDITIONS],
        "sizes": lst("sizes"),
        "exclude": lst("exclude"),
        "price_from": num("price_from"),
        "price_to": num("price_to"),
        "domain": domain if domain in DOMAINS else "de",
        "name": str(spec.get("name") or "").strip(),
    }


def spec_label(spec: dict) -> str:
    if spec.get("name"):
        return spec["name"]
    parts = spec["brands"] + spec["terms"] + [c["title"] for c in spec["categories"]]
    return ", ".join(parts) or "Alle neuen Inserate"


def expand_spec(spec: dict, origin: str = "manuell") -> list[SourceQuery]:
    """Marken × Begriffe (bzw. jeweils einzeln) – Kategorien gelten für alle Abfragen."""
    spec = clean_spec(spec)
    cats = [str(c["id"]) for c in spec["categories"]]
    extra = {"catalog[]": cats} if cats else {}
    combos: list[tuple[str, str]] = []
    if spec["brands"] and spec["terms"]:
        combos = [(b, t) for b in spec["brands"] for t in spec["terms"]]
    elif spec["brands"]:
        combos = [(b, "") for b in spec["brands"]]
    elif spec["terms"]:
        combos = [("", t) for t in spec["terms"]]
    elif cats:
        combos = [("", "")]
    out = []
    for brand, term in combos[:MAX_COMBOS]:
        q = SearchQuery(text=" ".join(x for x in (brand, term) if x), domain=spec["domain"],
                        price_from=spec["price_from"], price_to=spec["price_to"],
                        conditions=spec["conditions"], order="newest_first", extra_params=dict(extra))
        raw = json.dumps([q.cache_key(), brand, term, spec["exclude"]], sort_keys=True)
        key = hashlib.sha1(raw.encode()).hexdigest()[:12]
        label = " ".join(x for x in (brand, term) if x) or "alles"
        if spec["categories"]:
            label += " in " + ", ".join(c["title"] for c in spec["categories"][:2])
        out.append(SourceQuery(key=key, label=label, query=q, brand=brand, term=term,
                               exclude=tuple(spec["exclude"]), origin=origin, strict_term=not cats,
                               spec=spec))
    return out


# ---------------------------------------------------------------------------
# Kennzahlen je Inserat
# ---------------------------------------------------------------------------

_UPLOAD_RE = re.compile(r"(\d+)\s*(sek|sec|s\b|min|m\b|h|std|stunde|hour|tag|day|d\b|jour|giorn|dia|woche|week|monat|month)", re.I)


def parse_upload_text(text: str) -> float | None:
    """'12 Min.' -> 720 s, 'wenigen Sek.' -> 10 s, '1 h' -> 3600 s."""
    t = normalize(text or "")
    if not t:
        return None
    if re.search(r"sek|sec|gerade|now|instant", t) and not re.search(r"\d", t):
        return 10
    m = _UPLOAD_RE.search(t)
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2).lower()
    mult = (1 if unit.startswith(("sek", "sec", "s")) else
            60 if unit.startswith(("min", "m")) and not unit.startswith("mon") else
            3600 if unit.startswith(("h", "std", "stunde", "hour")) else
            7 * 86400 if unit.startswith(("woche", "week")) else
            30 * 86400 if unit.startswith(("monat", "month")) else 86400)
    return n * mult


def estimate_upload(l: dict, clock: tuple[float, int, float] | None, now: float) -> tuple[float, str]:
    """Geschätzter Upload-Zeitpunkt und Hinweis (z. B. 'erneut eingestellt')."""
    note = ""
    t_id = None
    if clock:
        t_ref, id_ref, rate = clock
        t_id = t_ref - (id_ref - l["id"]) / max(rate, 1)
        t_id = min(t_id, now)
    up = parse_upload_text(l.get("upload_text") or "")
    if up is not None and l.get("detail_checked"):
        t_text = l["detail_checked"] - up
        if t_id is not None and t_id < t_text - 6 * 3600:
            note = "erneut hochgeladen/gepusht"
        return min(t_text, l["first_seen"]), note
    if l.get("seen_in_new"):
        if t_id is not None and t_id < l["first_seen"] - 6 * 3600:
            return t_id, "erneut hochgeladen/gepusht"
        return l["first_seen"] if t_id is None else max(min(t_id, l["first_seen"]), l["first_seen"] - 3600), note
    if t_id is not None:
        return min(t_id, l["first_seen"]), note
    return l["first_seen"], note


# Wörter, die nichts über das Produkt sagen (für automatische Suchen zu Gemerktem)
GENERIC_WORDS = {"vintage", "original", "neu", "new", "top", "damen", "herren", "women", "men", "unisex",
                 "groesse", "size", "selten", "rare", "retro", "style", "oversize", "oversized", "kinder"}

TOP_MAX_AGE_MIN = 120      # "gefragt & frisch": Flamme und höchstens 2 Std. online


def enrich(rows: list[dict], profile: Profile, clock, now: float | None = None) -> list[dict]:
    now = now or time.time()
    out = []
    for l in rows:
        d = dict(l)
        d["sources"] = json.loads(l["sources"]) if isinstance(l.get("sources"), str) else (l.get("sources") or [])
        up_ts, note = estimate_upload(l, clock, now)
        age_min = max(0.0, (now - up_ts) / 60)
        d["upload_ts"] = up_ts
        d["age_min"] = round(age_min, 1)
        d["upload_note"] = note
        favs = l.get("favs") or 0
        d["likes_per_hour"] = round(favs / max(age_min / 60, 0.25), 2)
        observed_h = (now - l["first_seen"]) / 3600
        d["likes_gained"] = favs - (l.get("first_favs") or 0)
        ref = l.get("ref_median")
        d["discount_pct"] = round((ref - l["price"]) / ref * 100, 1) if ref else None
        # Nachfrage 0..1: Likes pro Stunde, Flamme, Angebote
        demand = 1 - math.exp(-d["likes_per_hour"] / 6)
        if l.get("hot"):
            demand += 0.5
        if l.get("offers"):
            demand += min(l["offers"], 5) / 8
        elif l.get("demand_text"):
            demand += 0.3
        d["demand"] = round(min(1.5, demand), 3)
        # Flamme = Vinted selbst markiert das Inserat als gefragt (Badge oder Angebots-Hinweis)
        d["vinted_flame"] = bool(l.get("hot") or l.get("offers") or l.get("demand_text"))
        # eigene Messung: schnell viele Likes seit dem Upload
        d["many_likes"] = favs >= 3 and d["likes_per_hour"] >= 6
        d["is_hot"] = d["vinted_flame"] or d["many_likes"]
        p, reasons = profile.score(l)
        d["personal"] = round(p, 3)
        d["personal_reasons"] = reasons
        disc = d["discount_pct"] or 0
        deal = max(0.0, min(1.0, disc / 50))
        d["suspicious"] = disc >= 80
        if d["suspicious"]:
            deal *= 0.5      # oft Platzhalterpreis, Fake oder Defekt
        if (l.get("ref_n") or 0) < 4:
            deal *= 0.6      # unsicherer Vergleichspreis
        # Frische: in den ersten Stunden stark, danach langsam auslaufend (1 Tag alt zählt noch etwas)
        fresh = 0.7 * math.exp(-age_min / 180) + 0.3 * math.exp(-age_min / 1440)
        d["fresh"] = round(fresh, 3)
        # Je mehr der Feed über dich weiß, desto stärker zählt "passt zu dir" (12 % … 30 %)
        w_me = 0.12 + 0.18 * profile.confidence
        rest = (1 - w_me) / 0.88
        d["score"] = round(100 * (rest * (0.34 * deal + 0.24 * min(1, d["demand"]) + 0.30 * fresh)
                                  + w_me * (p + 1) / 2), 1)
        # ganz oben: Vinted-Flamme und seit weniger als 2 Stunden online
        d["top"] = d["vinted_flame"] and age_min < TOP_MAX_AGE_MIN
        reasons_all = []
        if d["discount_pct"] is not None and disc > 0:
            src = {"aehnlich_zustand": "ähnlichen Inseraten im selben Zustand",
                   "aehnlich": "ähnlichen Inseraten", "quelle": "dieser Suche"}.get(l.get("ref_method"), "")
            reasons_all.append(f"{round(disc)} % unter Median von {l.get('ref_n')} {src}")
        if l.get("hot"):
            reasons_all.append("Vinted-Flamme: sehr gefragt")
        if l.get("demand_text"):
            reasons_all.append(l["demand_text"])
        if favs:
            reasons_all.append(f"{favs} {'Like' if favs == 1 else 'Likes'} in {fmt_age(age_min)}")
        reasons_all += reasons
        d["reasons"] = reasons_all
        out.append(d)
    return out


def fmt_age(minutes: float) -> str:
    if minutes < 1:
        return "unter 1 Min."
    if minutes < 60:
        return f"{round(minutes)} Min."
    if minutes < 48 * 60:
        return f"{minutes / 60:.1f} Std.".replace(".", ",")
    return f"{round(minutes / 1440)} Tagen"


def apply_filters(items: list[dict], f: dict) -> list[dict]:
    sizes = parse_size_list(",".join(f.get("sizes") or []) if isinstance(f.get("sizes"), list) else f.get("sizes") or "")
    conds = set(f.get("conditions") or [])
    cond_labels = {"neu_mit_etikett": "mit etikett", "neu_ohne_etikett": "ohne etikett", "sehr_gut": "sehr gut",
                   "gut": "gut", "zufriedenstellend": "zufrieden"}
    out = []
    for d in items:
        if f.get("max_age_h") and d["age_min"] > float(f["max_age_h"]) * 60:
            continue
        # Abstand zum Median ähnlicher Inserate: von … bis … % darunter
        lo, hi = f.get("min_discount"), f.get("max_discount")
        if lo not in (None, "") or hi not in (None, ""):
            if d["discount_pct"] is None:
                continue
            if lo not in (None, "") and d["discount_pct"] < float(lo):
                continue
            if hi not in (None, "") and d["discount_pct"] > float(hi):
                continue
        if f.get("max_price") not in (None, "") and d["price"] > float(f["max_price"]):
            continue
        if f.get("min_likes") not in (None, "") and (d.get("favs") or 0) < int(f["min_likes"]):
            continue
        if f.get("only_hot") and not d["is_hot"]:
            continue
        if f.get("only_flame") and not d["vinted_flame"]:
            continue
        if f.get("only_top") and not d.get("top"):
            continue
        if f.get("hide_business") and d.get("business"):
            continue
        if f.get("hide_promoted") and d.get("promoted"):
            continue
        if f.get("hide_suspicious") and d.get("suspicious"):
            continue
        if f.get("hide_pushed") and d.get("upload_note"):
            continue
        if f.get("hide_kids") and is_kids(d):
            continue
        if f.get("hide_junk", True) and is_junk(d):
            continue          # Gewinnspiel, Tausch, Suchanzeige, Platzhalterpreis
        if sizes and normalize(d.get("size") or "").replace(",", ".") not in sizes:
            continue
        if conds:
            c = normalize(d.get("condition") or "")
            if not any(cond_labels[x] in c for x in conds if x in cond_labels):
                continue
        out.append(d)
    return out


_BASE_SORTS = {
    "score": lambda d: -d["score"],
    "newest": lambda d: d["age_min"],
    "discount": lambda d: -(d["discount_pct"] or -999),
    "likes": lambda d: -d["likes_per_hour"],
    "price": lambda d: d["price"],
}
# Bei jeder Sortierung stehen Inserate mit Flamme, die unter 2 Std. online sind, ganz oben
# (untereinander die neuesten zuerst); danach folgt der Rest in der gewählten Sortierung.
SORTS = {k: (lambda f: lambda d: (0, d["age_min"], 0) if d.get("top") else (1, 0, f(d)))(f)
         for k, f in _BASE_SORTS.items()}


def diversify(items: list[dict], window: int = 30, recent: int = 8, penalty: float = 7.0) -> list[dict]:
    """Abwechslung: fast gleiche Inserate (gleiche Marke, ähnlicher Titel) nicht direkt hintereinander.

    Die Liste muss schon nach Bewertung sortiert sein; der Block "Flamme & unter 2 Std." bleibt oben.
    """
    from .profile import example
    head = [d for d in items if d.get("top")]
    pool = [d for d in items if not d.get("top")]
    ex = {d["id"]: example(d) for d in pool[:300]}
    out: list[dict] = []
    while pool:
        best_i, best_v = 0, None
        for i, d in enumerate(pool[:window]):
            e = ex.get(d["id"])
            dup = 0
            if e:
                for o in out[-recent:]:
                    f = ex.get(o["id"])
                    if f and e["brand"] == f["brand"] and e["toks"] and f["toks"] and \
                            len(e["toks"] & f["toks"]) / len(e["toks"] | f["toks"]) >= 0.5:
                        dup += 1
            v = d["score"] - penalty * dup
            if best_v is None or v > best_v:
                best_i, best_v = i, v
        out.append(pool.pop(best_i))
        if len(out) >= 300:
            out += pool
            break
    return head + out


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------

class FeedEngine:
    def __init__(self, store: Store, delay: float = 1.0):
        self.store = store
        cfg = {**DEFAULT_CONFIG, **(store.get_setting("feed_config") or {})}
        self.client = VintedClient(delay=delay, cookie=login_cookie(cfg))
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._cycle_lock = threading.Lock()
        self.cycle_no = 0
        self.status = {"running": False, "last_cycle": None, "last_duration": None, "last_error": None,
                       "last_new": 0, "next_run": None, "sources": [], "phase": "wartet"}
        self._profile_cache: tuple[float, Profile] | None = None
        self._index_lock = threading.Lock()

    # ---------- Konfiguration ----------
    @property
    def config(self) -> dict:
        return {**DEFAULT_CONFIG, **(self.store.get_setting("feed_config") or {})}

    def update_config(self, changes: dict) -> dict:
        cfg = self.config
        for k in DEFAULT_CONFIG:
            if k in changes:
                cfg[k] = changes[k]
        cfg["interval"] = max(45, int(cfg["interval"]))
        cfg["max_sources"] = max(1, min(30, int(cfg["max_sources"])))
        cfg["detail_checks"] = max(0, min(20, int(cfg["detail_checks"])))
        cfg["scan_rate"] = max(10, min(120, int(cfg.get("scan_rate") or 30)))
        cfg["sources"] = [clean_spec(s) for s in cfg["sources"]]
        cfg["use_login"] = bool(cfg.get("use_login"))
        self.store.set_setting("feed_config", cfg)
        if login_cookie(cfg) != self.client.cookie:
            self.client.set_cookie(login_cookie(cfg))     # neues Cookie oder Login an/aus
        self._wake.set()
        return cfg

    def profile(self) -> Profile:
        now = time.time()
        if self._profile_cache and now - self._profile_cache[0] < 20:
            return self._profile_cache[1]
        events = self.store.events(since=now - 90 * 86400)
        ids = [e["listing_id"] for e in events if e["listing_id"]]
        prof = build_profile(events, self.store.get_listings(ids), now)
        self._profile_cache = (now, prof)
        return prof

    def invalidate_profile(self):
        self._profile_cache = None

    def active_sources(self) -> list[SourceQuery]:
        cfg = self.config
        out: list[SourceQuery] = []
        for spec in cfg["sources"]:
            out += expand_spec({**spec, "domain": spec.get("domain") or cfg["domain"]}, "manuell")
        prof = self.profile()
        if cfg["auto_searches"]:
            for spec in prof.searches[:12]:       # deine letzten Suchen regelmäßig erneut prüfen
                out += expand_spec(spec, "suche")
        if cfg["auto_brands"]:
            # nur Marken, die mehrfach angeklickt/gemerkt wurden
            for name in prof.summary(5)["clicked_brands"][:3]:
                out += expand_spec({"brands": [name], "domain": cfg["domain"]}, "marke")
        if cfg.get("auto_saved", True):
            # zu gemerkten Inseraten: Marke + typischer Begriff (z. B. "Ralph Lauren" + "polo")
            for spec in self.saved_specs(prof)[:3]:
                out += expand_spec({**spec, "domain": cfg["domain"]}, "gemerkt")
        blocked = set(cfg.get("auto_blocked") or [])
        seen, uniq = set(), []
        for s in out:
            if s.origin != "manuell" and s.key in blocked:
                continue          # automatische Suche, die du abgewählt hast
            if s.key not in seen:
                seen.add(s.key)
                uniq.append(s)
        return uniq

    def sources_for_cycle(self) -> list[SourceQuery]:
        srcs = self.active_sources()
        n = self.config["max_sources"]
        if len(srcs) <= n:
            return srcs
        # Manuelle Quellen immer, den Rest reihum
        manual = [s for s in srcs if s.origin == "manuell"][:n]
        rest = [s for s in srcs if s.origin != "manuell"]
        k = n - len(manual)
        if k <= 0 or not rest:
            return manual
        start = (self.cycle_no * k) % len(rest)
        return manual + (rest[start:] + rest[:start])[:k]

    # ---------- Hintergrund-Thread ----------
    def start(self):
        if self._thread and self._thread.is_alive():
            if not self._stop.is_set():
                return
            self._wake.set()
            self._thread.join(timeout=5)       # wurde gerade gestoppt: erst sauber beenden
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="feed", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()

    def trigger(self):
        self._wake.set()

    def _loop(self):
        while not self._stop.is_set():
            cfg = self.config
            started = time.time()
            if cfg["enabled"] and self.active_sources():
                try:
                    self.run_cycle()
                except Exception as e:  # Feed soll weiterlaufen
                    self.status["last_error"] = str(e)
                    traceback.print_exc()
            wait = max(5.0, cfg["interval"] - (time.time() - started))
            self.status["next_run"] = time.time() + wait
            self.status["phase"] = "wartet" if cfg["enabled"] else "pausiert"
            self._wake.wait(wait)
            self._wake.clear()

    # ---------- Eine Runde ----------
    def run_cycle(self) -> dict:
        with self._cycle_lock:
            t0 = time.time()
            self.status.update(running=True, phase="lädt neue Inserate", last_error=None)
            self.cycle_no += 1
            sources = self.sources_for_cycle()
            polled = self.store.get_setting("polled", {}) or {}
            new_total = 0
            errors = []
            src_status = []
            for sq in sources:
                last = polled.get(sq.key)
                baseline = bool(last and t0 - last < max(1800, self.config["interval"] * 4))
                try:
                    self.prepare(sq)
                    new_ids, n = self._poll_source(sq, baseline)
                    new_total += len(new_ids)
                    polled[sq.key] = time.time()
                    src_status.append({"key": sq.key, "label": sq.label, "origin": sq.origin,
                                       "new": len(new_ids) if baseline else 0, "seen": n, "ok": True})
                except VintedError as e:
                    errors.append(f"{sq.label}: {e}")
                    src_status.append({"key": sq.key, "label": sq.label, "origin": sq.origin, "ok": False,
                                       "error": str(e)})
                    if "abgelehnt" in str(e):
                        break    # Vinted bremst – Runde abbrechen
            self.store.set_setting("polled", {k: v for k, v in polled.items() if t0 - v < 86400})
            self.status["phase"] = "prüft vielversprechende Inserate"
            try:
                self._detail_checks()
            except VintedError as e:
                errors.append(str(e))
            self.status["phase"] = "berechnet Vergleichspreise"
            self.refresh_references()
            if self.cycle_no % 30 == 1:
                self.store.prune()
            self.status.update(running=False, last_cycle=time.time(), last_duration=round(time.time() - t0, 1),
                               last_new=new_total, sources=src_status,
                               last_error="; ".join(errors) or None)
            return self.status

    def _poll_source(self, sq: SourceQuery, baseline: bool) -> tuple[list[int], int]:
        new_ids: list[int] = []
        seen = 0
        for page in (1, 2):
            listings, _ = self.client.fetch_page(sq.query, page)
            if listings:
                self.store.record_id_clock(max(l.id for l in listings))
            matched = [l for l in listings if sq.matches(l.title, l.brand)]
            seen += len(matched)
            ids = self.store.upsert_listings(matched, sq.query.domain, sq.key, from_new_feed=True,
                                             baseline=baseline)
            new_ids += ids
            # Seite 2 nur, wenn auf Seite 1 alles neu war (sonst sind Lücken unwahrscheinlich)
            if not baseline or len(listings) < PER_PAGE or len(ids) < len(matched) * 0.9:
                break
        return new_ids, seen

    def _detail_checks(self):
        n = self.config["detail_checks"]
        if n <= 0:
            return
        now = time.time()
        rows = self.store.listings_since(now - 6 * 3600)
        cands = []
        for l in rows:
            if l["gone"] or now - l["first_seen"] > 6 * 3600:
                continue
            if l["detail_checked"] and now - l["detail_checked"] < 20 * 60:
                continue
            disc = ((l["ref_median"] - l["price"]) / l["ref_median"] * 100) if l["ref_median"] else 0
            favs = l["favs"] or 0
            if disc < 15 and favs < 2 and not l["hot"]:
                continue
            prio = disc / 10 + favs * 2 + (5 if l["hot"] else 0) - (now - l["first_seen"]) / 1800
            cands.append((prio, l))
        cands.sort(key=lambda x: -x[0])
        for _, l in cands[:n]:
            det = self.client.fetch_item(l["url"])
            if det.gone:
                self.store.update_details(l["id"], gone=1, detail_checked=time.time())
                continue
            extra = {"favs": det.favourites} if det.favourites is not None else {}
            self.store.update_details(
                l["id"], detail_checked=time.time(), **extra,
                upload_text=det.upload_text or None, demand_text=det.demand_text or None,
                offers=det.offers, reserved=int(det.reserved),
                category_path=" › ".join(det.category_path) or None,
                hot=1 if (l["hot"] or det.demand_text) else 0)

    INDEX_DAYS = 7            # Vergleichsinserate der letzten 7 Tage …
    INDEX_MAX = 25000         # … höchstens die neuesten 25.000
    REF_BATCH = 400           # Vergleichspreise pro Durchgang (neueste zuerst)

    def price_index(self, now: float | None = None):
        """Preis-Index, zwischengespeichert. Neu gebaut, wenn er alt ist oder viel Neues dazukam."""
        now = now or time.time()
        with self._index_lock:
            cached = getattr(self, "_index_cache", None)
            if cached:
                built, size, index, fallback = cached
                fresh = self.store.count_new_since(built)
                if now - built < 600 and fresh < max(20, 0.1 * size):
                    return index, fallback
            pool = self.store.index_pool(now - self.INDEX_DAYS * 86400, self.INDEX_MAX)
            index, fallback = PriceIndex(pool), source_medians(pool)
            self._index_cache = (now, len(pool), index, fallback)
            return index, fallback

    def refresh_references(self, extra_targets: list[dict] | None = None) -> None:
        """Vergleichspreise nur für Inserate berechnen, die gerade aktiv sind und noch keinen
        (oder einen über 30 Min. alten) haben. Früher wurden bei jedem Durchgang alle neu berechnet –
        bei Zehntausenden Inseraten dauerte das Minuten und legte alles lahm."""
        now = time.time()
        targets = self.store.ref_targets(now - 3 * 3600, now - 1800, self.REF_BATCH)
        if extra_targets:
            ids = {t["id"] for t in targets}
            targets += [t for t in extra_targets if t["id"] not in ids]
        if not targets:
            return
        index, fallback = self.price_index(now)
        self.store.update_refs({t["id"]: index.reference(t, fallback) for t in targets})

    # ---------- Feed abfragen ----------
    def saved_specs(self, prof) -> list[dict]:
        """Suchen, die zu deinen gemerkten Inseraten passen: Marke + wichtigstes Titelwort."""
        from .profile import brand_tokens
        from .pricing import STOPWORDS
        counts: dict[tuple[str, str], float] = {}
        names: dict[tuple[str, str], tuple[str, str]] = {}
        for e in prof.liked:
            if not e.get("saved"):
                continue
            # Wörter in Titel-Reihenfolge; das erste nach der Marke ist meist die Modellreihe
            # ("Nike Dunk Low Panda" -> dunk, "Levi's 501 Jeans" -> 501)
            order = [t for t in re.findall(r"[a-z0-9]+", normalize(e["title"]))
                     if t in e["toks"] and len(t) >= 3 and t not in STOPWORDS and t not in GENERIC_WORDS]
            order = list(dict.fromkeys(order))
            if not order:
                continue
            term = max(order, key=lambda t: prof.words.get(t, 0) + 0.5 / (order.index(t) + 1))
            key = (e["brand"], term)
            counts[key] = counts.get(key, 0) + e["w"]
            names[key] = (prof.brand_names.get(e["brand"], ""), term)
        out = []
        for key, _ in sorted(counts.items(), key=lambda kv: -kv[1]):
            brand, term = names[key]
            out.append({"brands": [brand], "terms": [term]} if brand else {"terms": [term]})
        return out

    def clicked_ids(self) -> set[int]:
        return {e["listing_id"] for e in self.store.events(since=time.time() - 60 * 86400, types=("click",))}

    def hidden_ids(self) -> set[int]:
        return {e["listing_id"] for e in self.store.events(since=time.time() - 60 * 86400, types=("hide",))}

    def saved_ids(self) -> set[int]:
        return {e["listing_id"] for e in self.store.events(since=time.time() - 60 * 86400, types=("save",))}

    def feed(self, filters: dict, sort: str = "score", limit: int = 150) -> dict:
        now = time.time()
        max_age_h = float(filters.get("max_age_h") or 24)
        active = {s.key: s for s in self.active_sources()}
        rows = [l for l in self.store.listings_since(now - (max_age_h + 1) * 3600)
                if not l["gone"] and not l.get("reserved") and set(json.loads(l["sources"] or "[]")) & active.keys()]
        hidden, saved, clicked = self.hidden_ids(), self.saved_ids(), self.clicked_ids()
        rows = [l for l in rows if l["id"] not in hidden]
        items = enrich(rows, self.profile(), self.store.id_clock(), now)
        seen = self.store.impressions([d["id"] for d in items])
        for d in items:
            d["saved"] = d["id"] in saved
            d["source_labels"] = [active[k].label for k in d["sources"] if k in active][:3]
            # Schon mehrfach oben gezeigt, aber nie angeklickt: rückt langsam nach unten,
            # damit oben immer wieder Neues steht
            n_seen = seen.get(d["id"], 0)
            d["seen_count"] = n_seen
            if n_seen >= 3 and d["id"] not in clicked and not d["saved"]:
                d["score"] = round(d["score"] - min(15.0, 3.0 * (n_seen - 2)), 1)
        total = len(items)
        items = apply_filters(items, {"hide_kids": self.config.get("hide_kids", True), **filters,
                                      "max_age_h": max_age_h})
        if filters.get("unseen"):
            items = [d for d in items if d["seen_count"] < 2 or d["id"] in clicked or d["saved"]]
        items.sort(key=SORTS.get(sort, SORTS["score"]))
        if sort == "score":
            items = diversify(items)
        page = items[:limit]
        if filters.get("mark_seen"):
            self.store.record_impressions([d["id"] for d in page[:24]], now)
        return {"items": page, "matching": len(items), "tracked": total,
                "status": self.public_status(), "now": now}

    def run_now(self) -> None:
        """Sofort eine Runde starten, auch wenn der Feed pausiert ist."""
        if self.config["enabled"] and self._thread and self._thread.is_alive():
            self.trigger()
        elif not self._cycle_lock.locked():
            threading.Thread(target=self._safe_cycle, daemon=True).start()

    def _safe_cycle(self):
        try:
            self.run_cycle()
        except Exception as e:
            self.status["last_error"] = str(e)
            traceback.print_exc()

    def saved(self) -> list[dict]:
        ids = list(self.saved_ids() - self.hidden_ids())
        rows = list(self.store.get_listings(ids).values())
        items = enrich(rows, self.profile(), self.store.id_clock())
        items.sort(key=lambda d: d["age_min"])
        for d in items:
            d["saved"] = True
        return items

    def public_status(self) -> dict:
        cfg = self.config
        srcs = self.active_sources()
        return {**self.status, "enabled": cfg["enabled"], "interval": cfg["interval"],
                "active_sources": [{"key": s.key, "label": s.label, "origin": s.origin} for s in srcs],
                "tracked_total": self.store.count_listings(), "logged_in": bool(login_cookie(cfg)),
                "login_saved": bool(cfg.get("cookie")),
                "login_problem": self.client.cookie_error if login_cookie(cfg) and not self.client.login_active() else None,
                "flames_24h": self.store.count_flames(time.time() - 86400),
                "requests": self.client.requests}

    # ---------- Einmalige Suche (Tab "Suche") ----------
    # ---------- Marken exakt filtern (Vinted-Marken-ID statt Textsuche) ----------
    def prepare(self, sq: SourceQuery) -> SourceQuery:
        """Ersetzt die Marken-Textsuche durch Vintags exakten Marken-Filter, sobald die ID bekannt ist."""
        if not sq.brand or "brand_ids[]" in sq.query.extra_params:
            return sq
        bid = self.brand_id(sq.brand, sq.query.domain)
        if bid:
            sq.query.extra_params = {**sq.query.extra_params, "brand_ids[]": [bid]}
            sq.query.text = sq.term
        return sq

    def brand_id(self, name: str, domain: str) -> str | None:
        cache = self.store.get_setting("brand_ids", {}) or {}
        key = _brand_key(name)
        hit = cache.get(key)
        if hit and (hit.get("id") or time.time() - hit.get("ts", 0) < 86400):
            return hit.get("id")
        bid = None
        try:
            listings, _ = self.client.fetch_page(SearchQuery(text=name, domain=domain, order="relevance"), 1)
            cand = [l for l in listings if _brand_key(l.brand) == key] or \
                   [l for l in listings if key in _brand_key(l.brand)]
            for l in cand[:2]:
                det = self.client.fetch_item(l.url)
                if det.brand_id:
                    bid = det.brand_id
                    break
        except VintedError:
            return None
        cache[key] = {"id": bid, "name": name, "ts": time.time()}
        self.store.set_setting("brand_ids", cache)
        return bid

    # ---------- Suche (Tab "Suche") ----------
    def _search_one(self, sq: SourceQuery, budget: int, report, cancelled, polled: dict,
                    n_newest: int | None = None):
        """Eine Teilabfrage laden: schnell (2 Seiten), nur die neuesten N oder gründlich (Preisbänder)."""
        self.prepare(sq)
        matches = lambda l, sq=sq: sq.matches(l.title, l.brand)
        if n_newest:
            r = crawl_newest(self.client, sq.query, n_newest, matches=matches, progress=report,
                             cancelled=cancelled, budget=budget)
            res = {"listings": r.listings, "weights": r.weights, "population": r.population,
                   "exact": r.population_exact, "pages": r.pages, "complete": r.complete,
                   "raw_total": r.raw_total, "stopped": r.stopped_reason, "errors": r.errors}
            return res, False, True
        if budget <= 2:
            listings, pag = self.client.search(sq.query, pages=budget)
            matched = [l for l in listings if matches(l)]
            total = int(pag.get("total_entries") or 0) if str(pag.get("total_entries", "")).isdigit() else 0
            share = len(matched) / len(listings) if listings else 0
            population = max(len(matched), round(total * share))
            res = {"listings": matched, "weights": {l.id: 1.0 for l in matched}, "population": population,
                   "exact": total < 960, "pages": min(budget, max(1, -(-len(listings) // 96))),
                   "complete": total and len(listings) >= total, "raw_total": total, "stopped": "",
                   "errors": []}
            baseline = bool(polled.get(sq.key) and time.time() - polled[sq.key] < 1800)
            return res, baseline, sq.query.order == "newest_first"
        r = crawl(self.client, sq.query, budget, matches=matches, progress=report, cancelled=cancelled)
        res = {"listings": r.listings, "weights": r.weights, "population": r.population,
               "exact": r.population_exact, "pages": r.pages, "complete": r.complete,
               "raw_total": r.raw_total, "stopped": r.stopped_reason, "errors": r.errors}
        return res, False, False

    def search(self, spec: dict, depth: str = "schnell", log: bool = True,
               progress=None, cancelled=lambda: False) -> dict:
        """depth: schnell (2 Seiten) | gruendlich | sehr_gruendlich | maximal (Seiten je Abfrage)."""
        spec = clean_spec(spec)
        sources = expand_spec(spec, "suche")
        if not sources:
            raise ValueError("Bitte mindestens einen Begriff, eine Marke oder eine Kategorie angeben.")
        n_newest = newest_n(depth)
        budget = (min(400, math.ceil(n_newest / PER_PAGE) * 2 + 40) if n_newest
                  else DEPTHS.get(depth, DEPTHS["schnell"]))
        if log:
            self.store.add_event("search", payload={k: spec[k] for k in
                                 ("terms", "brands", "categories", "conditions", "sizes", "exclude",
                                  "price_from", "price_to", "domain")})
            self.invalidate_profile()
        polled = self.store.get_setting("polled", {}) or {}
        found: dict[int, set[str]] = {}
        weights: dict[int, float] = {}
        per_source = []
        warnings: list[str] = []
        stop_all = False
        state = {"source": 0, "sources": len(sources), "label": "", "pages": 0, "budget": budget * len(sources),
                 "loaded": 0, "known_total": 0, "phase": "startet"}
        done_pages = 0

        def report(p: dict):
            state.update(p)
            state["pages"] = done_pages + p.get("pages", 0)
            if progress:
                progress(dict(state))

        for i, sq in enumerate(sources):
            if cancelled():
                break
            state.update(source=i + 1, label=sq.label)
            report({"phase": "ermittelt Marke" if sq.brand else "startet", "pages": 0})
            try:
                res, baseline, from_new = self._search_one(sq, budget, report, cancelled, polled, n_newest)
            except VintedError as e:
                warnings.append(f"{sq.label}: {e}")
                per_source.append({"label": sq.label, "loaded": 0, "population": 0, "exact": False,
                                   "complete": False, "pages": 0, "mean": None, "median": None,
                                   "mean_clean": None, "exact_brand": False, "stopped": "fehler",
                                   "error": str(e)})
                if "abgelehnt" in str(e):
                    break
                continue
            warnings.extend(f"{sq.label}: {e}" for e in res.get("errors", [])[:2])
            if res["stopped"] == "vinted_bremst":
                stop_all = True
            done_pages += res["pages"]
            matched = res["listings"]
            self.store.upsert_listings(matched, sq.query.domain, sq.key, from_new_feed=from_new, baseline=baseline)
            if from_new:
                polled[sq.key] = time.time()
            if matched:
                self.store.record_id_clock(max(l.id for l in matched))
            for l in matched:
                found.setdefault(l.id, set()).add(sq.label)
                weights.setdefault(l.id, res["weights"].get(l.id, 1.0))
            ws = weighted_stats([(l.price, res["weights"].get(l.id, 1.0)) for l in matched])
            per_source.append({"label": sq.label, "loaded": len(matched), "population": res["population"],
                               "exact": res["exact"], "complete": bool(res["complete"]), "pages": res["pages"],
                               "mean": ws["mean"], "median": ws["median"], "mean_clean": ws["mean_clean"],
                               "exact_brand": "brand_ids[]" in sq.query.extra_params,
                               "stopped": res["stopped"]})
            if stop_all:
                break
        self.store.set_setting("polled", polled)
        report({"phase": "berechnet Vergleichspreise", "pages": 0})
        rows = list(self.store.get_listings(list(found)).values())
        self.refresh_references(extra_targets=rows)
        rows = list(self.store.get_listings(list(found)).values())
        hidden, saved = self.hidden_ids(), self.saved_ids()
        items = enrich([r for r in rows if r["id"] not in hidden], self.profile(), self.store.id_clock())
        for d in items:
            d["saved"] = d["id"] in saved
            d["source_labels"] = sorted(found.get(d["id"], []))
        pw = [(d["price"], weights.get(d["id"], 1.0)) for d in items]
        st = weighted_stats(pw)
        raw = price_stats([d["price"] for d in items])
        currency = next((d["currency"] for d in items if d.get("currency")), DOMAINS[spec["domain"]][1])
        items.sort(key=SORTS["score"])
        population = sum(p["population"] for p in per_source)
        return {"spec": spec, "label": spec_label(spec), "depth": depth,
                "stats": st, "stats_loaded": raw.__dict__, "per_source": per_source,
                "histogram": weighted_histogram(pw), "items": items[:MAX_RESULT_ITEMS],
                "items_total": len(items), "currency": currency,
                "population": population, "population_exact": all(p["exact"] for p in per_source),
                "loaded": len(items), "complete": all(p["complete"] for p in per_source),
                "cancelled": cancelled(), "warnings": warnings, "fetched_at": time.time(),
                "newest": n_newest}
