"""Radar: Version 2 des Feeds.

Unterschiede zu Version 1:

* **Takt lernen statt stur abfragen.** Vinted erneuert die Ergebnisse jeder Suche nur etwa alle
  2 Minuten, jede Suche zu ihrem eigenen Zeitpunkt. Das Radar merkt sich den Takt jeder Quelle
  und fragt kurz vor der nächsten Erneuerung in kurzen Abständen nach. Neue Inserate kommen so
  nach Sekunden an, nicht erst nach Minuten.
* **Parallel und komprimiert.** Bis zu drei Abfragen gleichzeitig, Seiten gzip-komprimiert.
* **Verkauft erkennen.** Verschwindet ein Inserat aus der Liste, obwohl es noch darin stehen
  müsste, ist es meist verkauft. Stichproben auf der Inseratsseite bestätigen das.
* **Verkaufs-Prognose, die lernt.** Kurz nach dem Upload merkt sich das Radar die Merkmale eines
  Inserats, eine Stunde später prüft es, ob es verkauft ist. Daraus lernt das Modell
  (siehe predict.py), welche Inserate schnell weggehen.
* **Vinteds eigene Empfehlungen.** Mit Login lädt das Radar deine persönlichen Vorschläge von
  der Vinted-Startseite. Sie kommen in den Feed und schärfen das Geschmacksprofil.
"""

from __future__ import annotations

import json
import random
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

from .feed import (FeedEngine, SORTS, SourceQuery, apply_filters, diversify, enrich)
from .predict import HORIZON_MIN, SellModel, brand_sell_rates, features, ref_trust, sell_label
from .profile import Profile, build_profile
from .scraper import PER_PAGE, VintedError

DEFAULT_PERIOD = 125.0     # Sekunden zwischen zwei Erneuerungen einer Vinted-Suche (gemessen)
PICKS_KEY = "vinted_picks"


class SourceClock:
    """Lernt, wann Vinted die Ergebnisse einer Quelle das nächste Mal erneuert."""

    def __init__(self):
        self.last_poll = 0.0
        self.last_change: float | None = None
        self.period = DEFAULT_PERIOD
        self.force = True

    def due(self, now: float) -> bool:
        if self.force:
            return True
        since_poll = now - self.last_poll
        if self.last_change is None:
            return since_poll >= 30            # Takt noch unbekannt
        until = self.last_change + self.period - now
        while until < -self.period * 0.6:      # mehrere Erneuerungen verpasst: auf die nächste zielen
            until += self.period
        if until > 8:
            return since_poll >= max(60.0, self.period * 0.75)   # Sicherheitsnetz
        return since_poll >= 6                 # kurz vor/nach der erwarteten Erneuerung: dicht abfragen

    def seen(self, now: float, changed: bool) -> None:
        self.last_poll = now
        self.force = False
        if not changed:
            return
        if self.last_change is not None:
            gap = now - self.last_change
            k = max(1, round(gap / self.period))
            obs = gap / k
            if 60 < obs < 400:
                self.period = 0.75 * self.period + 0.25 * obs
        self.last_change = now

    def next_in(self, now: float) -> float:
        if self.last_change is None:
            return max(0.0, 30 - (now - self.last_poll))
        until = self.last_change + self.period - now
        while until < 0:
            until += self.period
        return until


def disappeared(prev: list[int], cur: list[int], margin: int = 6) -> list[int]:
    """IDs aus der letzten Abfrage, die jetzt fehlen, obwohl sie noch im Fenster stehen müssten.

    Neue Inserate schieben alte nach unten. Ein Inserat an Position p rutscht um k Plätze
    (k = neu hinzugekommene). Liegt p + k noch klar innerhalb der geladenen Liste und fehlt es
    trotzdem, wurde es entfernt – meistens verkauft.
    """
    if not prev or not cur:
        return []
    cur_set, prev_set = set(cur), set(prev)
    k = sum(1 for i in cur if i not in prev_set)
    if k == 0 and cur == prev:
        return []
    window = len(cur)
    return [i for p, i in enumerate(prev) if i not in cur_set and p + k < window - margin]


class RadarEngine(FeedEngine):
    TICK = 2.0

    def __init__(self, store, delay: float = 0.5):
        super().__init__(store, delay=delay)
        self.client.delay = delay
        self.model = SellModel.from_state(store.get_setting("sell_model"))
        self.brand_rates: dict[str, float] = {}
        self.base_rate = 0.25
        self.version = 0
        self.clocks: dict[str, SourceClock] = {}
        self.pool = ThreadPoolExecutor(3, thread_name_prefix="radar")
        self.inflight: set[str] = set()
        self._inflight_lock = threading.Lock()
        self._last_maint = 0.0
        self._last_picks = 0.0
        self.picks_count = 0
        self.new_log: list[tuple[float, int]] = []      # (Zeit, neue Inserate) für Statistik
        self.status.update(phase="startet", radar=True)
        self._load_rates()

    # ---------- Hauptschleife ----------
    def _loop(self):
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception as e:      # Radar soll weiterlaufen
                self.status["last_error"] = str(e)
                traceback.print_exc()
            self._wake.wait(self.TICK)
            self._wake.clear()

    def _submit(self, key: str, fn, *args) -> bool:
        with self._inflight_lock:
            if key in self.inflight or len(self.inflight) >= 3:
                return False
            self.inflight.add(key)

        def run():
            try:
                fn(*args)
            except VintedError as e:
                self.status["last_error"] = str(e)
                if "abgelehnt" in str(e):
                    # Vinted bremst: allen Quellen eine Pause gönnen
                    for c in self.clocks.values():
                        c.last_poll = time.time() + 60
            except Exception as e:
                self.status["last_error"] = str(e)
                traceback.print_exc()
            finally:
                with self._inflight_lock:
                    self.inflight.discard(key)
                self.status["running"] = bool(self.inflight)
        self.status["running"] = True
        self.pool.submit(run)
        return True

    def _tick(self):
        cfg = self.config
        now = time.time()
        if not cfg["enabled"]:
            self.status["phase"] = "pausiert"
            return
        sources = self.active_sources()[: max(1, cfg["max_sources"])]
        for sq in sources:
            clock = self.clocks.setdefault(sq.key, SourceClock())
            if clock.due(now):
                self._submit(sq.key, self.poll_source, sq)
        if cfg.get("cookie") and cfg.get("picks", True) and now - self._last_picks > 110:
            if self._submit(PICKS_KEY, self.poll_picks):
                self._last_picks = now
        if now - self._last_maint > 30 and len(self.inflight) < 2:
            if self._submit("maint", self.maintenance):
                self._last_maint = now
        nxt = [self.clocks[s.key].next_in(now) for s in sources if s.key in self.clocks]
        self.status["next_run"] = now + (min(nxt) if nxt else 30)
        self.status["phase"] = "beobachtet Vinted" if not self.inflight else "lädt"

    def run_now(self) -> None:
        for c in self.clocks.values():
            c.force = True
        self._last_picks = 0
        self._wake.set()
        if not (self._thread and self._thread.is_alive()):
            # pausiert: einmal alle Quellen direkt abfragen
            for sq in self.active_sources()[: self.config["max_sources"]]:
                self._submit(sq.key, self.poll_source, sq)

    def run_cycle(self) -> dict:
        """Einmal alle Quellen abfragen und auswerten (für Tests und "Jetzt prüfen" ohne Schleife)."""
        for sq in self.active_sources()[: self.config["max_sources"]]:
            try:
                self.poll_source(sq)
            except VintedError as e:
                self.status["last_error"] = str(e)
        self.maintenance(item_checks=False)
        return self.status

    # ---------- Eine Quelle abfragen ----------
    def poll_source(self, sq: SourceQuery) -> int:
        self.prepare(sq)
        clock = self.clocks.setdefault(sq.key, SourceClock())
        prev = self.store.get_snapshot(sq.key)
        prev_set = set(prev)
        listings, _ = self.client.fetch_page(sq.query, 1)
        fetched = list(listings)
        # Seite 2, wenn Seite 1 fast nur Neues enthält (sonst entgehen uns Inserate)
        fresh1 = sum(1 for l in listings if l.id not in prev_set)
        if len(listings) >= PER_PAGE and (not prev or fresh1 > PER_PAGE * 0.8):
            more, _ = self.client.fetch_page(sq.query, 2)
            have = {x.id for x in fetched}
            fetched += [l for l in more if l.id not in have]
        now = time.time()
        cur = [l.id for l in fetched]
        arrivals = [i for i in cur if i not in prev_set]
        gone = self.store.mark_gone(disappeared(prev, cur), now) if prev else []
        matched = [l for l in fetched if sq.matches(l.title, l.brand)]
        new_ids = self.store.upsert_listings(matched, sq.query.domain, sq.key, from_new_feed=True,
                                             baseline=bool(prev), now=now)
        self.store.put_snapshot(sq.key, cur, now)
        if fetched:
            self.store.record_id_clock(max(cur))
        clock.seen(now, changed=bool(arrivals) and bool(prev))
        if new_ids or gone:
            self.version += 1
        if prev and new_ids:
            self.new_log.append((now, len(new_ids)))
            self.status["last_new"] = len(new_ids)
        self.status["last_cycle"] = now
        return len(new_ids)

    def poll_picks(self) -> int:
        """Vinteds persönliche Empfehlungen (Startseite mit Login)."""
        domain = self.config["domain"]
        picks = self.client.fetch_homepage(domain)
        now = time.time()
        new_ids = self.store.upsert_listings(picks, domain, PICKS_KEY, from_new_feed=False,
                                             baseline=True, now=now, pick=True)
        self.picks_count = len(picks)
        if new_ids:
            self.version += 1
            self.invalidate_profile()
        return len(new_ids)

    # ---------- Geschmack: Vinteds Empfehlungen zählen mit ----------
    def profile(self) -> Profile:
        now = time.time()
        if self._profile_cache and now - self._profile_cache[0] < 20:
            return self._profile_cache[1]
        events = self.store.events(since=now - 90 * 86400)
        picks = [r for r in self.store.listings_since(now - 2 * 86400) if r.get("pick")]
        picks.sort(key=lambda r: -r["first_seen"])
        events += [{"type": "pick", "listing_id": r["id"], "ts": r["first_seen"], "payload": {}}
                   for r in picks[:60]]
        ids = [e["listing_id"] for e in events if e["listing_id"]]
        prof = build_profile(events, self.store.get_listings(ids), now)
        self._profile_cache = (now, prof)
        return prof

    # ---------- Wartung: Vergleichspreise, Prognose lernen, Verkäufe bestätigen ----------
    def _load_rates(self):
        self.brand_rates, self.base_rate = brand_sell_rates(self.store.labeled_brands(time.time() - 30 * 86400))

    def maintenance(self, item_checks: bool = True) -> None:
        self.refresh_references()
        self._record_observations()
        self._resolve_observations(item_checks)
        if item_checks:
            self._confirm_gone()
            if self.cycle_no % 2 == 0:      # Likes/Angebote/Upload-Zeit: jede Minute ein paar Seiten
                try:
                    self._detail_checks()
                except VintedError as e:
                    self.status["last_error"] = str(e)
        self._load_rates()
        self.cycle_no += 1
        if self.cycle_no % 120 == 1:
            self.store.prune()

    def _features(self, d: dict) -> list[float]:
        return features(d, self.brand_rates, self.base_rate)

    def _record_observations(self):
        """Merkmale frischer Inserate festhalten (höchstens 30 Min. nach Upload)."""
        now = time.time()
        rows = [r for r in self.store.listings_since(now - 1800)
                if now - r["first_seen"] < 1800 and r["seen_in_new"] and not r.get("sold_state")]
        if not rows:
            return
        known = self.store.observed_ids([r["id"] for r in rows])
        rows = [r for r in rows if r["id"] not in known]
        for d in enrich(rows, Profile(), self.store.id_clock(), now):
            if d["age_min"] > 30:
                continue
            x = self._features(d)
            self.store.add_observation(d["id"], x, self.model.predict(x), d["age_min"], now)

    def _learn(self, obs: dict, label: int):
        self.store.label_observation(obs["listing_id"], label)
        if label in (0, 1):
            self.model.update(json.loads(obs["x"]), label)

    def _resolve_observations(self, item_checks: bool):
        now = time.time()
        horizon = HORIZON_MIN * 60
        budget = self.config.get("label_checks", 3) if item_checks else 0
        to_check = []
        changed = False
        for o in self.store.open_observations():
            upload = o["ts"] - (o["age_min"] or 0) * 60
            age = now - upload
            state = o.get("sold_state")
            if state == "geloescht" or o.get("gone"):
                self._learn(o, -1)        # gelöscht: sagt nichts über Verkauf
                continue
            if age < horizon:
                # erst nach Ablauf der Stunde lernen – sonst kämen Verkäufe früher an als
                # Nicht-Verkäufe und das Modell würde zu optimistisch
                continue
            if state in ("verkauft", "reserviert") or (
                    state == "weg" and o["gone_at"] and now - o["gone_at"] > 600):
                self._learn(o, 1 if (o["gone_at"] or now) - upload <= horizon * 1.25 else 0)
                changed = True
            elif age > 6 * 3600:
                self._learn(o, -1)        # zu spät, keine Aussage mehr möglich
            else:
                to_check.append(o)
        if to_check and budget:
            # meist die vielversprechendsten prüfen, ab und zu zufällige (sonst lernt es einseitig)
            to_check.sort(key=lambda o: -(o["p"] or 0))
            picks = to_check[: max(1, budget - 1)]
            rest = to_check[len(picks):]
            if rest:
                picks.append(random.choice(rest))
            for o in picks[:budget]:
                det = self.client.fetch_item(o["url"])
                if det.gone:
                    self.store.set_sold_state(o["listing_id"], "geloescht")
                    self._learn(o, -1)
                elif det.sold or det.reserved:
                    self.store.set_sold_state(o["listing_id"], "verkauft" if det.sold else "reserviert")
                    self._learn(o, 1)
                else:
                    if o.get("sold_state") == "weg":
                        self.store.set_sold_state(o["listing_id"], None)    # doch noch da
                    self._learn(o, 0)
                changed = True
        if changed:
            self.store.set_setting("sell_model", self.model.to_state())

    def _confirm_gone(self):
        """Verschwundene Inserate stichprobenartig auf der Inseratsseite prüfen."""
        now = time.time()
        rows = [r for r in self.store.recent_sales(now - 3 * 3600)
                if r["sold_state"] == "weg" and now - r["gone_at"] > 150]
        rows.sort(key=lambda r: -(r["favs"] or 0))
        for r in rows[:2]:
            det = self.client.fetch_item(r["url"])
            if det.gone:
                self.store.set_sold_state(r["id"], "geloescht")
            elif det.sold:
                self.store.set_sold_state(r["id"], "verkauft")
            elif det.reserved:
                self.store.set_sold_state(r["id"], "reserviert")
            else:
                self.store.set_sold_state(r["id"], None)    # doch noch da
            self.version += 1

    # ---------- Feed ----------
    def feed2(self, filters: dict, limit: int = 120) -> dict:
        now = time.time()
        max_age_h = float(filters.get("max_age_h") or 3)
        active = {s.key: s for s in self.active_sources()}
        keys = set(active) | {PICKS_KEY}
        rows = [l for l in self.store.listings_since(now - (max_age_h + 1) * 3600)
                if not l["gone"] and set(json.loads(l["sources"] or "[]")) & keys]
        hidden, saved, clicked = self.hidden_ids(), self.saved_ids(), self.clicked_ids()
        rows = [l for l in rows if l["id"] not in hidden]
        prof = self.profile()
        items = enrich(rows, prof, self.store.id_clock(), now)
        seen = self.store.impressions([d["id"] for d in items])
        w_me = 0.15 + 0.15 * prof.confidence
        live, sold = [], []
        for d in items:
            d["saved"] = d["id"] in saved
            d["source_labels"] = ([active[k].label for k in d["sources"] if k in active][:2]
                                  + (["Vinted-Empfehlung"] if d.get("pick") else []))
            x = self._features(d)
            p = self.model.predict(x)
            d["p_fast"] = round(p, 3)
            d["sell_text"] = sell_label(p)
            disc = d["discount_pct"] or 0
            deal = max(0.0, min(1.0, disc / 50)) * (0.5 if d["suspicious"] else 1) * ref_trust(d)
            d["deal"] = round(deal, 3)
            rest = 1 - w_me
            d["score"] = round(100 * (rest * (0.50 * p + 0.32 * deal + 0.18 * d["fresh"])
                                      + w_me * (d["personal"] + 1) / 2), 1)
            n_seen = seen.get(d["id"], 0)
            d["seen_count"] = n_seen
            if n_seen >= 3 and d["id"] not in clicked and not d["saved"]:
                d["score"] = round(d["score"] - min(15.0, 3.0 * (n_seen - 2)), 1)
            if d.get("sold_state") in ("weg", "verkauft", "reserviert"):
                if d.get("gone_at") and now - d["gone_at"] < 45 * 60:
                    d["sold_after_min"] = round(max(0.0, (d["gone_at"] - d["upload_ts"]) / 60), 1)
                    if d["sold_after_min"] <= 180:      # nur schnelle Verkäufe
                        sold.append(d)
                continue
            if d.get("sold_state") == "geloescht":
                continue
            live.append(d)
        total = len(live)
        live = apply_filters(live, {**filters, "max_age_h": max_age_h})
        if filters.get("deals_only", True):
            # nur echte Gelegenheiten: deutlich unter Median oder sehr gefragt
            live = [d for d in live if d["deal"] >= 0.2 or d["p_fast"] >= 0.45 or d.get("top")]
        if filters.get("unseen"):
            live = [d for d in live if d["seen_count"] < 2 or d["id"] in clicked or d["saved"]]
        sort = filters.get("sort") or "score"
        chance = lambda d: (0, d["age_min"], 0) if d.get("top") else (1, 0, -d["p_fast"])
        live.sort(key=chance if sort == "chance" else SORTS.get(sort, SORTS["score"]))
        if sort == "score":
            live = diversify(live)
        page = live[:limit]
        if filters.get("mark_seen"):
            self.store.record_impressions([d["id"] for d in page[:24]], now)
        # "Verpasst": gerade verkauft – zeigt, was schnell weggeht (und dass die Prognose stimmt)
        sold = [d for d in sold if d["personal"] > 0.1 or (d["discount_pct"] or 0) >= 15 or d["p_fast"] >= 0.4]
        sold.sort(key=lambda d: -(d.get("gone_at") or 0))
        return {"items": page, "matching": len(live), "tracked": total, "missed": sold[:12],
                "version": self.version, "status": self.public_status(), "model": self.model_summary(),
                "now": now}

    def model_summary(self) -> dict:
        s = self.model.summary()
        now = time.time()
        sales = self.store.recent_sales(now - 3600)
        s["sold_last_hour"] = len(sales)
        quick = sorted(max(0.0, (r["gone_at"] - r["first_seen"]) / 60) for r in sales)
        s["median_minutes_to_sell"] = round(quick[len(quick) // 2], 1) if quick else None
        s["base_rate"] = round(self.base_rate, 3)
        return s

    def pulse(self) -> dict:
        now = time.time()
        self.new_log = [(t, n) for t, n in self.new_log if now - t < 3600]
        nxt = self.status.get("next_run")
        return {"version": self.version, "running": bool(self.inflight),
                "next_in": max(0, round((nxt or now) - now)), "last_cycle": self.status.get("last_cycle"),
                "new_last_10min": sum(n for t, n in self.new_log if now - t < 600),
                "picks": self.picks_count, "logged_in": bool(self.config.get("cookie")),
                "enabled": self.config["enabled"], "last_error": self.status.get("last_error")}
