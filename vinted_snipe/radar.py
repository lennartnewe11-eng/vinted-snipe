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

from .explore import Explorer, candidates
from .feed import (FeedEngine, SORTS, SourceQuery, apply_filters, clean_spec, diversify, enrich,
                   expand_spec, spec_label, login_cookie)
from .predict import HORIZON_MIN, SellModel, brand_sell_rates, features, ref_trust, sell_label
from .profile import Profile, build_profile
from .scraper import PER_PAGE, VintedError
from .words import is_junk, is_kids

DEFAULT_PERIOD = 125.0     # Sekunden zwischen zwei Erneuerungen einer Vinted-Suche (gemessen)
PICKS_KEY = "vinted_picks"


class SourceClock:
    """Lernt, wann Vinted die Ergebnisse einer Quelle das nächste Mal erneuert.

    Sparsam: ein Abruf kurz vor der erwarteten Erneuerung, danach alle 8 s, bis sie da ist –
    meist 2 Abrufe pro Erneuerung, höchstens 3. Bringt auch der dritte nichts Neues (ruhige Suche,
    es kam einfach nichts dazu), wartet die Quelle bis zur nächsten Erneuerung, statt das Tempo
    der anderen Suchen aufzubrauchen.
    """

    LEAD = 1.0        # so viele Sekunden vor der erwarteten Erneuerung zum ersten Mal abfragen
    STEP = 8.0        # danach in diesem Abstand, bis die Erneuerung da ist
    BURST = 3         # höchstens so viele Abrufe pro Erneuerung
    UNKNOWN = 45.0    # Takt unbekannt (noch nie etwas Neues gesehen): so oft abfragen

    def __init__(self):
        self.last_poll = 0.0
        self.last_change: float | None = None
        self.period = DEFAULT_PERIOD
        self.force = True
        self.done_for = 0.0      # Erneuerung, für die schon genug abgefragt wurde
        self.burst = 0           # Abrufe für die aktuelle Erneuerung
        self.burst_for = 0.0

    def expected(self, now: float) -> float | None:
        """Zeitpunkt der nächsten erwarteten Erneuerung (oder None, solange unbekannt)."""
        if self.last_change is None:
            return None
        t = self.last_change + self.period
        while t < now - self.period * 0.5 or t <= self.done_for + 1:
            t += self.period                      # verpasst oder schon erledigt: die nächste
        return t

    def due(self, now: float) -> bool:
        if self.force:
            return True
        since_poll = now - self.last_poll
        exp = self.expected(now)
        if exp is None:
            return since_poll >= self.UNKNOWN  # Takt noch unbekannt
        if now < exp - self.LEAD:
            return since_poll >= self.period * 1.5    # Sicherheitsnetz
        return since_poll >= self.STEP

    def seen(self, now: float, changed: bool) -> None:
        prev_poll = self.last_poll
        exp = self.expected(now)
        self.last_poll = now
        self.force = False
        if not changed:
            if exp is not None and now >= exp - self.LEAD - 0.5:
                if self.burst_for != exp:
                    self.burst_for, self.burst = exp, 0
                self.burst += 1
                if self.burst >= self.BURST:
                    self.done_for = exp           # nichts Neues: bis zur nächsten Erneuerung warten
            return
        self.burst = 0
        # Die Erneuerung lag irgendwo zwischen dem letzten und diesem Abruf
        # (Lücke zu groß, z. B. schon der erste Abruf sah sie: etwas früher ansetzen, damit der
        # nächste Abruf sicher davor liegt und die Erneuerung eng eingegrenzt wird)
        at = (prev_poll + now) / 2 if prev_poll and now - prev_poll < 20 else now - self.STEP
        if self.last_change is not None:
            gap = at - self.last_change
            k = max(1, round(gap / self.period))
            obs = gap / k
            if 60 < obs < 400:
                self.period = 0.75 * self.period + 0.25 * obs
        self.last_change = at

    def next_in(self, now: float) -> float:
        exp = self.expected(now)
        if exp is None:
            return max(0.0, self.UNKNOWN - (now - self.last_poll))
        return max(0.0, exp - self.LEAD - now)

    def need(self, now: float, horizon: float = 60.0) -> float:
        """Wie viele Abrufe diese Quelle in den nächsten ``horizon`` Sekunden braucht."""
        exp = self.expected(now)
        if self.force:
            return 1.0
        if exp is None:
            return horizon / self.UNKNOWN
        n = 0.0
        t = exp
        while t - self.LEAD < now + horizon:
            n += 2.0                              # meist 2 Abrufe pro Erneuerung
            t += self.period
        return n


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
        self.explorer = Explorer(store.get_setting("explore_stats") or {})
        self._last_cands = 0.0
        self._req_hist: list[tuple[float, int]] = []    # (Zeit, Anfragen gesamt) für das Tempo
        self.source_stats: dict[str, dict] = {}         # je Quelle: neu/gut in 24 Std.
        self.own_polls: dict[str, list[float]] = {}
        self.searching = 0
        self.backoff = 0.0
        self.pause_until = 0.0
        self.budget_now = float(self.config.get("scan_rate", 40))
        self.throttle_count = 0
        self.ceiling = 0.0
        self.ceiling_until = 0.0
        self.last_throttle = 0.0
        self.client.on_cookie_change = self._save_cookie
        self._cookie_saved = 0.0
        self.status.update(phase="startet", radar=True)
        self.cycle_no = 0
        store.prune()                                   # alte Inserate weg, bevor es losgeht
        self._load_rates()

    # ---------- Fehler: anzeigen, aber nach ein paar Minuten ohne neuen Fehler vergessen ----------
    def _err(self, e) -> None:
        self.status["last_error"] = str(e)
        self.status["last_error_ts"] = time.time()

    def _save_cookie(self, cookie: str) -> None:
        """Von Vinted erneuertes Login merken (höchstens alle 5 Min. speichern)."""
        if time.time() - self._cookie_saved < 300:
            return
        self._cookie_saved = time.time()
        cfg = {**self.config, "cookie": cookie}
        self.store.set_setting("feed_config", cfg)

    def current_error(self) -> str | None:
        ts = self.status.get("last_error_ts") or 0
        return self.status.get("last_error") if time.time() - ts < 180 else None

    def public_status(self) -> dict:
        st = super().public_status()
        st["last_error"] = self.current_error()
        return st

    # ---------- Hauptschleife ----------
    def _loop(self):
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception as e:      # Radar soll weiterlaufen
                self._err(e)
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
                self._err(e)
                if "abgelehnt" in str(e) or getattr(e, "code", 0) in (403, 429):
                    self.throttled(getattr(e, "retry_after", 0.0))
            except Exception as e:
                self._err(e)
                traceback.print_exc()
            else:
                if key != "maint":
                    self.backoff = max(0.0, self.backoff / 2) if self.backoff > 60 else 0.0
            finally:
                with self._inflight_lock:
                    self.inflight.discard(key)
                self.status["running"] = bool(self.inflight)
        self.status["running"] = True
        self.pool.submit(run)
        return True

    def throttled(self, retry_after: float = 0.0) -> None:
        """Vinted bremst: komplett pausieren (1, 2, 4 … 10 Min.) und das Tempo dauerhaft senken.
        Danach steigt es langsam wieder (+2 Anfragen/Min. pro Minute) – so pendelt sich das Radar
        knapp unter der Grenze ein, die Vinted gerade duldet."""
        self.backoff = min(600.0, max(60.0, self.backoff * 2, retry_after))
        self.pause_until = time.time() + self.backoff
        now = time.time()
        rate = float(self.status.get("rate") or self.budget_now)
        self.budget_now = max(8.0, min(self.budget_now, rate) * 0.6)
        # merken, wo die Grenze lag: eine Stunde lang höchstens 85 % davon
        self.ceiling = max(10.0, min(self.budget_now / 0.6, rate) * 0.85)
        self.ceiling_until = now + 3600
        self.throttle_count += 1
        self.last_throttle = now

    def rate_per_min(self, now: float) -> float:
        """Anfragen an Vinted in der letzten Minute."""
        self._req_hist.append((now, self.client.requests))
        self._req_hist = [(t, n) for t, n in self._req_hist if now - t <= 65]
        t0, n0 = self._req_hist[0]
        return (self.client.requests - n0) * 60 / max(30.0, now - t0)

    def _tick(self):
        cfg = self.config
        now = time.time()
        if not cfg["enabled"]:
            self.status["phase"] = "pausiert"
            return
        if now < self.pause_until:
            self.status["phase"] = f"Vinted bremst – Pause noch {round(self.pause_until - now)} s"
            self.status["next_run"] = self.pause_until
            return
        limit = float(cfg.get("scan_rate", 30))
        if now < self.ceiling_until:
            limit = min(limit, self.ceiling)
        self.budget_now = min(limit, self.budget_now + self.TICK * 2 / 60)
        budget = self.budget_now
        rate = self.rate_per_min(now)
        self.status["rate"] = round(rate)
        sources = self.scan_sources()
        # 1. deine Suchen: nach Takt. Selbst angelegte vor automatischen, dann die am längsten fälligen.
        #    Sie dürfen das Tempo ganz ausschöpfen; Lückenfüller bekommen nur, was danach übrig ist.
        due, need = [], 0.0
        for sq in sources:
            clock = self.clocks.setdefault(sq.key, SourceClock())
            need += clock.need(now)
            if clock.due(now):
                due.append((sq.origin != "manuell", clock.last_poll, sq))
        due.sort(key=lambda x: (x[0], x[1]))
        self.status["own_need"] = round(need)
        waiting = 0
        for _, _, sq in due:
            if sq.key in self.inflight:
                continue
            if rate < budget and self._submit(sq.key, self.poll_own, sq):
                rate += 1
            else:
                waiting += 1
        if self.client.login_active() and cfg.get("picks", True) and now - self._last_picks > 110 and rate < budget:
            if self._submit(PICKS_KEY, self.poll_picks):
                self._last_picks = now
        # 2. Lückenfüller: passende Suchen, solange Tempo übrig ist
        if cfg.get("explore", True) and not self.searching:
            if now - self._last_cands > 300 or not self.explorer.fillers:
                self.refresh_fillers()
            # Platz für die eigenen Suchen der nächsten Minute freihalten
            filler_cap = min(budget * 0.85, budget - need - 2)
            while rate < filler_cap and len(self.inflight) < 2 and not waiting:
                f = self.explorer.next(now, self.inflight)
                if not f or not self._submit(f.sq.key, self.poll_filler, f):
                    break
                rate += 1
        if now - self._last_maint > 30 and len(self.inflight) < 2 and rate < budget - 2:
            if self._submit("maint", self.maintenance):
                self._last_maint = now
        nxt = [self.clocks[s.key].next_in(now) for s in sources if s.key in self.clocks]
        self.status["own_count"] = len(sources)
        self.status["next_run"] = now + (min(nxt) if nxt else 30)
        self.status["phase"] = "scannt Vinted" if self.inflight else "beobachtet Vinted"

    MAX_SCAN = 40

    def scan_sources(self) -> list[SourceQuery]:
        """Alle selbst angelegten Suchen, dazu automatische, bis höchstens MAX_SCAN."""
        srcs = self.active_sources()
        manual = [s for s in srcs if s.origin == "manuell"]
        auto = [s for s in srcs if s.origin != "manuell"]
        return manual + auto[:max(0, self.MAX_SCAN - len(manual))]

    def update_config(self, changes: dict) -> dict:
        cfg = super().update_config(changes)
        self._last_cands = 0.0          # Quellen geändert: Lückenfüller neu ableiten
        return cfg

    def search(self, *args, **kwargs):
        """Eine Suche im Tab "Suche" hat Vorrang: solange sie läuft, pausieren die Lückenfüller."""
        self.searching += 1
        try:
            return super().search(*args, **kwargs)
        finally:
            self.searching -= 1

    def refresh_fillers(self) -> None:
        now = time.time()
        self._last_cands = now
        cfg = self.config
        titles = [r["title"] for r in self.store.listings_since(now - 6 * 3600)[:4000]]
        self.explorer.set_candidates(candidates(self.active_sources(), self.profile(), titles,
                                                cfg["domain"], set(cfg.get("explore_blocked") or [])))

    def poll_own(self, sq: SourceQuery) -> int:
        n = self.poll_source(sq)
        polls = self.own_polls.setdefault(sq.key, [])
        polls.append(time.time())
        del polls[:-500]
        return n

    def poll_filler(self, f) -> int:
        n = self.poll_source(f.sq)
        self.explorer.polled(f.sq.key, n, time.time())
        return n

    def run_now(self) -> None:
        for c in self.clocks.values():
            c.force = True
        self._last_cands = 0
        self._last_picks = 0
        self._wake.set()
        if not (self._thread and self._thread.is_alive()):
            # pausiert: einmal alle Quellen direkt abfragen
            for sq in self.scan_sources():
                self._submit(sq.key, self.poll_own, sq)

    def run_cycle(self) -> dict:
        """Einmal alle Quellen abfragen und auswerten (für Tests und "Jetzt prüfen" ohne Schleife)."""
        for sq in self.scan_sources():
            try:
                self.poll_own(sq)
            except VintedError as e:
                self._err(e)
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
        # Erneuert hat Vinted, wenn etwas Neues dazukam. (Umsortierungen ohne Neues gibt es auch
        # zwischen den Erneuerungen – die würden den Takt verfälschen.)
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
        # Inseratsseiten prüfen kostet Anfragen: nur, wenn im Tempo noch Luft ist
        item_checks = item_checks and self.status.get("rate", 0) < self.budget_now * 0.7
        self._resolve_observations(item_checks)
        if item_checks:
            self._confirm_gone()
            if self.cycle_no % 2 == 0:      # Likes/Angebote/Upload-Zeit: jede Minute ein paar Seiten
                try:
                    self._detail_checks()
                except VintedError as e:
                    self._err(e)
        self._load_rates()
        if self.cycle_no % 10 == 0:          # Ertrag je Quelle: alle 5 Min. reicht
            self._source_credit()
        self.cycle_no += 1
        if self.cycle_no % 120 == 119:
            self.store.prune()

    def _source_credit(self) -> None:
        """Was jede Quelle in 24 Std. gebracht hat. Gezählt wird nur, wer ein Inserat ZUERST fand."""
        now = time.time()
        rows = [r for r in self.store.listings_since(now - 86400) if r.get("sources")]
        first = {}
        hide_kids = self.config.get("hide_kids", True)
        found: dict[str, int] = {}          # alles, was eine Quelle gefunden hat (auch nicht als Erste)
        for r in rows:
            src = json.loads(r["sources"] or "[]")
            if src:
                first[r["id"]] = src[0]
                if not ((hide_kids and is_kids(r)) or is_junk(r)):
                    for k in set(src):
                        found[k] = found.get(k, 0) + 1
        if not first:
            return
        clicked, saved, hidden = self.clicked_ids(), self.saved_ids(), self.hidden_ids()
        credit: dict[str, float] = {}
        new: dict[str, int] = {}
        for d in enrich([r for r in rows if r["id"] in first], self.profile(), self.store.id_clock(), now):
            if d["age_min"] > 180:
                continue          # alte Inserate (z. B. beim ersten Abruf mitgeladen) zählen nicht
            if (hide_kids and is_kids(d)) or is_junk(d):
                continue          # ausgeblendete Kinderartikel/Gewinnspiele sind für dich kein Ertrag
            k = first[d["id"]]
            new[k] = new.get(k, 0) + 1
            p = self.model.predict(self._features(d))
            disc = (d["discount_pct"] or 0) * ref_trust(d)
            c = 0.0
            if (disc >= 15 or p >= 0.45) and not d["suspicious"]:
                c += 1
            if d["personal"] >= 0.3:
                c += 0.5
            if d["id"] in clicked:
                c += 2
            if d["id"] in saved:
                c += 4
            if d["id"] in hidden:
                c -= 1
            credit[k] = credit.get(k, 0.0) + c
        self.explorer.set_good(credit, new)
        self.source_stats = {k: {"new": new.get(k, 0), "good": round(credit.get(k, 0.0), 1),
                                 "found": found.get(k, 0)}
                             for k in set(new) | set(credit) | set(found)}
        self.store.set_setting("explore_stats", self.explorer.state(now))

    def scan_overview(self) -> dict:
        """Was das Radar gerade scannt – für die Anzeige."""
        now = time.time()
        own = []
        for sq in self.scan_sources():
            c = self.clocks.get(sq.key)
            polls = [t for t in self.own_polls.get(sq.key, []) if now - t < 86400]
            st = self.source_stats.get(sq.key, {})
            own.append({"key": sq.key, "label": sq.label, "origin": sq.origin,
                        "last": c.last_poll if c and c.last_poll else None,
                        "period": round(c.period) if c and c.last_change else None,
                        "polls": len(polls), "new": st.get("new", 0), "good": st.get("good", 0)})
        cfg = self.config
        return {"own": own, "fillers": self.explorer.summary(now) if cfg.get("explore", True) else [],
                "explore": cfg.get("explore", True), "rate": self.status.get("rate", 0),
                "budget": cfg.get("scan_rate", 40), "blocked": len(cfg.get("explore_blocked") or [])}

    # ---------- Regelmäßige Suchen verwalten ----------
    SETTING_KEYS = ("auto_searches", "auto_brands", "auto_saved", "explore", "hide_kids", "scan_rate")

    def check_info(self, keys: list[str], now: float) -> dict:
        """Wann zuletzt geprüft, wie oft (Abstand in der letzten halben Stunde), wann als Nächstes."""
        last, gaps, nxt = 0.0, [], None
        for k in keys:
            c = self.clocks.get(k)
            if c and c.last_poll:
                last = max(last, c.last_poll)
                n = c.next_in(now)
                nxt = n if nxt is None else min(nxt, n)
            p = [t for t in self.own_polls.get(k, []) if now - t < 1800]
            if len(p) > 1:
                gaps.append((p[-1] - p[0]) / (len(p) - 1))
        return {"last": last or None, "every": round(sum(gaps) / len(gaps)) if gaps else None,
                "next_in": round(nxt) if nxt is not None else None}

    def sources_overview(self) -> dict:
        cfg = self.config
        stats = self.source_stats
        now = time.time()
        manual = []
        for i, spec in enumerate(cfg["sources"]):
            spec = {**spec, "domain": spec.get("domain") or cfg["domain"]}
            qs = expand_spec(spec, "manuell")
            manual.append({"index": i, "spec": spec, "label": spec_label(clean_spec(spec)),
                           "queries": [q.label for q in qs],
                           "new": sum(stats.get(q.key, {}).get("new", 0) for q in qs),
                           "found": sum(stats.get(q.key, {}).get("found", 0) for q in qs),
                           **self.check_info([q.key for q in qs], now),
                           "good": round(sum(stats.get(q.key, {}).get("good", 0) for q in qs), 1)})
        scanned = {s.key for s in self.scan_sources()}
        auto = [{"key": s.key, "label": s.label, "origin": s.origin, "spec": s.spec,
                 "new": stats.get(s.key, {}).get("new", 0), "good": stats.get(s.key, {}).get("good", 0),
                 "found": stats.get(s.key, {}).get("found", 0), "scanned": s.key in scanned,
                 **self.check_info([s.key], now)}
                for s in self.active_sources() if s.origin != "manuell"]
        budget = float(self.budget_now)
        return {"manual": manual, "auto": auto, "blocked": len(cfg.get("auto_blocked") or []),
                "need": self.status.get("own_need", 0), "budget": round(budget),
                "queries": len(scanned),
                "settings": {k: cfg.get(k) for k in self.SETTING_KEYS}, "domain": cfg["domain"]}

    def save_source(self, spec: dict, index: int | None = None, block_keys: list[str] | None = None) -> dict:
        spec = clean_spec({**spec, "domain": spec.get("domain") or self.config["domain"]})
        if not (spec["terms"] or spec["brands"] or spec["categories"]):
            raise ValueError("Bitte mindestens einen Begriff, eine Marke oder eine Kategorie angeben.")
        cfg = self.config
        sources = list(cfg["sources"])
        if index is None or index < 0 or index >= len(sources):
            sources.append(spec)
        else:
            sources[index] = spec
        changes = {"sources": sources}
        if block_keys:           # automatische Suche übernommen: das Original nicht doppelt scannen
            changes["auto_blocked"] = list(dict.fromkeys((cfg.get("auto_blocked") or []) + block_keys))[-300:]
        self.update_config(changes)
        for q in expand_spec(spec, "manuell"):
            self.clocks.setdefault(q.key, SourceClock()).force = True
        self._wake.set()
        return self.sources_overview()

    def delete_source(self, index: int) -> dict:
        sources = list(self.config["sources"])
        if 0 <= index < len(sources):
            sources.pop(index)
            self.update_config({"sources": sources})
        return self.sources_overview()

    def block_auto(self, keys: list[str] | None, clear: bool = False) -> dict:
        blocked = [] if clear else list(dict.fromkeys((self.config.get("auto_blocked") or []) + (keys or [])))
        self.update_config({"auto_blocked": blocked[-300:]})
        return self.sources_overview()

    def adopt_filler(self, key: str) -> dict:
        f = self.explorer.fillers.get(key)
        if not f:
            raise ValueError("Diese Suche gibt es nicht mehr")
        cfg = self.config
        cfg["sources"].append({k: v for k, v in (f.sq.spec or {}).items() if k != "name"})
        self.update_config({"sources": cfg["sources"]})
        self._last_cands = 0
        return {"ok": True}

    def block_filler(self, key: str) -> dict:
        cfg = self.config
        blocked = list(dict.fromkeys((cfg.get("explore_blocked") or []) + [key]))[-300:]
        self.update_config({"explore_blocked": blocked})
        self.explorer.fillers.pop(key, None)
        return {"ok": True}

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
        cands = []
        for d in enrich(rows, Profile(), self.store.id_clock(), now):
            if d["age_min"] > 30 or is_junk(d):
                continue          # Gewinnspiele & Co. würden die Prognose verfälschen
            x = self._features(d)
            cands.append((self.model.predict(x), d, x))
        # Nur so viele, wie später auch geprüft werden können: die vielversprechendsten und
        # eine Zufallsauswahl (sonst lernt das Modell nur von Spitzenkandidaten)
        cands.sort(key=lambda c: -c[0])
        keep = cands[:15]
        rest = cands[15:]
        keep += random.sample(rest, min(15, len(rest)))
        for p, d, x in keep:
            self.store.add_observation(d["id"], x, p, d["age_min"], now)

    def _learn(self, obs: dict, label: int):
        self.store.label_observation(obs["listing_id"], label)
        if label in (0, 1):
            self.model.update(json.loads(obs["x"]), label)

    def _resolve_observations(self, item_checks: bool):
        now = time.time()
        horizon = HORIZON_MIN * 60
        budget = min(2, self.config.get("label_checks", 2)) if item_checks else 0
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
        for r in rows[:1]:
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
        labels = {k: s.label for k, s in active.items()}
        labels.update({k: f"passend: {f.sq.label}" for k, f in self.explorer.fillers.items()})
        keys = set(labels) | {PICKS_KEY}
        own = set(active)
        # nur frisch aufgetauchte (oder gerade verkaufte) – nicht alles, was zuletzt noch in einer Liste stand
        since = now - (max_age_h + 1) * 3600
        rows = [l for l in self.store.listings_since(since)
                if not l["gone"] and (l["first_seen"] >= since or (l.get("gone_at") or 0) >= now - 2700)
                and set(json.loads(l["sources"] or "[]")) & keys]
        hidden, saved, clicked = self.hidden_ids(), self.saved_ids(), self.clicked_ids()
        rows = [l for l in rows if l["id"] not in hidden]
        prof = self.profile()
        items = enrich(rows, prof, self.store.id_clock(), now)
        seen = self.store.impressions([d["id"] for d in items])
        w_me = 0.15 + 0.15 * prof.confidence
        live, sold = [], []
        for d in items:
            d["saved"] = d["id"] in saved
            d["source_labels"] = ([labels[k] for k in d["sources"] if k in labels][:2]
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
            if not (set(d["sources"]) & own) and not d.get("pick"):
                # nur von einem Lückenfüller gefunden: zählt etwas weniger, außer es passt zu dir
                d["filler_only"] = True
                d["score"] = round(d["score"] - 8 * (1 - max(0.0, d["personal"])), 1)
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
        hide_kids = self.config.get("hide_kids", True)
        live = apply_filters(live, {"hide_kids": hide_kids, **filters, "max_age_h": max_age_h})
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
        sold = [d for d in sold if not (hide_kids and is_kids(d)) and not is_junk(d)]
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
                "picks": self.picks_count, "logged_in": bool(login_cookie(self.config)),
                "login_saved": bool(self.config.get("cookie")),
                "login_problem": (self.client.cookie_error if login_cookie(self.config)
                                  and not self.client.login_active() else None),
                "enabled": self.config["enabled"], "last_error": self.current_error(),
                "rate": self.status.get("rate", 0), "own": len(self.scan_sources()),
                "paused_for": max(0, round(self.pause_until - now)),
                "budget_now": round(self.budget_now), "budget": self.config.get("scan_rate", 40),
                "throttled_recently": now - self.last_throttle < 1800,
                "fillers": len(self.explorer.fillers) if self.config.get("explore", True) else 0}
