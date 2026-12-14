"""Markt-Scanner (Version 3): findet ohne gespeicherte Suchen die Inserate mit dem meisten Gewinn.

Wie er arbeitet
---------------
* **Ganz Vinted in Bereichen.** Der Katalog wird in rund 140 Bereiche geteilt (z. B. „Herren ›
  Schuhe › Sneaker“, „Elektronik › Videospiele & Konsolen“). Jeder Bereich ist eine eigene
  „Neueste zuerst“-Abfrage. Weil Vinted pro Abfrage nur alle ~2 Minuten Neues liefert und das Tempo
  begrenzt ist, kann man nicht alles sehen. Der Scanner lernt deshalb, welche Bereiche sich lohnen
  (Gewinn pro Abruf), und fragt die öfter ab. Jeder Bereich wird trotzdem mindestens stündlich
  besucht, damit die Marktdaten vollständig bleiben.
* **Marktdaten.** Jedes gesehene Inserat wird gespeichert. Verschwindet eines kurz nach dem
  Einstellen aus der Liste, wird seine Seite geprüft: verkauft (mit Preis) oder gelöscht. Dazu kommt
  eine Stichprobe, die nach 6 Std., 1, 3 oder 7 Tagen nachgeprüft wird. Daraus entstehen
  Verkaufspreise, Verkaufsquoten und Verkaufsdauer je Marke und Kategorie.
* **Bewertung.** Aus diesen Daten schätzt ``valuation`` den Wiederverkaufswert jedes neuen Inserats,
  zieht Preis, Käuferschutz und Versand ab und gewichtet mit der Sicherheit der Schätzung und der
  Verkaufschance.
"""

from __future__ import annotations

import math
import random
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .mstore import MarketStore
from .radar import SourceClock, disappeared
from .scraper import PER_PAGE, SearchQuery, VintedError
from .valuation import MarketIndex, assess, brand_key, buyer_fee, paid_price
from .analysis import normalize
from .words import is_junk, is_kids

# Welche Teile des Katalogs gescannt werden: bei Mode die Unterkategorien (Jacken, Sneaker …),
# sonst die Bereiche darunter. Kinderkleidung bleibt außen vor (wenig Wiederverkaufswert).
DEEP_ROOTS = {"Damen": ("Kleidung", "Schuhe", "Taschen", "Accessoires"),
              "Herren": ("Kleidung", "Schuhe", "Accessoires")}
FLAT_ROOTS = ("Designerartikel", "Elektronik", "Hobby- & Sammlerartikel", "Home", "Bücher & andere Medien")
EXTRA = ("Damen › Beauty › Parfums", "Herren › Körper- & Gesichtspflege", "Kinder › Spielzeug",
         "Kinder › Kinderwagen, Tragen & Autositze")
SKIP_WORDS = ("Unterwäsche", "Nachtwäsche", "Socken", "Umstandskleidung", "Kostüme", "Kleiderhüllen",
              "Essen", "Zeitschriften", "Büromaterial")

DEFAULT_CONFIG = {
    "enabled": True,
    "domain": "de",
    "min_price": 10.0,       # darunter lohnt Weiterverkaufen kaum
    "max_price": None,       # dein Budget pro Kauf (optional) – wird schon bei Vinted gefiltert
    "ship_in": 4.5,          # Versandkosten, die du als Käufer zahlst
    "scan_rate": 30,         # Anfragen pro Minute
    "check_share": 0.3,      # Anteil der Anfragen für Nachprüfungen (Verkäufe erkennen)
    "deep_share": 0.15,      # Anteil für tiefe Abrufe (Seiten 1–3), um Verschwinden länger zu beobachten
    "keep_days": 3,          # so lange bleiben Inserate gespeichert (Verkäufe dauerhaft)
    "hide_kids": True,
    "skip_segments": [],     # Bereiche, die du nicht scannen willst
    "backup_dir": "",        # Ordner für Sicherungen (leer = "backups" neben der Datenbank)
    "backup_hours": 6,       # alle so viele Stunden sichern (0 = aus)
    "backup_keep": 14,       # so viele Sicherungen aufheben
    "offer_discount": "auto",  # Preisvorschläge von Verkaufspreisen abziehen: "auto" (laut Studie), Prozent, 0 = aus
}

REFRESH = 120.0              # Vinted liefert pro Abfrage nur etwa alle 2 Min. Neues
MAX_IDLE = 3600.0            # jeder Bereich spätestens stündlich
SAMPLE_AGES_H = (6, 24, 72, 168)
DEEP_PAGES = 3               # tiefer Abruf: so viele Seiten (je 96 Inserate)
DEEP_SHIFT = 150             # so viele neue Inserate dürfen zwischen zwei tiefen Abrufen dazukommen


class Segment:
    def __init__(self, cat: dict):
        self.id = str(cat["id"])
        self.cat = int(cat["id"])
        self.label = cat["path"]
        self.root = " › ".join(cat["path"].split(" › ")[:2])
        self.polls = 0
        self.items = 0             # neue Inserate insgesamt
        self.rate = 15.0           # geschätzte neue Inserate pro Minute
        self.vpi = 0.08            # Wert (Gewinn-Punkte) pro neuem Inserat, geglättet
        self.value = 0.0           # Gewinn-Punkte insgesamt
        self.best = 0.0            # bester Gewinn (€) in diesem Bereich
        self.last_poll = 0.0
        self.saturated = 0         # wie oft Seite 1 nur Neues enthielt (mehr Seiten lohnen)
        self.deep_at = 0.0         # letzter tiefer Abruf (Seiten 1–3)
        self.clock = SourceClock()

    def state(self) -> dict:
        return {k: getattr(self, k) for k in ("polls", "items", "rate", "vpi", "value", "best", "last_poll",
                                              "saturated", "deep_at")}

    def deep_interval(self) -> float:
        """Sekunden bis zum nächsten tiefen Abruf: bevor DEEP_SHIFT neue Inserate die alten aus dem
        beobachteten Fenster schieben – mindestens 15 Min., höchstens 6 Std."""
        return max(360.0, min(6 * 3600.0, DEEP_SHIFT / max(self.rate, 0.05) * 60))

    def deep_priority(self, now: float) -> float:
        """Dringlichkeit des nächsten tiefen Abrufs: am wichtigsten, solange das beobachtete Fenster
        noch reicht (sonst fängt der Vergleich nur neu an)."""
        gap, every = now - self.deep_at, self.deep_interval()
        if not self.deep_at:
            return 1.0
        if gap < every:
            return -1.0
        window = (DEEP_PAGES * PER_PAGE - 20) / max(self.rate, 0.05) * 60
        return 2.0 + gap / every if gap <= window else 1.0

    def load(self, st: dict) -> None:
        for k, v in st.items():
            if hasattr(self, k):
                setattr(self, k, v)

    def expected_gain(self, now: float, total_polls: int) -> float:
        """Erwarteter Nutzen, diesen Bereich jetzt abzufragen."""
        dt = now - self.last_poll if self.last_poll else 3600.0
        if dt < REFRESH * 0.9:
            return -1.0                                   # Vinted hat noch nichts Neues
        new = min(PER_PAGE, self.rate * dt / 60)
        bonus = 1.2 * math.sqrt(math.log(total_polls + 2) / (self.polls + 1))   # erst einmal ausprobieren
        stale = 5.0 if dt > MAX_IDLE else 0.0             # Marktdaten nicht veralten lassen
        return new * self.vpi + bonus + stale


def build_segments(cats: list[dict]) -> list[Segment]:
    by_path = {c["path"]: c for c in cats}
    out: list[Segment] = []
    for c in cats:
        parts = c["path"].split(" › ")
        if any(w in c["path"] for w in SKIP_WORDS):
            continue
        deep = DEEP_ROOTS.get(parts[0])
        if deep and c["depth"] == 2 and parts[1] in deep:
            out.append(Segment(c))
        elif parts[0] in FLAT_ROOTS and c["depth"] == 1:
            out.append(Segment(c))
    for path in EXTRA:
        if path in by_path:
            out.append(Segment(by_path[path]))
    seen, uniq = set(), []
    for s in out:
        if s.id not in seen:
            seen.add(s.id)
            uniq.append(s)
    return uniq


class MarketEngine:
    TICK = 2.0

    def __init__(self, store: MarketStore, client, categories=None):
        self.store = store
        self.client = client
        self._categories = categories          # Funktion domain -> Kategorienliste
        self.config = {**DEFAULT_CONFIG, **(store.get_setting("config") or {})}
        self.segments: dict[str, Segment] = {}
        self.index = MarketIndex()
        self._index_lock = threading.Lock()
        self.pool = ThreadPoolExecutor(3, thread_name_prefix="markt")
        self.inflight: set[str] = set()
        self._inflight_lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._req_hist: list[tuple[float, int]] = []
        self.budget_now = float(self.config["scan_rate"])
        self.backoff = 0.0
        self.pause_until = 0.0
        self.ceiling, self.ceiling_until = 0.0, 0.0
        self.throttle_count = 0
        self.last_index = 0.0
        self.last_rescore = 0.0
        self.last_prune = 0.0
        self.last_save = 0.0
        self.inserts: list[tuple[float, int]] = []     # (Zeit, neue Inserate) für die Stichprobengröße
        self.checks_done: list[float] = []
        self.deep_done: list[float] = []       # Zeitpunkte tiefer Abrufe (je Seite ein Eintrag)
        self.last_backup = 0.0
        self.backup_info: dict = store.get_setting("last_backup") or {}
        self.verify: list[int] = []                    # Top-Deals, die vor dem Anzeigen geprüft werden
        self.status: dict = {"phase": "startet", "last_error": None, "last_error_ts": 0}

    # ---------- Einstellungen ----------
    def update_config(self, changes: dict) -> dict:
        cfg = {**self.config}
        for k, v in changes.items():
            if k not in DEFAULT_CONFIG:
                continue
            if k in ("min_price", "ship_in"):
                v = max(0.0, float(v or 0))
            elif k == "max_price":
                v = float(v) if v not in (None, "", 0, "0") else None
            elif k == "scan_rate":
                v = max(10, min(120, int(v or 30)))
            elif k == "check_share":
                v = max(0.05, min(0.6, float(v)))
            elif k == "deep_share":
                v = max(0.0, min(0.4, float(v)))
            elif k == "backup_dir":
                v = str(v or "").strip()
            elif k == "backup_hours":
                v = max(0.0, min(168.0, float(v or 0)))
            elif k == "backup_keep":
                v = max(1, min(365, int(v or 14)))
            elif k == "keep_days":
                v = max(1, min(60, int(v)))
            elif k in ("enabled", "hide_kids"):
                v = bool(v)
            elif k == "skip_segments":
                v = [str(x) for x in (v or [])]
            elif k == "offer_discount":
                v = "auto" if str(v).strip().lower() in ("auto", "", "none") else max(0, min(40, int(float(v))))
            cfg[k] = v
        self.config = cfg
        self.store.set_setting("config", cfg)
        if "scan_rate" in changes:
            self.budget_now = float(cfg["scan_rate"])
        if "offer_discount" in changes:
            self.last_index = 0.0          # Bewertung mit dem neuen Abschlag gleich neu aufbauen
        self._wake.set()
        return cfg

    # ---------- Start/Stopp ----------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            if not self._stop.is_set():
                return
            self._wake.set()
            self._thread.join(timeout=5)
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="markt", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self.save_state()

    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and not self._stop.is_set())

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception as e:
                self._err(e)
                traceback.print_exc()
            self._wake.wait(self.TICK)
            self._wake.clear()

    def _err(self, e) -> None:
        self.status["last_error"] = str(e)
        self.status["last_error_ts"] = time.time()

    # ---------- Bereiche ----------
    def ensure_segments(self) -> None:
        if self.segments:
            return
        cats = self._categories(self.config["domain"]) if self._categories else self.client.fetch_categories(
            self.config["domain"])
        segs = build_segments(cats)
        saved = self.store.get_setting("segments") or {}
        for s in segs:
            if s.id in saved:
                s.load(saved[s.id])
        self.segments = {s.id: s for s in segs}
        roots = {s.cat: s.root for s in segs}
        self.index.cat_root = roots

    def save_state(self) -> None:
        if self.segments:
            self.store.set_setting("segments", {k: s.state() for k, s in self.segments.items()})
        self.last_save = time.time()

    def query_for(self, seg: Segment) -> SearchQuery:
        cfg = self.config
        return SearchQuery(domain=cfg["domain"], price_from=cfg["min_price"] or None,
                           price_to=cfg["max_price"] or None, extra_params={"catalog[]": [seg.id]})

    # ---------- Tempo ----------
    def rate_per_min(self, now: float) -> float:
        self._req_hist.append((now, self.client.requests))
        self._req_hist = [(t, n) for t, n in self._req_hist if now - t <= 65]
        t0, n0 = self._req_hist[0]
        return (self.client.requests - n0) * 60 / max(30.0, now - t0)

    def throttled(self, retry_after: float = 0.0) -> None:
        now = time.time()
        self.backoff = min(600.0, max(60.0, self.backoff * 2, retry_after))
        self.pause_until = now + self.backoff
        rate = float(self.status.get("rate") or self.budget_now)
        self.budget_now = max(8.0, min(self.budget_now, rate) * 0.6)
        self.ceiling = max(10.0, min(self.budget_now / 0.6, rate) * 0.85)
        self.ceiling_until = now + 3600
        self.throttle_count += 1

    def _submit(self, key: str, fn, *args) -> bool:
        with self._inflight_lock:
            if key in self.inflight or len(self.inflight) >= 3:
                return False
            self.inflight.add(key)

        def run():
            try:
                fn(*args)
            except VintedError as e:
                self._err(e)
                if "abgelehnt" in str(e) or getattr(e, "code", 0) in (403, 429):
                    self.throttled(getattr(e, "retry_after", 0.0))
            except Exception as e:
                self._err(e)
                traceback.print_exc()
            else:
                if key.startswith("seg:"):
                    self.backoff = max(0.0, self.backoff / 2) if self.backoff > 60 else 0.0
            finally:
                with self._inflight_lock:
                    self.inflight.discard(key)
        self.pool.submit(run)
        return True

    # ---------- Hauptschleife ----------
    def _tick(self) -> None:
        cfg = self.config
        now = time.time()
        if not cfg["enabled"]:
            self.status["phase"] = "pausiert"
            return
        if now < self.pause_until:
            self.status["phase"] = f"Vinted bremst – Pause noch {round(self.pause_until - now)} s"
            return
        self.ensure_segments()
        # Anfangs (wenig Daten) öfter neu berechnen, später alle 10 Min.
        if now - self.last_index > (120 if self.index.n_asks < 20000 else 600):
            self.last_index = now
            self._submit("index", self.rebuild_index)
        limit = float(cfg["scan_rate"])
        if now < self.ceiling_until:
            limit = min(limit, self.ceiling)
        self.budget_now = min(limit, self.budget_now + self.TICK * 2 / 60)
        budget = self.budget_now
        rate = self.rate_per_min(now)
        self.status["rate"] = round(rate)
        # 1. Nachprüfungen (Verkäufe erkennen, Top-Deals bestätigen) – ihr Anteil am Tempo
        recent_checks = sum(1 for t in self.checks_done if now - t < 60)
        backlog = bool(self.verify) or self.store.has_due(now)
        if recent_checks < budget * cfg["check_share"] and rate < budget and backlog:
            self._submit("check", self.check_some)
        # 2. Tiefe Abrufe: Inserate länger beobachten, damit auch spätere Verkäufe auffallen
        recent_deep = sum(1 for t in self.deep_done if now - t < 60)
        skip = set(cfg.get("skip_segments") or [])
        if recent_deep < budget * cfg.get("deep_share", 0.15) and rate < budget:
            due = [(s.deep_priority(now), s) for s in self.segments.values() if s.id not in skip and s.last_poll]
            due = [x for x in due if x[0] > 0]
            if due:
                seg = max(due, key=lambda x: x[0])[1]
                if self._submit("deep:" + seg.id, self.deep_sweep, seg):
                    rate += DEEP_PAGES
        # 3. Bereiche nach erwartetem Nutzen
        total = sum(s.polls for s in self.segments.values())
        cands = sorted(((s.expected_gain(now, total), s) for s in self.segments.values() if s.id not in skip),
                       key=lambda x: -x[0])
        for gain, seg in cands:
            if gain < 0 or rate >= budget:
                break
            if self._submit("seg:" + seg.id, self.poll_segment, seg):
                rate += 1 + (1 if seg.saturated >= 2 else 0)
        # 4. Pflege
        if now - self.last_rescore > 300 and self.index.built:
            self.last_rescore = now
            self._submit("rescore", self.rescore)
        if now - self.last_prune > 3600:
            self.last_prune = now
            self._submit("prune", self.prune)
        if now - self.last_save > 60:
            self.save_state()
        hours = float(cfg.get("backup_hours") or 0)
        last = max(self.last_backup, float(self.backup_info.get("ts") or 0))
        if hours > 0 and now - last > hours * 3600 and now - self.last_backup > 600:
            if self._submit("backup", self.backup):
                self.last_backup = now
        self.status["phase"] = "scannt Vinted" if self.inflight else "wartet auf neue Inserate"

    # ---------- Einen Bereich abfragen ----------
    def poll_segment(self, seg: Segment) -> int:
        now = time.time()
        q = self.query_for(seg)
        _, prev = self.store.get_snapshot(seg.id)
        prev_set = set(prev)
        listings, _ = self.client.fetch_page(q, 1)
        fetched = list(listings)
        fresh = sum(1 for l in listings if l.id not in prev_set)
        if len(listings) >= PER_PAGE - 6 and fresh >= len(listings) - 3:
            seg.saturated += 1
            if seg.saturated >= 2 and seg.vpi >= self._median_vpi():
                more, _ = self.client.fetch_page(q, 2)        # ergiebiger Bereich: eine Seite mehr
                have = {x.id for x in fetched}
                fetched += [l for l in more if l.id not in have]
        else:
            seg.saturated = max(0, seg.saturated - 1)
        now = time.time()
        rows = []
        p_sample = self.sample_prob(now)
        for l in fetched:
            if l.price <= 0 or l.currency not in ("", "EUR"):
                continue
            # ohne Marke zeigt Vinted den Titel an der Stelle der Marke
            brand = "" if normalize(l.brand) == normalize(l.title) else l.brand
            d = {"id": l.id, "title": l.title, "brand": brand, "brand_key": brand_key(brand), "seg": seg.id,
                 "cat": seg.cat, "size": l.size, "cond": l.condition, "price": l.price,
                 "fee": round(l.total_price - l.price, 2) if l.total_price else buyer_fee(l.price),
                 "image": l.image, "favs": l.favourites, "business": int(l.business_seller)}
            if random.random() < p_sample * (1.6 if d["brand_key"] else 0.4):
                d["check_due"] = now + random.choice(SAMPLE_AGES_H) * 3600
            rows.append(d)
        new_ids = set(self.store.upsert(rows, now))
        cur = [l.id for l in fetched]
        if prev:
            self.store.mark_gone(disappeared(prev, cur), now)
        self.store.put_snapshot(seg.id, cur, now)
        # gleich bewerten
        gained, scores = 0.0, []
        idx = self.index
        for d in rows:
            if d["id"] not in new_ids:
                continue
            if self.index.built:
                a = assess(d, idx, self.config["ship_in"])
                if a["score"] is not None:
                    scores.append((a["value"], a["profit"], a["score"], _json(a["basis"]), now, d["id"]))
                    gained += max(0.0, a["score"])
                    seg.best = max(seg.best, a["profit"] or 0)
        self.store.set_scores(scores)
        # Deals nach 45 Min. nachprüfen: so lernt der Scanner, wie schnell gute Angebote weggehen
        deals = [sc[5] for sc in scores if sc[1] is not None and sc[1] >= 10 and sc[2] >= 2]
        self.store.schedule_check(deals, now + 2700)
        n = len(new_ids)
        if seg.last_poll and prev:
            minutes = max(0.5, (now - seg.last_poll) / 60)
            observed = n / minutes
            if n < len(fetched) - 3:          # nicht abgeschnitten: echte Rate
                seg.rate = 0.7 * seg.rate + 0.3 * observed
            else:                             # alles neu: mindestens so viel
                seg.rate = max(seg.rate, observed)
        if n and self.index.built:
            seg.vpi = 0.8 * seg.vpi + 0.2 * (gained / n)
        seg.polls += 1
        seg.items += n
        seg.value += gained
        seg.last_poll = now
        self.inserts.append((now, n))
        self.inserts = [(t, k) for t, k in self.inserts if now - t < 3600]
        return n

    def deep_sweep(self, seg: Segment) -> int:
        """Seiten 1–3 eines Bereichs abrufen und mit dem letzten tiefen Abruf vergleichen.

        Seite 1 allein zeigt nur die neuesten ~96 Inserate – in belebten Bereichen nur Minuten lang.
        Was danach verkauft wird, fiel bisher nicht auf. Der tiefe Abruf beobachtet rund 290 Inserate
        und markiert fehlende als „weg“ (wird dann auf der Inseratsseite geprüft)."""
        q = self.query_for(seg)
        cur: list[int] = []
        for page in range(1, DEEP_PAGES + 1):
            listings, _ = self.client.fetch_page(q, page)
            self.deep_done.append(time.time())
            have = set(cur)
            cur += [l.id for l in listings if l.id not in have]
            if len(listings) < PER_PAGE - 6:
                break
        now = time.time()
        self.deep_done = [t for t in self.deep_done if now - t < 300]
        _, prev = self.store.get_snapshot("deep:" + seg.id)
        known = self.store.known(cur)
        self.store.touch(list(known), now)          # tiefer in der Liste: noch zu haben
        gone = []
        if prev:
            gone = self.store.mark_gone(disappeared(prev, cur, margin=10), now)
        self.store.put_snapshot("deep:" + seg.id, cur, now)
        seg.deep_at = now
        return len(gone)

    def backup_dir(self) -> str:
        d = self.config.get("backup_dir") or ""
        if d:
            return d
        return str(Path(self.store.path).parent / "backups") if self.store.path != ":memory:" else ""

    def backup(self, full: bool = False) -> dict:
        dest = self.backup_dir()
        if not dest:
            return {}
        info = self.store.backup(dest, full=full, keep=int(self.config.get("backup_keep") or 14))
        if not full:
            self.backup_info = info
            self.store.set_setting("last_backup", info)
        return info

    def _median_vpi(self) -> float:
        v = sorted(s.vpi for s in self.segments.values())
        return v[len(v) // 2] if v else 0.0

    def sample_prob(self, now: float) -> float:
        """Stichprobe so groß, wie das Tempo für Nachprüfungen hergibt."""
        per_hour = sum(k for t, k in self.inserts if now - t < 3600) or 1500
        checks_per_hour = self.budget_now * self.config["check_share"] * 60 * 0.5   # Hälfte für Stichproben
        return max(0.01, min(0.5, checks_per_hour / per_hour))

    # ---------- Nachprüfen ----------
    def check_some(self) -> None:
        now = time.time()
        item, reason = None, "vorab"
        while self.verify:
            cand = self.store.get(self.verify.pop(0))
            if cand and cand["status"] == "aktiv" and (not cand["checked_at"] or now - cand["checked_at"] > 900):
                item = cand
                break
        if item is None:
            due = self.store.due_checks(now, limit=1)
            if not due:
                return
            item = due[0]
            reason = ("weg" if item["status"] == "weg" else "erneut" if item["status"] == "unklar" or item["checked_at"]
                      else "deal" if (item["profit"] or 0) >= 10 else "stichprobe")
        url = f"https://www.{_host(self.config['domain'])}/items/{item['id']}"
        d = self.client.fetch_item(url)
        fast = item["status"] == "weg" and item.get("gone_at") and item["gone_at"] - item["first_seen"] < 6 * 3600
        self.store.record_check(item, d, time.time(), fast=bool(fast), reason=reason)
        self.checks_done.append(time.time())
        self.checks_done = [t for t in self.checks_done if now - t < 300]

    # ---------- Bewertung ----------
    def rebuild_index(self) -> None:
        now = time.time()
        idx = MarketIndex(dict(self.index.cat_root))
        sales = self.store.sales_since(now - 90 * 86400)
        offer = self.config.get("offer_discount", "auto")
        for s in sales:
            # gespeichert ist der zuletzt angezeigte Preis; bezahlt wird oft weniger (Preisvorschläge)
            s["price"] = paid_price(s["price"], offer)
        idx.build(self.store.asks(now - 14 * 86400), sales, self.store.checks_since(now - 90 * 86400), now)
        with self._index_lock:
            self.index = idx
        self.last_rescore = 0.0           # gleich alles neu bewerten

    def rescore(self) -> None:
        now = time.time()
        idx = self.index
        rows = self.store.to_rescore(now - 48 * 3600, idx.built, limit=4000)
        scores = []
        for r in rows:
            a = assess(r, idx, self.config["ship_in"])
            scores.append((a["value"], a["profit"], a["score"], _json(a["basis"]), now, r["id"]))
        self.store.set_scores(scores)

    def prune(self) -> None:
        now = time.time()
        self.store.prune(now, self.config["keep_days"])
        self.store.expire_checks(now)

    # ---------- Für die Oberfläche ----------
    def deals(self, f: dict, limit: int = 120) -> dict:
        now = time.time()
        max_age_h = float(f.get("max_age_h") or 24)
        rows = self.store.top(now - max_age_h * 3600, limit=1500, min_profit=float(f.get("min_profit") or 0))
        cfg = self.config
        roots = set(f.get("roots") or [])
        out, seen = [], set()
        for r in rows:
            if r["status"] != "aktiv":
                continue
            basis = _loads(r["basis"])
            if f.get("similar_only", True) and basis.get("method") != "ähnlich":
                continue                  # nur grob (Marke/Kategorie) geschätzt: zu unsicher
            dup = (normalize(r["title"]), r["price"], r["brand_key"])
            if dup in seen:               # dasselbe Inserat mehrfach eingestellt
                continue
            seen.add(dup)
            buy = r["price"] + (r["fee"] or 0) + cfg["ship_in"]
            roi = (r["profit"] or 0) / buy if buy else 0
            if f.get("max_buy") and buy > float(f["max_buy"]):
                continue
            if f.get("min_roi") and roi * 100 < float(f["min_roi"]):
                continue
            if f.get("min_conf") and (basis.get("conf") or 0) < float(f["min_conf"]):
                continue
            if f.get("hide_risky", True) and any(x in (basis.get("flags") or []) for x in
                                                ("Fälschungsrisiko", "defekt/Fake-Hinweis im Titel",
                                                 "auffällig billig")):
                continue
            seg = self.segments.get(r["seg"])
            if roots and (not seg or seg.root not in roots):
                continue
            d = {**r, "basis": basis, "buy": round(buy, 2), "roi": round(roi, 3),
                 "url": f"https://www.{_host(cfg['domain'])}/items/{r['id']}",
                 "age_min": round((now - r["first_seen"]) / 60, 1), "segment": seg.label if seg else ""}
            if cfg["hide_kids"] and is_kids(d):
                continue
            if is_junk(d):
                continue
            out.append(d)
        sort = f.get("sort") or "score"
        key = {"score": lambda d: -(d["score"] or 0), "profit": lambda d: -(d["profit"] or 0),
               "roi": lambda d: -d["roi"], "new": lambda d: d["age_min"]}.get(sort, lambda d: -(d["score"] or 0))
        out.sort(key=key)
        out = out[:limit]
        # die obersten vor dem Anzeigen auf "noch zu haben" prüfen lassen
        # (Inserate ohne Bild zuerst: die Prüfung holt das Foto von der Inseratsseite)
        top = [d for d in out[:40] if not d["checked_at"] or now - d["checked_at"] > 900]
        self.verify = [d["id"] for d in sorted(top, key=lambda d: bool(d["image"]))][:12]
        return {"items": out, "index_ready": bool(self.index.built), "n_asks": self.index.n_asks,
                "n_sales": self.index.n_sales, "accuracy": self.index.accuracy}

    def pulse(self) -> dict:
        now = time.time()
        c = self.store.counts(now)
        err = self.status.get("last_error") if now - (self.status.get("last_error_ts") or 0) < 180 else None
        return {"phase": self.status.get("phase"), "rate": self.status.get("rate", 0),
                "budget": round(self.budget_now), "budget_cfg": self.config["scan_rate"],
                "paused_for": max(0, round(self.pause_until - now)), "running": self.running(),
                "segments": len(self.segments), "checks_min": sum(1 for t in self.checks_done if now - t < 60),
                "new_hour": self.store.query("SELECT COUNT(*) FROM items WHERE first_seen >= ?", now - 3600)[0][0],
                "last_error": err,
                "login": self.client.login_active(), "db_mb": self.store.size_mb(), **c}

    def segment_table(self) -> list[dict]:
        now = time.time()
        skip = set(self.config.get("skip_segments") or [])
        out = []
        for s in self.segments.values():
            out.append({"id": s.id, "label": s.label, "root": s.root, "polls": s.polls, "items": s.items,
                        "rate": round(s.rate, 1), "vpi": round(s.vpi, 3), "best": round(s.best, 2),
                        "last": s.last_poll or None, "ago": round(now - s.last_poll) if s.last_poll else None,
                        "skipped": s.id in skip})
        out.sort(key=lambda x: -x["vpi"])
        return out


def _host(domain: str) -> str:
    from .scraper import DOMAINS
    return DOMAINS.get(domain, DOMAINS["de"])[0].removeprefix("www.")


def _json(x) -> str:
    import json
    return json.dumps(x, ensure_ascii=False)


def _loads(s) -> dict:
    import json
    try:
        return json.loads(s) if s else {}
    except ValueError:
        return {}
