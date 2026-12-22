"""Sniper-Engine: fragt die Suchen im Takt von Vinteds Zwischenspeicher ab, bewertet jedes neue Inserat
mit dem Datenpaket und meldet Gewinner sofort.

Ablauf je Suche:
1. Die Uhr (PhaseClock) sagt, wann Vinted die Suche als Nächstes erneuert; kurz danach wird abgefragt.
2. Die erste Abfrage einer Suche ist die Ausgangslage: Was dort schon steht, wird bewertet und gezeigt,
   aber nicht gemeldet (es ist nicht neu).
3. Jedes neue Inserat wird bewertet (Wiederverkaufswert, Gewinn, Sicherheit, Höchstpreis, Angebot).
   Passt es zu den Filtern, wird es gespeichert und sofort gemeldet.
4. Auf Wunsch wird danach die Inseratsseite geprüft (noch zu haben? Kategorie?) und die Bewertung
   nachgeschärft.

Das Tempo ist begrenzt (Abrufe pro Minute, Standard 25). Reicht es nicht für alle Suchen, werden die
weniger ergiebigen nur jede zweite oder vierte Runde abgefragt. Bremst Vinted, pausiert der Sniper und
fährt langsamer wieder an.
"""

from __future__ import annotations

import hashlib
import math
import random
import threading
import time
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor

from ..analysis import normalize
from ..scraper import BlockedError, HTTPStatusError, VintedClient, VintedError
from .clock import DEFAULT_PERIOD, IdClock, PhaseClock
from .fetch import EUR_DOMAINS, Item, fingerprint, host_of, parse_items, watch_url
from .model import Costs, Valuator

POLL_COST = 1.5          # Abrufe je Erneuerung einer Suche (Mittel laut Simulation)
WORKERS = 3
SEEN_PER_WATCH = 2500
GLOBAL_SEEN = 50_000
OLD_AGE = 3600           # älter (laut ID): hochgeschobenes oder lange vorhandenes Inserat
OLD_FLAG = "älteres Inserat (hochgeschoben)"
MAX_WATCHES = 60
CLOCK_KEEP = 6 * 3600
# Sperre: Pause bis zum nächsten einzelnen Versuch (erneutes Abfragen hält eine Sperre eher aufrecht)
BLOCK_WAITS = (15 * 60, 30 * 60, 60 * 60, 60 * 60, 120 * 60)    # gelernten Takt so lange über einen Neustart retten


class TokenBucket:
    def __init__(self, per_min: float, burst: float = 3.0, now: float | None = None):
        self.per_min = per_min
        self.burst = burst
        self.tokens = burst
        self.t = now if now is not None else time.time()

    def _fill(self, now: float) -> None:
        self.tokens = min(self.burst, self.tokens + (now - self.t) * self.per_min / 60.0)
        self.t = now

    def take(self, now: float, need: float = 1.0) -> bool:
        self._fill(now)
        if self.tokens >= need:
            self.tokens -= 1.0
            return True
        return False

    def peek(self, now: float) -> float:
        self._fill(now)
        return self.tokens


class Watch:
    def __init__(self, key: str, kind: str, name: str, spec: dict, prio: float, fam_hint: str | None = None,
                 filt: dict | None = None, info: dict | None = None):
        self.key, self.kind, self.name, self.spec, self.prio = key, kind, name, spec, prio
        self.fam_hint = fam_hint
        self.filt = filt or {}
        self.info = info or {}
        self.url = ""
        self.clock = PhaseClock()
        self.seen: set[int] = set()
        self._seen_q: deque = deque()
        self.baseline_done = False
        self.busy = False
        self.tier = 1
        self.eligible_at = 0.0
        self.polls = self.new_items = self.hits = self.errors = self.overflow = 0
        self.last_poll = 0.0
        self.last_new = 0.0
        self.last_error = ""

    def remember(self, iid: int) -> None:
        if iid in self.seen:
            return
        self.seen.add(iid)
        self._seen_q.append(iid)
        while len(self._seen_q) > SEEN_PER_WATCH:
            self.seen.discard(self._seen_q.popleft())

    def status(self, now: float) -> dict:
        c = self.clock.status()
        if now < self.eligible_at or self.busy or not self.clock.last_poll:
            nxt = max(now, self.eligible_at)
        else:
            nxt = self.clock.next_poll(now)
        return {"key": self.key, "kind": self.kind, "name": self.name, "tier": self.tier, "url": self.url,
                "polls": self.polls, "new": self.new_items, "hits": self.hits, "errors": self.errors,
                "overflow": self.overflow, "last_poll": self.last_poll or None, "last_error": self.last_error or None,
                "next_in": round(max(nxt, self.eligible_at) - now, 1), "clock": c, "info": self.info,
                "ready": self.baseline_done}


def _hash_noise(seed: str) -> float:
    """Feste Zufallszahl (normalverteilt) je Kunde und Nische: Kunden suchen nicht alle dieselben Nischen."""
    h = int(hashlib.sha1(seed.encode()).hexdigest()[:12], 16)
    return random.Random(h).gauss(0, 1)


class SniperEngine:
    def __init__(self, store, client: VintedClient | None = None, notifier=None, quelle=None,
                 now=time.time, sleep=time.sleep):
        self.store = store
        self.client = client or VintedClient(delay=0.2, timeout=15, parallel=WORKERS)
        self.notifier = notifier
        self.quelle = quelle
        self.now = now
        self.sleep = sleep
        self.cfg = store.settings()
        self.pkg: dict | None = None
        self.val: Valuator | None = None
        self.pkg_info: dict = {}
        self.watches: dict[str, Watch] = {}
        self.idclock = IdClock()
        self.idclock.load_cal(store.get("idcal"))
        self.bucket = TokenBucket(self.cfg["rate"], now=now())
        self.pool = ThreadPoolExecutor(WORKERS, thread_name_prefix="sniper")
        self._lock = threading.RLock()
        self._inflight = 0
        self.running = False
        self.paused = bool(store.get("paused", False))
        self.backoff_until = 0.0
        # Sperre durch Vinted (Browser-Prüfung statt Seite): seit wann, Stufe – übersteht Neustarts
        self.block: dict = dict(store.get("block") or {})
        if self.block.get("next"):
            self.backoff_until = float(self.block["next"])
        self.backoff = 0.0
        self.slow_until = 0.0
        self.throttles = 0
        self.last_error = ""
        self.last_error_t = 0.0
        self.latencies: deque = deque(maxlen=3000)     # (Zeit, Sekunden seit Hochladen) neuer Inserate
        self.polls_t: deque = deque(maxlen=3000)       # Zeitpunkte der Abrufe
        self.global_seen: OrderedDict[int, float] = OrderedDict()
        self.verify_q: deque = deque()
        self.started = 0.0
        self._thread: threading.Thread | None = None
        self._house = 0.0
        self._fam_by_name: dict[str, str] = {}

    # ---------- Datenpaket ----------
    def set_package(self, pkg: dict, source: str = "") -> None:
        val = Valuator(pkg)
        fam_by_name = {}
        for key, f in (pkg.get("families") or {}).items():
            fam_by_name[normalize(f.get("label") or key)] = key
            fam_by_name.setdefault(key, key)
        with self._lock:
            self.pkg, self.val, self._fam_by_name = pkg, val, fam_by_name
            self.idclock.rate = float(pkg.get("id_rate") or self.idclock.rate)
            st = pkg.get("stats") or {}
            self.pkg_info = {"generated": pkg.get("generated"), "valid_until": pkg.get("valid_until"),
                             "tickers": st.get("tickers", len(pkg.get("tickers") or [])),
                             "niches": st.get("niches", len(pkg.get("niches") or [])),
                             "comps": st.get("comps"), "sales": st.get("sales"), "source": source,
                             "domain": pkg.get("domain"), "days": pkg.get("days")}
        self.rebuild_watches()

    def package_status(self) -> dict:
        info = dict(self.pkg_info)
        now = self.now()
        if info.get("valid_until"):
            info["expired"] = now > info["valid_until"]
            info["age_h"] = round((now - (info.get("generated") or now)) / 3600, 1)
        if self.quelle is not None:
            info["error"] = self.quelle.error or None
        return info

    # ---------- Einstellungen ----------
    def apply_settings(self, changes: dict) -> dict:
        if "rate" in changes:
            changes["rate"] = max(6, min(60, int(changes["rate"])))
        if "domain" in changes and changes["domain"] not in EUR_DOMAINS:
            raise ValueError("Bitte ein Land mit Euro wählen (die Preise im Datenpaket sind in Euro).")
        for k in ("min_profit", "min_conf", "budget", "ship_in", "offer_max"):
            if k in changes:
                changes[k] = max(0.0, float(changes[k] or 0))
        self.cfg = self.store.save_settings(changes)
        self.bucket.per_min = self.cfg["rate"]
        if {"auto", "niche_count", "niche_roots", "niche_off", "budget", "domain"} & set(changes):
            self.rebuild_watches()
        else:
            self._assign_tiers()
        return self.cfg

    def costs(self, min_profit: float | None = None) -> Costs:
        return Costs(ship_in=float(self.cfg.get("ship_in") or 4.5),
                     min_profit=float(min_profit if min_profit is not None else self.cfg.get("min_profit") or 0))

    # ---------- Suchen ----------
    def niche_list(self) -> list[dict]:
        """Alle Nischen aus dem Paket mit Kennzeichen, ob sie gerade gesucht werden."""
        if not self.pkg:
            return []
        chosen = {w.key for w in self.watches.values() if w.kind == "nische"}
        off = set(self.cfg.get("niche_off") or [])
        out = []
        for n in self.pkg.get("niches") or []:
            key = "n:" + n["ticker"]
            out.append({**{k: n.get(k) for k in ("ticker", "name", "family", "roots", "kurs", "deals_day",
                                                    "listed_day", "avg_profit", "deal_share", "score")},
                        "key": key, "active": key in chosen, "off": n["ticker"] in off})
        return out

    def _select_niches(self) -> list[dict]:
        if not self.pkg or not self.cfg.get("auto"):
            return []
        roots = set(self.cfg.get("niche_roots") or [])
        off = set(self.cfg.get("niche_off") or [])
        budget = float(self.cfg.get("budget") or 0)
        seed = self.store.get("install_id") or ""
        cand = []
        for n in self.pkg.get("niches") or []:
            if n["ticker"] in off or (roots and not roots & set(n.get("roots") or [])):
                continue
            q = dict(n["query"])
            if budget:
                q["price_to"] = min(q.get("price_to") or budget, budget)
                if q["price_to"] < (q.get("price_from") or 0) + 3:
                    continue
            # leicht gestreut: verschiedene Kunden suchen nicht alle exakt dieselben Nischen
            score = n["score"] * math.exp(0.35 * _hash_noise(seed + n["ticker"]))
            cand.append((score, n, q))
        cand.sort(key=lambda x: -x[0])
        return [{**n, "query": q, "rank_score": s} for s, n, q in cand[:max(0, int(self.cfg.get("niche_count") or 0))]]

    def _custom_specs(self) -> list[tuple[str, str, dict, str | None, dict]]:
        """Eigene Suchen → (Schlüssel, Name, Suchabfrage, Familie, Filter)."""
        out = []
        pkg = self.pkg or {}
        fams = pkg.get("families") or {}
        brands = pkg.get("brands") or {}
        by_name = {normalize(b.get("name") or k): (k, b) for k, b in brands.items()}
        budget = float(self.cfg.get("budget") or 0)
        for w in self.store.watches():
            if not w["enabled"]:
                continue
            s = w["spec"]
            cats = [int(c) for c in s.get("cats") or []]
            for f in s.get("fams") or []:
                cats += [int(c) for c in (fams.get(f) or {}).get("cats") or []]
            cats = sorted(set(cats))
            fam_hint = s["fams"][0] if len(s.get("fams") or []) == 1 else None
            ids, no_id = [], []
            for b in s.get("brands") or []:
                hit = by_name.get(normalize(b))
                if hit and hit[1].get("id"):
                    ids.append(str(hit[1]["id"]))
                else:
                    no_id.append(b)
            price_to = s.get("price_to") or (budget or None)
            if budget and price_to:
                price_to = min(price_to, budget)
            base = {"text": (s.get("text") or "").strip(), "cats": cats, "price_from": s.get("price_from") or None,
                    "price_to": price_to, "conditions": s.get("conditions") or []}
            filt = {"sizes": [normalize(x) for x in s.get("sizes") or [] if x.strip()],
                    "exclude": [normalize(x) for x in (s.get("exclude") or "").split(",") if x.strip()],
                    "min_profit": s.get("min_profit")}
            if ids or not no_id:
                out.append((f"e:{w['id']}", w["name"], {**base, "brand_ids": ids}, fam_hint, filt))
            for i, b in enumerate(no_id):
                text = f"{b} {base['text']}".strip()
                out.append((f"e:{w['id']}:{i}", f"{w['name']} · {b}", {**base, "text": text}, fam_hint, filt))
        return out

    def rebuild_watches(self) -> None:
        domain = self.cfg.get("domain") or "de"
        want: list[Watch] = []
        for key, name, spec, fam, filt in self._custom_specs():
            want.append(Watch(key, "eigene", name, spec, prio=1e9, fam_hint=fam, filt=filt))
        for n in self._select_niches():
            q = n["query"]
            spec = {"text": q.get("text") or "", "cats": q.get("cats") or [],
                    "brand_ids": [q["brand_id"]] if q.get("brand_id") else [],
                    "price_from": q.get("price_from"), "price_to": q.get("price_to")}
            fam = (self.val.tickers.get(n["ticker"]) or {}).get("fam") if self.val else None
            want.append(Watch("n:" + n["ticker"], "nische", n["name"], spec, prio=n["rank_score"], fam_hint=fam,
                              info={k: n.get(k) for k in ("family", "deals_day", "avg_profit", "kurs", "roots")}))
        want = want[:MAX_WATCHES]
        with self._lock:
            new: dict[str, Watch] = {}
            for w in want:
                w.url = watch_url(w.spec, domain)
                old = self.watches.get(w.key)
                if old is not None and old.url == w.url:
                    old.name, old.prio, old.fam_hint, old.filt, old.info = w.name, w.prio, w.fam_hint, w.filt, w.info
                    new[w.key] = old
                else:
                    self._restore_clock(w, self.now())
                    new[w.key] = w
            self.watches = new
        self._assign_tiers()

    def _assign_tiers(self) -> None:
        """Reicht das Tempo nicht für alle Suchen in jeder Runde, kommen die weniger ergiebigen seltener dran."""
        cap = 0.85 * self.cfg["rate"] * (0.7 if self.now() < self.slow_until else 1.0)
        used = 0.0
        with self._lock:
            ws = sorted(self.watches.values(), key=lambda w: -w.prio)
            for w in ws:
                per_min = POLL_COST * 60.0 / (w.clock.period or DEFAULT_PERIOD)
                for tier in (1, 2, 4, 8):
                    if used + per_min / tier <= cap or tier == 8:
                        w.tier = tier
                        used += per_min / tier
                        break

    def capacity(self) -> dict:
        per = POLL_COST * 60.0 / DEFAULT_PERIOD
        return {"rate": self.cfg["rate"], "realtime": int(0.85 * self.cfg["rate"] / per),
                "watches": len(self.watches), "tiers": {t: sum(1 for w in self.watches.values() if w.tier == t)
                                                         for t in (1, 2, 4, 8)}}

    # ---------- Lauf ----------
    def start(self) -> None:
        if self.running:
            return
        self.running = True
        self.started = self.now()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="sniper-takt")
        self._thread.start()

    def stop(self) -> None:
        self.running = False

    def set_paused(self, paused: bool) -> None:
        self.paused = bool(paused)
        self.store.put("paused", self.paused)

    def _loop(self) -> None:
        while self.running:
            try:
                wait = self.step()
            except Exception as e:                   # der Takt darf nie stehen bleiben
                self._error(f"Interner Fehler: {type(e).__name__}: {e}")
                wait = 1.0
            self.sleep(max(0.03, min(wait, 0.25)))

    def step(self) -> float:
        """Eine Runde des Takts: fällige Suchen abfragen. Gibt zurück, wie lange bis zur nächsten Runde."""
        now = self.now()
        if now - self._house > 60:
            self._house = now
            self._housekeeping(now)
        if self.paused or now < self.backoff_until or self.val is None:
            return 0.5
        if self.block.get("since"):
            # Nach der Pause erst ein einzelner Abruf: lässt Vinted wieder abrufen, laufen alle Suchen weiter
            if self._inflight:
                return 0.5
            with self._lock:
                ws = [w for w in self.watches.values() if not w.busy]
            if ws and self.bucket.take(now):
                w = ws[0]
                with self._lock:
                    w.busy = True
                    self._inflight += 1
                self.pool.submit(self._poll_safe, w)
            return 0.5
        # Prüfung vor dem Alarm hat Vorrang (der Alarm wartet darauf)
        while self.verify_q and self.verify_q[0][1] and self._inflight < WORKERS and self.bucket.take(now):
            item_id, _ = self.verify_q.popleft()
            with self._lock:
                self._inflight += 1
            self.pool.submit(self._verify_safe, item_id, True)
        due: list[tuple[float, Watch]] = []
        wait = 0.25
        with self._lock:
            ws = list(self.watches.values())
        for w in ws:
            if w.busy or now < w.eligible_at:
                if not w.busy:
                    wait = min(wait, w.eligible_at - now)
                continue
            t = w.clock.next_poll(now)
            if t <= now + 0.02:
                due.append((t - (8.0 if w.kind == "eigene" else min(6.0, w.prio / 400.0)), w))
            else:
                wait = min(wait, t - now)
        due.sort(key=lambda x: x[0])
        for _, w in due:
            if self._inflight >= WORKERS or not self.bucket.take(now):
                break
            with self._lock:
                w.busy = True
                self._inflight += 1
            self.pool.submit(self._poll_safe, w)
        # Prüfung von Inseratsseiten (nach dem Alarm): nur mit freiem Tempo
        while self.verify_q and self._inflight < WORKERS:
            item_id, before = self.verify_q[0]
            if not before and self.bucket.peek(now) < 1.5:
                break
            if not self.bucket.take(now):
                break
            self.verify_q.popleft()
            with self._lock:
                self._inflight += 1
            self.pool.submit(self._verify_safe, item_id, before)
        return wait

    def _save_clocks(self, now: float) -> None:
        """Gelernten Takt je Suchadresse merken: nach einem Neustart muss er nicht neu gelernt werden."""
        with self._lock:
            ws = list(self.watches.values())
        saved = {k: v for k, v in (self.store.get("clocks") or {}).items() if now - v[3] < CLOCK_KEEP}
        for w in ws:
            if w.clock.base is not None:
                saved[w.url] = [w.clock.base[0], w.clock.base[1], w.clock.period, now]
        self.store.put("clocks", saved)

    def _restore_clock(self, w: Watch, now: float) -> None:
        v = (self.store.get("clocks") or {}).get(w.url)
        if v and now - v[3] < CLOCK_KEEP:
            w.clock.period = float(v[2])
            w.clock.base = (float(v[0]), float(v[1]))

    def _housekeeping(self, now: float) -> None:
        self._restore_rate(now)
        self._save_clocks(now)
        self._assign_tiers()
        self.store.cleanup(now)
        while len(self.global_seen) > GLOBAL_SEEN:
            self.global_seen.popitem(last=False)
        if self.quelle is not None and self.quelle.due(now):
            threading.Thread(target=self.refresh_package, daemon=True, name="paket").start()

    def refresh_package(self, force: bool = False) -> dict:
        """Neue Fassung des Datenpakets vom Server holen (falls eingestellt)."""
        from .quelle import PaketError
        try:
            pkg = self.quelle.from_server(force=force)
        except PaketError as e:
            return {"ok": False, "error": str(e)}
        if pkg is not None:
            self.set_package(pkg, "server")
            return {"ok": True, "updated": True}
        return {"ok": True, "updated": False}

    # ---------- Abfrage ----------
    def _poll_safe(self, w: Watch) -> None:
        try:
            self.poll(w)
        except Exception as e:
            w.errors += 1
            w.last_error = f"{type(e).__name__}: {e}"
            self._error(w.last_error)
        finally:
            with self._lock:
                w.busy = False
                self._inflight -= 1

    def poll(self, w: Watch) -> list[dict]:
        t0 = self.now()
        self.polls_t.append(t0)
        try:
            html = self.client._get(w.url, anon=True)
        except BlockedError:
            self._blocked()
            return []
        except HTTPStatusError as e:
            if e.code in (403, 429):
                self._throttled(e)
            else:
                w.errors += 1
                w.last_error = str(e)
                self.store.count(t0, polls=1, errors=1)
            return []
        except VintedError as e:
            w.errors += 1
            w.last_error = str(e)
            self._error(str(e))
            self.store.count(t0, polls=1, errors=1)
            return []
        if self.block.get("since"):
            self._unblocked()
        items = parse_items(html, host_of(self.cfg.get("domain") or "de"))
        return self.handle(w, items, t0)

    def handle(self, w: Watch, items: list[Item], t0: float) -> list[dict]:
        """Antwort einer Suche verarbeiten; gibt die neuen Treffer zurück."""
        t1 = self.now()
        res = w.clock.observe(t0, fingerprint(items))
        w.polls += 1
        w.last_poll = t0
        w.last_error = ""
        if self.backoff and t0 > self.backoff_until + 300:
            self.backoff = 0.0                       # länger ohne Bremse: wieder normal
        if res == "alt":
            self.store.count(t0, polls=1)
            return []
        if items:
            self.idclock.see(max(i.id for i in items), t0)
        new = [i for i in items if i.id not in w.seen]
        for i in new:
            w.remember(i.id)
        if w.tier > 1 and res == "neu" and w.clock.base is not None:
            # seltener abfragen: die nächste(n) Erneuerung(en) auslassen
            w.eligible_at = t0 + (w.tier - 1) * w.clock.period + 10
        hits: list[dict] = []
        if not w.baseline_done:
            w.baseline_done = True
            for i in items:
                if i.id in self.global_seen:
                    continue
                self.global_seen[i.id] = t1
                h = self._evaluate(w, i, t1, baseline=True)
                if h:
                    hits.append(h)
            self.store.count(t0, polls=1, fresh=1)
            return hits
        if len(new) >= 90 and len(items) >= 90:
            w.overflow += 1                          # mehr Neues als auf eine Seite passt: Suche zu breit
        if new:
            w.new_items += len(new)
            w.last_new = t1
        lat_sum, lat_n = 0.0, 0
        for i in new:
            if i.id in self.global_seen:
                continue
            self.global_seen[i.id] = t1
            age = self.idclock.age(i.id, t1)
            if age is not None and age < OLD_AGE and not i.promoted:
                self.latencies.append((t1, age))
                lat_sum += age
                lat_n += 1
            h = self._evaluate(w, i, t1, age=age)
            if h:
                hits.append(h)
        self.store.count(t0, polls=1, fresh=int(res == "neu"), new_items=len(new), lat_sum=lat_sum, lat_n=lat_n)
        return hits

    # ---------- Bewertung ----------
    def _item_ok(self, w: Watch, it: Item) -> bool:
        if self.cfg.get("hide_business") and it.business:
            return False
        nt = normalize(it.title)
        for x in w.filt.get("exclude") or []:
            if x and x in nt:
                return False
        sizes = w.filt.get("sizes") or []
        if sizes:
            sz = normalize(it.size)
            parts = {p.strip() for p in sz.replace("/", " ").replace("·", " ").split()}
            if not any(s == sz or s in parts for s in sizes):
                return False
        return True

    def passes(self, est, price: float, min_profit: float | None = None) -> bool:
        cfg = self.cfg
        mp = float(min_profit if min_profit is not None else cfg.get("min_profit") or 0)
        if est.conf < float(cfg.get("min_conf") or 0):
            return False
        flags = est.flags or []
        if cfg.get("hide_kids") and "Kinderartikel?" in flags:
            return False
        if cfg.get("hide_accessory") and "Zubehör?" in flags:
            return False
        if cfg.get("hide_fake") and ("Fälschungsrisiko" in flags or any(f.startswith("Betrugsrisiko") for f in flags)):
            return False
        budget = float(cfg.get("budget") or 0)
        if est.action == "kaufen":
            return est.profit >= mp and (not budget or price <= budget)
        if est.action == "angebot" and cfg.get("offers"):
            return (est.offer is not None and est.offer >= price * (1 - float(cfg.get("offer_max") or 0))
                    and (est.offer_profit or 0) >= mp and (not budget or est.offer <= budget))
        return False

    def _evaluate(self, w: Watch, it: Item, t: float, baseline: bool = False, age: float | None = None) -> dict | None:
        if self.val is None or not self._item_ok(w, it):
            return None
        mp = w.filt.get("min_profit")
        est = self.val.estimate({"title": it.title, "brand": it.brand, "price": it.price, "cond": it.cond,
                                 "size": it.size, "fee": it.fee}, fam_hint=w.fam_hint, costs=self.costs(mp))
        if est is None or not self.passes(est, it.price, mp):
            return None
        old = age is not None and age >= OLD_AGE and not baseline
        if old:
            est.flags.append(OLD_FLAG)
        hit = {"id": it.id, "found": t, "watch": w.key, "watch_name": w.name, "title": it.title, "brand": it.brand,
               "price": it.price, "fee": est.fee, "size": it.size, "cond": it.cond, "url": it.url, "photo": it.photo,
               "business": int(it.business), "fav": it.fav, "age": age, "latency": age,
               "est": est.as_dict(), "profit": est.offer_profit if est.action == "angebot" else est.profit,
               "score": self._score(est, it.price), "action": est.action, "baseline": int(baseline), "alerted": 0,
               "state": "neu"}
        if not self.store.add_hit(hit):
            return None
        w.hits += 1
        self.store.count(t, hits=1, profit=float(hit["profit"] or 0))
        if baseline or (old and not self.cfg.get("alert_old")):
            return hit                           # anzeigen, aber nicht melden (nicht neu im Rennen)
        mode = self.cfg.get("pruefen") or "nach"
        if mode == "vor":
            self.verify_q.appendleft((it.id, True))
        else:
            self._alert(hit)
            if mode == "nach":
                self.verify_q.append((it.id, False))
        return hit

    @staticmethod
    def _score(est, price: float) -> float:
        """Erwarteter Gewinn für die Reihenfolge. Bei Angeboten zählt, wie wahrscheinlich der Verkäufer annimmt:
        je größer der nötige Nachlass, desto seltener (bei 40 % fast nie)."""
        if est.action != "angebot" or not est.offer or not price:
            return est.score
        cut = max(0.0, 1 - est.offer / price)
        accept = max(0.1, 1 - cut / 0.4)
        return (est.offer_profit or 0) * est.conf * (0.6 + 0.4 * est.demand) * accept

    def _alert(self, hit: dict) -> None:
        if self.notifier is not None:
            self.notifier.send(hit)
        self.store.update_hit(hit["id"], alerted=1)
        hit["alerted"] = 1
        self.store.count(self.now(), alerts=1)

    # ---------- Inseratsseite prüfen ----------
    def family_of_path(self, path: list[str]) -> str | None:
        names = [normalize(p) for p in path or []]
        for i in range(len(names) - 1, -1, -1):
            if i > 0:
                two = f"{names[i - 1]} › {names[i]}"
                if two in self._fam_by_name:
                    return self._fam_by_name[two]
            if names[i] in self._fam_by_name:
                return self._fam_by_name[names[i]]
        return None

    def _verify_safe(self, item_id: int, before: bool) -> None:
        try:
            self.verify(item_id, before)
        except Exception as e:
            self._error(f"Prüfen der Inseratsseite: {type(e).__name__}: {e}")
            if before:
                h = self.store.hit(item_id)
                if h and not h["alerted"]:
                    self._alert(h)                # lieber ungeprüft melden als gar nicht
        finally:
            with self._lock:
                self._inflight -= 1

    def verify(self, item_id: int, before: bool = False) -> dict | None:
        h = self.store.hit(item_id)
        if not h:
            return None
        try:
            d = self.client.fetch_item(h["url"])
        except BlockedError:
            self._blocked()
            raise
        except HTTPStatusError as e:
            if e.code in (403, 429):
                self._throttled(e)
            raise
        status = ("verkauft" if d.sold else "reserviert" if d.reserved else "weg" if (d.gone or d.closed)
                  else "verfügbar")
        checked = {"status": status, "upload": d.upload_text or None, "cats": d.category_path or [],
                   "t": self.now(), "fav": d.favourites}
        if d.upload_text:
            self.idclock.calibrate(item_id, d.upload_text, checked["t"])
            self.store.put("idcal", self.idclock.cal_values())
        est = h["est"]
        if self.val is not None and d.category_path:
            fam = self.family_of_path(d.category_path)
            w = self.watches.get(h["watch"])
            mp = (w.filt.get("min_profit") if w else None)
            e2 = self.val.estimate({"title": h["title"], "brand": h["brand"], "price": d.price or h["price"],
                                    "cond": h["cond"], "size": h["size"], "fee": h["fee"],
                                    "category_path": d.category_path},
                                   fam_hint=fam or (w.fam_hint if w else None), costs=self.costs(mp))
            if e2 is None or not self.passes(e2, d.price or h["price"], mp):
                checked["note"] = "Nach Prüfung der Kategorie kein Gewinn mehr"
            if e2 is not None:
                est = e2.as_dict()
        upd = {"checked": checked, "est": est}
        if checked.get("note"):
            upd["state"] = "geprüft: kein Deal"
        self.store.update_hit(item_id, **upd)
        h.update(upd)
        if before and not h["alerted"] and status == "verfügbar" and not checked.get("note"):
            self._alert(h)
        return h

    # ---------- Bremse und Fehler ----------
    def _throttled(self, e: HTTPStatusError) -> None:
        now = self.now()
        self.throttles += 1
        self.backoff = min(600.0, max(60.0, self.backoff * 2 if self.backoff else 60.0, e.retry_after or 0))
        self.backoff_until = now + self.backoff
        self.slow_until = now + 3600
        self.bucket.per_min = max(6, self.cfg["rate"] * 0.7)
        self._error(f"Vinted bremst (HTTP {e.code}) – Pause für {int(self.backoff)} s, danach langsamer.")
        self.store.count(now, throttled=1, polls=1)

    def _blocked(self) -> None:
        """Vinted zeigt eine Browser-Prüfung statt der Seite: lange Pause, danach ein einzelner Versuch."""
        now = self.now()
        b = self.block
        if b.get("since") and now < self.backoff_until:
            return                      # gleichzeitig laufende Abrufe zählen nicht noch einmal
        first = not b.get("since")
        level = 0 if first else int(b.get("level", 0)) + 1
        wait = BLOCK_WAITS[min(level, len(BLOCK_WAITS) - 1)]
        self.block = {"since": b.get("since") or now, "next": now + wait, "level": level,
                      "notified": bool(b.get("notified"))}
        self.backoff_until = now + wait
        self.throttles += 1
        self.store.count(now, throttled=1, polls=1)
        self._error(f"Vinted blockiert automatische Abrufe (Browser-Prüfung). Nächster Versuch in "
                    f"{wait // 60} Min.")
        if level >= 1 and not self.block["notified"]:
            self.block["notified"] = True
            if self.notifier is not None:
                self.notifier.send({"notice": "Vinted lässt den Sniper gerade nicht auf die Suchseiten (Browser-Prüfung). "
                                              "Er pausiert und versucht es einzeln wieder – bis dahin kommen keine Alarme.",
                                    "head": "⏸ Sniper pausiert"})
        self.store.put("block", self.block)

    def _unblocked(self) -> None:
        b = self.block
        self.block = {}
        self.store.put("block", {})
        self.backoff, self.backoff_until = 0.0, 0.0
        now = self.now()
        self.slow_until = now + 3600                      # eine Stunde langsamer wieder anlaufen
        self.bucket.per_min = max(6, self.cfg["rate"] * 0.5)
        self._error("")
        if b.get("notified") and self.notifier is not None:
            self.notifier.send({"notice": "Vinted lässt den Sniper wieder abrufen – die Alarme laufen wieder.",
                                "head": "▶ Sniper läuft wieder"})

    def _restore_rate(self, now: float) -> None:
        """Eine Stunde ohne neue Bremse: wieder im eingestellten Tempo (prüft der Takt jede Minute)."""
        if self.slow_until and now >= self.slow_until:
            self.slow_until = 0.0
            self.bucket.per_min = self.cfg["rate"]
            self._assign_tiers()

    def _error(self, msg: str) -> None:
        self.last_error, self.last_error_t = msg, self.now()

    # ---------- Treffer bewerten (Preis-Check) ----------
    def evaluate_text(self, title: str, price: float, cond: str = "", brand: str = "", family: str | None = None) -> dict:
        if self.val is None:
            raise ValueError("Noch kein Datenpaket geladen.")
        est = self.val.estimate({"title": title, "brand": brand, "price": price, "cond": cond},
                                fam_hint=family or None, costs=self.costs())
        if est is None:
            return {"ok": False, "why": "Dazu gibt es im Datenpaket keinen Wert (Marke unbekannt oder zu wenige Daten)."}
        return {"ok": True, "est": est.as_dict(), "passes": self.passes(est, price)}

    # ---------- Status ----------
    def status(self) -> dict:
        now = self.now()
        lat = sorted(a for t, a in self.latencies if now - t < 3600)
        recent = sum(1 for t in self.polls_t if now - t < 60)
        phase = ("kein Paket" if self.val is None else "pausiert" if self.paused else
                 "blockiert" if self.block.get("since") else
                 "gebremst" if now < self.backoff_until else "läuft" if self.running else "aus")
        locked = sum(1 for w in self.watches.values() if w.clock.locked)
        return {"phase": phase, "paused": self.paused, "rate_now": recent, "rate": self.cfg["rate"],
                "backoff_until": self.backoff_until if now < self.backoff_until else None,
                "blocked": ({"since": self.block["since"], "next_in": max(0, round(self.backoff_until - now))}
                            if self.block.get("since") else None),
                "throttles": self.throttles,
                "error": self.last_error if now - self.last_error_t < 300 else None,
                "watches": len(self.watches), "locked": locked, "capacity": self.capacity(),
                "latency": {"n": len(lat), "median": lat[len(lat) // 2] if lat else None,
                            "p90": lat[int(len(lat) * 0.9)] if lat else None},
                "package": self.package_status(), "started": self.started or None,
                "alerts": self.notifier.status() if self.notifier else None, "verify_queue": len(self.verify_q),
                "id_offset": round(self.idclock.offset), "id_samples": len(self.idclock._cal)}
