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
* **Genauer werden.** Belebte Bereiche werden in ihre Unterkategorien aufgeteilt (z. B. „Videospiele &
  Konsolen“ → Konsolen, Spiele, Zubehör). Die Inserate bekommen so genauere Kategorien – wichtig für die
  Börse. Dazu fragt der Scanner die wichtigsten Börsen-Werte gezielt ab (Marke + Modell in ihrer
  Kategorie), damit es für sie mehr Daten und mehr erkannte Verkäufe gibt.
* **Markenpanel.** Für die Börse fragt er die häufigsten Marken (Standard 150) im festen Takt über
  Vinteds Markenfilter ab und prüft von jeder Marke gleich viele zufällig gewählte Inserate nach
  6 Std. bis 7 Tagen nach (``panel``). So entstehen je Marke Uploads pro Tag, Angebotspreise,
  Verkaufsquote und Verkaufspreise, unabhängig davon, wo der Scanner gerade nach Deals sucht.
"""

from __future__ import annotations

import math
import random
import threading
from collections import defaultdict
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .mstore import MarketStore
from .radar import SourceClock, disappeared
from .scraper import PER_PAGE, BlockedError, SearchQuery, VintedError
from . import notify
from .valuation import MarketIndex, assess, brand_key, buyer_fee, cond_group, paid_price
from .analysis import normalize
from .boerse import REFRESH_EVERY as BOERSE_EVERY, Boerse
from .words import is_junk, is_kids
from . import panel as P
from .nische import NicheTracker

# Welche Teile des Katalogs gescannt werden: bei Mode die Unterkategorien (Jacken, Sneaker …),
# sonst die Bereiche darunter. Kinderkleidung bleibt außen vor (wenig Wiederverkaufswert).
DEEP_ROOTS = {"Damen": ("Kleidung", "Schuhe", "Taschen", "Accessoires"),
              "Herren": ("Kleidung", "Schuhe", "Accessoires")}
FLAT_ROOTS = ("Designerartikel", "Elektronik", "Hobby- & Sammlerartikel", "Home", "Bücher & andere Medien", "Sport")
EXTRA = ("Damen › Beauty › Parfums", "Herren › Körper- & Gesichtspflege", "Kinder › Spielzeug",
         "Kinder › Kinderwagen, Tragen & Autositze")
SKIP_WORDS = ("Unterwäsche", "Nachtwäsche", "Socken", "Umstandskleidung", "Kostüme", "Kleiderhüllen",
              "Essen", "Zeitschriften", "Büromaterial")
# Belebte Bereiche in ihre Unterkategorien aufteilen: genauere Kategorien für Börse und Marktdaten
# (Inserate in der Liste nennen ihre Kategorie nicht – sie bekommen die des abgefragten Bereichs).
SPLIT_ROOTS = ("Designerartikel", "Elektronik", "Hobby- & Sammlerartikel", "Home", "Bücher & andere Medien",
               "Sport", "Kinder")
SPLIT_RATE = 6.0             # Produkt-Bereiche ab so vielen neuen Inseraten pro Minute aufteilen
SPLIT_RATE_FASHION = 15.0    # Mode erst ab so vielen (dort steckt das Modell meist im Titel)
SPLIT_MIN_POLLS = 6          # erst, wenn die Rate gemessen ist
MAX_DEPTH = 3                # nicht feiner als „Damen › Schuhe › Stiefel › Stiefeletten“
MAX_SEGMENTS = 320           # sonst reicht das Tempo nicht mehr, um jeden Bereich regelmäßig zu besuchen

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
    "ticker_share": 0.12,    # Anteil für gezielte Abfragen der wichtigsten Börsen-Werte
    "watch_auto": 25,        # so viele Börsen-Produkte (die umsatzstärksten) gezielt abfragen, dazu deine Merkliste
    "deal_focus": True,      # solange die Deals-Seite offen ist: Tempo vor allem für neue Inserate
    "panel": True,           # Markenpanel: feste Stichprobe je Marke für die Börse
    "panel_size": 150,       # so viele Marken (die häufigsten) …
    "panel_extra": [],       # … dazu diese (Markennamen)
    "panel_share": 0.15,     # Anteil der Anfragen für die Abrufe der Panel-Marken
    "nische_share": 0.2,     # Anteil für „Kurs auf Abruf“: vollständige Durchläufe deiner Nischen
}

ROUND_SIZE = 10              # Deal-Runde: so viele der ergiebigsten Bereiche sofort abfragen
ROUND_MAX_S = 90.0           # spätestens dann ist eine Deal-Runde vorbei
WATCH_S = 75.0               # so lange nach dem letzten Abruf der Deals-Seite gilt sie als offen
# Anteile für Nachprüfungen, tiefe Abrufe und gezielte Abfragen, solange jemand die Deals-Seite ansieht:
# Das frei werdende Tempo geht an neue Inserate (Marktdaten werden dann etwas langsamer gesammelt).
FOCUS = {"check": 0.5, "deep": 0.34, "ticker": 0.5}

REFRESH = 120.0              # Vinted liefert pro Abfrage nur etwa alle 2 Min. Neues
# Sperre (Browser-Prüfung statt Seite): so lange Pause bis zum nächsten einzelnen Versuch. Erneutes
# Abfragen hält eine Sperre eher aufrecht – deshalb erst nach 15 Min., dann immer seltener.
BLOCK_WAITS = (15 * 60, 30 * 60, 60 * 60, 60 * 60, 120 * 60)
RESUME_SHARE, RESUME_S = 0.5, 6 * 3600    # danach 6 Std. lang höchstens halbes Tempo
MAX_IDLE = 3600.0            # jeder Bereich spätestens stündlich
AUTO_MIN_PROFIT = 5.0        # „Gewinn ab: automatisch“: ab 10 € – oder ab 5 € bei mindestens …
AUTO_MIN_ROI = 0.30          # … 30 % Rendite
SAMPLE_AGES_H = (6, 24, 72, 168)
DEEP_PAGES = 3               # tiefer Abruf: so viele Seiten (je 96 Inserate)
DEEP_SHIFT = 150             # so viele neue Inserate dürfen zwischen zwei tiefen Abrufen dazukommen


class Segment:
    def __init__(self, cat: dict, base: int | None = None):
        self.id = str(cat["id"])
        self.cat = int(cat["id"])
        self.base = int(base or cat["id"])     # Bereich, unter dem die Bewertung vergleicht
        self.label = cat["path"]
        self.depth = int(cat.get("depth") if cat.get("depth") is not None else len(cat["path"].split(" › ")) - 1)
        self.root = " › ".join(cat["path"].split(" › ")[:2])
        self.query: dict | None = None         # gezielte Abfrage (Börsen-Wert) statt einer Kategorie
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

    def max_idle(self) -> float:
        """Spätestens nach dieser Zeit wieder abfragen, damit die Marktdaten nicht veralten: stündlich,
        ruhige Bereiche erst, wenn sich etwa 45 neue Inserate angesammelt haben (höchstens 6 Std.)."""
        return max(MAX_IDLE, min(6 * 3600.0, 45 / max(self.rate, 0.01) * 60))

    def expected_gain(self, now: float, total_polls: int) -> float:
        """Erwarteter Nutzen, diesen Bereich jetzt abzufragen."""
        dt = now - self.last_poll if self.last_poll else 3600.0
        if dt < REFRESH * 0.9:
            return -1.0                                   # Vinted hat noch nichts Neues
        new = min(PER_PAGE, self.rate * dt / 60)
        bonus = 1.2 * math.sqrt(math.log(total_polls + 2) / (self.polls + 1))   # erst einmal ausprobieren
        # Marktdaten nicht veralten lassen: je länger überfällig, desto dringender – sonst kommen ruhige
        # Bereiche (Sport, Home …) nie dran, sammeln keine Vergleiche und finden deshalb nie Deals
        idle = self.max_idle()
        stale = 5.0 + 5.0 * min(3.0, (dt - idle) / idle) if dt > idle else 0.0
        return new * self.vpi + bonus + stale


def children_map(cats: list[dict]) -> dict[int, list[dict]]:
    kids: dict[int, list[dict]] = defaultdict(list)
    for c in cats:
        if c.get("parent") is not None:
            kids[int(c["parent"])].append(c)
    return kids


def sub_segments(seg: Segment, kids: dict[int, list[dict]]) -> list[Segment]:
    """Die Unterkategorien eines Bereichs als eigene Bereiche (Bewertung weiter unter dem alten)."""
    return [Segment(c, base=seg.base) for c in kids.get(seg.cat, ())
            if not any(w in c["path"] for w in SKIP_WORDS)]


def split_rate(seg: Segment) -> float:
    return SPLIT_RATE if seg.label.split(" › ")[0] in SPLIT_ROOTS else SPLIT_RATE_FASHION


def build_segments(cats: list[dict], splits=()) -> list[Segment]:
    """Die Scan-Bereiche. ``splits``: IDs von Bereichen, die in ihre Unterkategorien aufgeteilt sind."""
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
    if not splits:
        return uniq
    splits = {str(x) for x in splits}
    kids = children_map(cats)
    res, queue = [], list(uniq)
    while queue:
        s = queue.pop(0)
        ch = sub_segments(s, kids) if s.id in splits else []
        if len(ch) >= 2:
            queue.extend(c for c in ch if c.id not in seen)
            seen.update(c.id for c in ch)
        else:
            res.append(s)
    return res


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
        self.pool = ThreadPoolExecutor(4, thread_name_prefix="markt")   # 3 Abrufe + 1 Rechenauftrag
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
        # Sperre durch Vinted: seit wann, nächster Versuch, Stufe (übersteht Neustarts)
        self.block: dict = dict(store.get_setting("block") or {})
        self.block.pop("probing", None)
        self.notify = notify.desktop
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
        self.check_credit: dict[str, float] = {}       # Guthaben je Art der Nachprüfung (siehe check_mix)
        self.recent_check_kinds: list[str] = []         # Anlass der letzten 10 Nachprüfungen
        self.status: dict = {"phase": "startet", "last_error": None, "last_error_ts": 0}
        # Kategorien, aufgeteilte Bereiche, gezielte Abfragen
        self.cats: list[dict] = []
        self.catmap: dict[int, dict] = {}
        self.kids: dict[int, list[dict]] = {}
        self.base_cats: set[int] = set()
        self._base: dict[int, int] = {}
        self.splits: set[str] = {str(x) for x in (store.get_setting("split_segments") or [])}
        self.split_log: list[dict] = list(store.get_setting("split_log") or [])
        self.brand_ids: dict[str, str] = dict(store.get_setting("brand_ids") or {})
        self._brand_ids_saved = len(self.brand_ids)
        self.tq: dict[str, Segment] = {}               # gezielte Abfragen für Börsen-Werte
        self._saved_tq: dict = {}
        self.ticker_done: list[float] = []
        self.last_watch = 0.0
        self.last_split = 0.0
        self.last_boerse = 0.0
        self.watching_until = 0.0                      # Deals-Seite offen (Schwerpunkt neue Inserate)
        self.watch_roots: list[str] = []               # dort gewählter Bereich (z. B. „Herren › Kleidung“)
        self.round: dict = {}                          # Deal-Runde (Knopf „Neue Deals suchen“)
        # Markenpanel (Börse): feste Stichprobe je Marke
        self.panel_brands: list[dict] = list(store.get_setting("panel_brands") or [])
        self.panel_segs: dict[str, Segment] = {}
        self._saved_panel: dict = {}
        self.panel_done: list[float] = []
        self.last_panel_pick = 0.0
        self.id_learn: list[int] = []                  # Inserate, deren Seite die Marken-ID verrät
        self._id_rate: tuple[float, float] = (0.0, 0.0)
        self.max_id = 0                                # höchste gesehene Inserats-ID (≈ jetzt auf Vinted)
        self._panel_cache: tuple[float, list] | None = None
        self.boerse = Boerse(store, cats=self.categories,
                             offer=lambda: self.config.get("offer_discount", "auto"),
                             ratio=lambda: self.index.ratio_all if self.index.built else 0.85,
                             host=lambda: "www." + _host(self.config["domain"]),
                             ship=lambda: self.config["ship_in"],
                             floor=lambda: self.config.get("min_price") or 0)
        self.niche = NicheTracker(self)                # Kurs auf Abruf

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
            elif k in ("enabled", "hide_kids", "deal_focus"):
                v = v not in (False, 0, "0", "false", "False", "")
            elif k == "skip_segments":
                v = [str(x) for x in (v or [])]
            elif k == "offer_discount":
                v = "auto" if str(v).strip().lower() in ("auto", "", "none") else max(0, min(40, int(float(v))))
            elif k == "nische_share":
                v = max(0.0, min(0.5, float(v)))
            elif k == "ticker_share":
                v = max(0.0, min(0.4, float(v)))
            elif k == "watch_auto":
                v = max(0, min(100, int(v or 0)))
            elif k == "panel":
                v = v not in (False, 0, "0", "false", "False", "")
            elif k == "panel_size":
                v = max(0, min(500, int(v or 0)))
            elif k == "panel_share":
                v = max(0.0, min(0.5, float(v)))
            elif k == "panel_extra":
                if isinstance(v, str):
                    v = v.split(",")
                v = [x.strip() for x in (v or []) if str(x).strip()][:100]
            cfg[k] = v
        self.config = cfg
        self.store.set_setting("config", cfg)
        if "scan_rate" in changes:
            self.budget_now = float(cfg["scan_rate"])
        if "offer_discount" in changes:
            self.last_index = 0.0          # Bewertung mit dem neuen Abschlag gleich neu aufbauen
            self.last_boerse = 0.0
        if "watch_auto" in changes:
            self.last_watch = 0.0
        if {"panel", "panel_size", "panel_extra"} & set(changes):
            self.last_panel_pick = 0.0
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
            except BlockedError as e:                  # z. B. schon beim Laden der Kategorien
                self._err(e)
                self.blocked_hit()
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
        self.cats = cats
        self.catmap = {int(c["id"]): c for c in cats}
        self.kids = children_map(cats)
        self.base_cats = {s.cat for s in build_segments(cats)}
        self._base = {}
        segs = build_segments(cats, self.splits)
        saved = self.store.get_setting("segments") or {}
        for s in segs:
            if s.id in saved:
                s.load(saved[s.id])
        self._saved_tq = {k: v for k, v in saved.items() if k.startswith("t:")}
        self._saved_panel = {k: v for k, v in saved.items() if k.startswith("b:")}
        self.segments = {s.id: s for s in segs}
        roots = {s.base: s.root for s in segs}
        self.index.cat_root = roots

    def categories(self) -> list[dict]:
        """Die Kategorienliste (auch wenn der Scanner pausiert und noch keine Bereiche gebaut hat)."""
        if not self.cats:
            try:
                self.cats = self._categories(self.config["domain"]) if self._categories else []
            except Exception as e:           # z. B. offline: später erneut
                self._err(e)
        return self.cats

    def save_state(self) -> None:
        if self.segments:
            st = {k: s.state() for k, s in self.segments.items()}
            st.update(self._saved_tq)
            st.update({k: s.state() for k, s in self.tq.items()})
            st.update(self._saved_panel)
            st.update({k: s.state() for k, s in self.panel_segs.items()})
            self.store.set_setting("segments", st)
        if len(self.brand_ids) != self._brand_ids_saved:
            self.store.set_setting("brand_ids", self.brand_ids)
            self._brand_ids_saved = len(self.brand_ids)
        self.last_save = time.time()

    def base_of(self, cat) -> int:
        """Kategorie → Bereich, unter dem die Bewertung vergleicht. Aufgeteilte Bereiche bleiben für die
        Bewertung zusammen: so viele Vergleichsinserate wie vorher, auch mit älteren Daten."""
        try:
            cat = int(cat or 0)
        except (TypeError, ValueError):
            return 0
        b = self._base.get(cat)
        if b is None:
            b, c, hops = cat, self.catmap.get(cat), 0
            while c is not None and hops < 8:
                if int(c["id"]) in self.base_cats:
                    b = int(c["id"])
                    break
                p = c.get("parent")
                c = self.catmap.get(int(p)) if p is not None else None
                hops += 1
            self._base[cat] = b
        return b

    def cat_path(self, cat) -> str:
        try:
            return (self.catmap.get(int(cat or 0)) or {}).get("path", "")
        except (TypeError, ValueError):
            return ""

    def query_for(self, seg: Segment) -> SearchQuery:
        cfg = self.config
        if seg.query:
            q = seg.query
            extra: dict[str, list[str]] = {}
            if q.get("catalog"):
                extra["catalog[]"] = [str(c) for c in q["catalog"]]
            if q.get("brand"):
                extra["brand_ids[]"] = [str(q["brand"])]
            lo = max(float(cfg["min_price"] or 0), float(q.get("price_min") or 0)) or None
            hi = q.get("price_max") or cfg["max_price"] or None
            if q.get("panel"):
                lo = hi = None                 # Markenpanel: alle Preise, sonst wären die Kurse verzerrt
            return SearchQuery(text=q.get("text") or "", domain=cfg["domain"], price_from=lo, price_to=hi,
                               extra_params=extra)
        return SearchQuery(domain=cfg["domain"], price_from=cfg["min_price"] or None,
                           price_to=cfg["max_price"] or None, extra_params={"catalog[]": [seg.id]})

    # ---------- Feiner werden ----------
    def maybe_split(self, now: float | None = None) -> list[str]:
        """Belebte Bereiche in ihre Unterkategorien aufteilen (höchstens 4 auf einmal)."""
        now = now or time.time()
        skip = set(self.config.get("skip_segments") or [])
        cands = []
        for s in self.segments.values():
            if s.polls < SPLIT_MIN_POLLS or s.id in skip or s.depth >= MAX_DEPTH or s.rate < split_rate(s):
                continue
            kids = sub_segments(s, self.kids)
            if len(kids) >= 2:
                cands.append((s.rate / split_rate(s), s, kids))
        done = []
        segs = dict(self.segments)
        for _, s, kids in sorted(cands, key=lambda x: -x[0]):
            if len(segs) - 1 + len(kids) > MAX_SEGMENTS or len(done) >= 4:
                break
            for k in kids:
                if k.id in segs:
                    continue
                k.rate = max(0.3, s.rate / len(kids))
                k.vpi = s.vpi
                segs[k.id] = k
            del segs[s.id]
            self.splits.add(s.id)
            done.append(s.label)
            self.split_log.append({"ts": now, "label": s.label, "rate": round(s.rate, 1), "into": len(kids)})
        if done:
            self.segments = segs             # neues Dict: andere Threads lesen ungestört weiter
            self.split_log = self.split_log[-50:]
            self.store.set_setting("split_segments", sorted(self.splits))
            self.store.set_setting("split_log", self.split_log)
            self.save_state()
        return done

    # ---------- Gezielte Abfragen (Börse) ----------
    def ticker_segment(self, t: dict) -> Segment | None:
        """Abfrage für einen Börsen-Wert: Modellwörter in seinen Kategorien, Marke per Filter (falls die
        Marken-ID bekannt ist, sonst als Suchwort)."""
        cats: list[int] = []
        for c in t.get("cats") or []:
            try:
                c = int(c)
            except (TypeError, ValueError):
                continue
            if c in self.catmap and c not in cats:
                cats.append(c)
        cats = cats[:3]
        text = self.boerse.query_text(t)
        bid = self.brand_ids.get(t.get("brand_key") or "")
        if t.get("brand") and not bid:
            text = f"{t['brand']} {text}".strip()
        if not text and not (cats and bid):
            return None                      # wäre eine ganze Kategorie: macht der normale Scan schon
        cat = self.catmap.get(cats[0]) if cats else {"id": 0, "path": "Börse", "depth": 0}
        s = Segment(cat, base=self.base_of(cat["id"]))
        s.id = "t:" + t["id"]
        s.label = t.get("name") or t["id"]
        s.rate = 2.0
        s.query = {"text": text, "catalog": cats, "brand": bid, "ticker": t["id"],
                   "price_min": t.get("price_min"), "price_max": t.get("price_max")}
        return s

    def refresh_watch(self) -> None:
        try:
            wl = self.boerse.watch_list(auto=int(self.config.get("watch_auto", 25)))
        except Exception as e:
            self._err(e)
            return
        new: dict[str, Segment] = {}
        for t in wl:
            s = self.ticker_segment(t)
            if s is None:
                continue
            old = self.tq.get(s.id)
            if old is not None:
                old.query, old.label, old.cat, old.base, old.root = s.query, s.label, s.cat, s.base, s.root
                new[s.id] = old
            else:
                if s.id in self._saved_tq:
                    s.load(self._saved_tq[s.id])
                new[s.id] = s
        self.tq = new

    def _boerse_refresh(self) -> None:
        self.boerse.refresh()
        self.boerse.overview()               # gleich vorrechnen: Oberfläche und Merkliste sind dann schnell
        self.last_watch = 0.0

    # ---------- Markenpanel (Börse) ----------
    def panel_on(self) -> bool:
        return bool(self.config.get("panel", True)) and (int(self.config.get("panel_size") or 0) > 0
                                                         or bool(self.config.get("panel_extra")))

    def refresh_panel(self, now: float | None = None) -> None:
        """Panel-Marken auswählen (die häufigsten, dazu deine eigenen) und ihre Abfragen anlegen. Fehlt die
        Marken-ID, wird sie über die Seite eines Inserats der Marke gelernt (eine Anfrage je Marke)."""
        now = now or time.time()
        self.last_panel_pick = now
        if not self.panel_on():
            self.panel_segs = {}
            return
        counts = self.store.brand_counts(now - 7 * 86400)
        brands = P.choose_brands(counts, int(self.config.get("panel_size") or 0), self.panel_brands,
                                 list(self.config.get("panel_extra") or []))
        self.panel_brands = brands
        self.store.set_setting("panel_brands", brands)
        segs: dict[str, Segment] = {}
        learn: list[int] = []
        for b in brands:
            bid = self.brand_ids.get(b["key"])
            if not bid:
                learn += self.store.recent_of_brand(b["key"], 2)
                continue
            sid = "b:" + b["key"]
            seg = self.panel_segs.get(sid)
            if seg is None:
                seg = Segment({"id": 0, "path": "Markenpanel", "depth": 0}, base=0)
                seg.id, seg.rate = sid, 5.0
                if sid in self._saved_panel:
                    seg.load(self._saved_panel[sid])
            seg.label, seg.root = b["name"], "Markenpanel"
            seg.query = {"brand": bid, "panel": b["key"]}
            segs[sid] = seg
        self.panel_segs = segs
        self.id_learn = learn[:400]
        self._panel_cache = None

    def panel_interval(self, budget: float) -> float:
        """Sekunden zwischen zwei Abrufen derselben Marke: alle Panel-Marken im Takt des Panel-Anteils."""
        per_min = max(0.2, budget * float(self.config.get("panel_share", 0.15)))
        return max(P.MIN_INTERVAL, len(self.panel_segs) / per_min * 60)

    def id_rate(self) -> float:
        """Wie viele Inserats-IDs Vinted gerade pro Sekunde vergibt (letzte 2 Std., alle 10 Min. neu)."""
        rate, ts = self._id_rate
        if time.time() - ts > 600 or not rate:
            try:
                rate = self.boerse.id_clock().recent_rate()
            except Exception:
                rate = 150.0
            self._id_rate = (rate, time.time())
        return rate

    def poll_brand(self, seg: Segment) -> int:
        """Neueste Inserate einer Panel-Marke: Upload-Menge, Angebotspreise und Stichprobe für Verkäufe."""
        now = time.time()
        q = self.query_for(seg)
        _, prev = self.store.get_snapshot(seg.id)
        prev_set = set(prev)
        listings, _ = self.client.fetch_page(q, 1)
        now = time.time()
        rows = []
        for l in listings:
            if l.price <= 0 or l.currency not in ("", "EUR"):
                continue
            brand = "" if normalize(l.brand) == normalize(l.title) else l.brand
            rows.append({"id": l.id, "title": l.title, "brand": brand, "brand_key": brand_key(brand),
                         "seg": seg.id, "cat": 0, "size": l.size, "cond": l.condition, "price": l.price,
                         "fee": round(l.total_price - l.price, 2) if l.total_price else buyer_fee(l.price),
                         "image": l.image, "favs": l.favourites, "business": int(l.business_seller)})
        ids = [r["id"] for r in rows]
        if ids:
            self.max_id = max(self.max_id, max(ids))
        self.store.upsert(rows, now)
        if prev:
            self.store.mark_gone(disappeared(prev, ids), now)
        self.store.put_snapshot(seg.id, ids, now)
        id_rate = self.id_rate()
        top = self.max_id or (max(ids) if ids else 0)
        dt = now - seg.last_poll if seg.last_poll and prev else None
        new = [r for r in rows if r["id"] not in prev_set] if prev else list(rows)
        complete = bool(prev) and len(rows) - len(new) >= 3
        # frisch eingestellt: ID höchstens FRESH_H Stunden unter der neuesten bekannten (sonst hochgeschoben)
        age_h = {r["id"]: max(0.0, (top - r["id"]) / id_rate / 3600) for r in rows}
        fresh = [r for r in new if age_h[r["id"]] <= P.FRESH_H]
        if complete and dt:
            counted = [r["id"] for r in new if age_h[r["id"]] * 3600 <= dt + 600]
        else:
            counted = [r["id"] for r in fresh]
        rate = P.poll_rate(ids, counted, dt, id_rate, complete)
        self.store.put_panel_poll(seg.query.get("panel") or seg.id[2:], now, len(rows), len(new), len(fresh), rate,
                                  complete, [[r["price"], cond_group(r["cond"])] for r in fresh])
        # Stichprobe: gleich viele je Marke und Tag, so viele, wie das Tempo für Nachprüfungen hergibt
        checks_day = self.budget_now * self.config["check_share"] * 1440 * P.CHECK_PART
        polls_day = 86400 / self.panel_interval(self.budget_now)
        k = P.sample_count(checks_day, len(self.panel_segs), polls_day, len(fresh))
        if k:
            pick = random.sample(fresh, k)
            self.store.set_panel_sample([(r["id"], now + random.choice(P.SAMPLE_AGES_H) * 3600) for r in pick])
        if rate is not None:
            seg.rate = 0.7 * seg.rate + 0.3 * rate / 60 if seg.polls else rate / 60
        seg.polls += 1
        seg.items += len(new)
        seg.last_poll = now
        self.panel_done.append(now)
        self.panel_done = [t for t in self.panel_done if now - t < 300]
        return len(new)

    def panel_overview(self) -> dict:
        """Kennzahlen je Panel-Marke für die Börse (höchstens alle 5 Min. neu berechnet)."""
        now = time.time()
        if self._panel_cache and now - self._panel_cache[0] < 300:
            rows = self._panel_cache[1]
        else:
            since = now - 31 * 86400
            rows = P.stats(self.store.panel_polls(since), self.store.panel_checks(since), self.panel_brands, now,
                           self.index.ratio_all if self.index.built else 0.85,
                           self.config.get("offer_discount", "auto"), self.boerse.cond())
            self._panel_cache = (now, rows)
        missing = sum(1 for b in self.panel_brands if b["key"] not in self.brand_ids)
        # Takt und Stichprobe für das ganze Panel (auch Marken, deren ID noch gelernt wird)
        n = max(1, len(self.panel_brands))
        per_min = max(0.2, self.budget_now * float(self.config.get("panel_share", 0.15)))
        interval = max(P.MIN_INTERVAL, n / per_min * 60) if self.panel_brands else None
        checks_day = self.budget_now * self.config["check_share"] * 1440 * P.CHECK_PART
        return {"on": self.panel_on(), "brands": rows, "n_brands": len(self.panel_brands), "n_active": len(self.panel_segs),
                "missing_ids": missing, "interval_s": round(interval) if interval else None,
                "checks_brand_day": round(checks_day / n, 1), "picked": self.last_panel_pick or None,
                "generated": now}

    # ---------- Deals live ----------
    def watch(self, now: float | None = None, roots: list[str] | None = None) -> None:
        """Die Deals-Seite ist gerade offen (sichtbar): Tempo vor allem für neue Inserate – ist dort ein
        Bereich gewählt, vor allem in diesem Bereich."""
        self.watching_until = (now or time.time()) + WATCH_S
        self.watch_roots = [r for r in (roots or []) if r]

    def focus_roots(self, now: float) -> set[str]:
        return set(self.watch_roots) if self.focus(now) else set()

    def focus(self, now: float) -> bool:
        return bool(self.config.get("deal_focus", True)) and now < self.watching_until

    def deal_round(self, n: int = ROUND_SIZE, now: float | None = None, roots: list[str] | None = None) -> dict:
        """Sofort nach neuen Deals suchen: die Bereiche, in denen gerade am meisten Gewinn zu erwarten ist
        und bei denen Vinted schon Neues hat (letzter Abruf vor mindestens ~2 Min.), zuerst – innerhalb
        des Tempos, ohne die Schätzungen der Bereiche zu verfälschen."""
        now = now or time.time()
        if self.round.get("active"):
            return self.round_status(now)
        if self.block.get("since"):                      # gesperrt: keine Abfragen möglich
            return {"active": False, "total": 0, "blocked": True, **(self.block_info(now) or {})}
        skip = set(self.config.get("skip_segments") or [])
        only = {r for r in (roots or []) if r}             # auf der Deals-Seite gewählter Bereich
        cands = []
        for s in list(self.segments.values()) + list(self.tq.values()):
            if s.id in skip or (only and s.root not in only):
                continue
            dt = now - s.last_poll if s.last_poll else 3600.0
            if dt < REFRESH * 0.9:
                continue                                  # dort hat Vinted noch nichts Neues
            cands.append((min(PER_PAGE, s.rate * dt / 60) * max(s.vpi, 0.0), s.id))
        ids = [sid for _, sid in sorted(cands, key=lambda x: -x[0])[:max(1, int(n))]]
        self.round = {"active": bool(ids), "started": now, "ids": ids, "sent": [], "done": 0, "new": 0,
                      "total": len(ids), "ended": None if ids else now, "roots": sorted(only)}
        self._wake.set()
        return self.round_status(now)

    def round_status(self, now: float | None = None) -> dict:
        r = self.round
        if not r:
            return {"active": False}
        now = now or time.time()
        if r.get("active") and now - r["started"] > ROUND_MAX_S + 30:   # Scanner steht: nicht ewig „läuft“
            r["active"], r["ended"] = False, now
        return {k: r.get(k) for k in ("active", "started", "ended", "total", "done", "new", "roots")}

    def _round_poll(self, seg: Segment, r: dict) -> None:
        n = 0
        try:
            n = self.poll_segment(seg)
        finally:                                          # zählt für die Runde, die die Abfrage gestartet hat
            r["done"] = r.get("done", 0) + 1
            r["new"] = r.get("new", 0) + (n or 0)

    def _round_step(self, now: float, rate: float, budget: float) -> bool:
        """Läuft eine Deal-Runde? Dann ihre Abfragen zuerst (True: in diesem Durchlauf nichts anderes)."""
        r = self.round
        if not r.get("active"):
            return False
        pending = [i for i in r["ids"] if i not in r["sent"]]
        running = any(("seg:" + i) in self.inflight for i in r["ids"])
        if (not pending and not running) or now - r["started"] > ROUND_MAX_S:
            r["active"], r["ended"] = False, now
            return False
        for sid in pending:
            if rate >= budget:
                break
            seg = self.segments.get(sid) or self.tq.get(sid)
            if seg is None:
                r["sent"].append(sid)
                r["done"] += 1
                continue
            if ("seg:" + sid) in self.inflight:          # wird gerade ohnehin abgefragt
                r["sent"].append(sid)
                r["done"] += 1
                continue
            if self._submit("seg:" + sid, self._round_poll, seg, r):
                r["sent"].append(sid)
                rate += 1
        self.status["phase"] = "sucht neue Deals"
        return True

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

    # ---------- Sperre durch Vinted ----------
    def is_blocked(self) -> bool:
        return bool(self.block.get("since"))

    def blocked_hit(self) -> None:
        """Vinted zeigt eine Browser-Prüfung statt der Seite: alle Abrufe anhalten, später einzeln testen."""
        now = time.time()
        b = self.block
        if b.get("since") and not b.get("probing") and now < b.get("next", 0):
            return            # gleichzeitig laufende Abrufe derselben Runde zählen nicht noch einmal
        first = not b.get("since")
        level = 0 if first else int(b.get("level", 0)) + 1
        wait = BLOCK_WAITS[min(level, len(BLOCK_WAITS) - 1)]
        self.block = {"since": b.get("since") or now, "next": now + wait, "level": level,
                      "tries": int(b.get("tries", 0)) + (0 if first else 1), "last_try": now,
                      "notified": bool(b.get("notified"))}
        self.pause_until = max(self.pause_until, now + wait)
        self.round = {**self.round, "active": False, "ended": now} if self.round.get("active") else self.round
        if level >= 1 and not self.block["notified"]:
            # erst melden, wenn auch der erste Versuch nach der Pause scheitert (kein Fehlalarm)
            self.block["notified"] = True
            self.notify("Vinted Snipe: Scanner blockiert",
                        "Vinted lässt den Scanner nicht mehr auf die Seiten (Browser-Prüfung). Er pausiert und "
                        "versucht es einzeln wieder.")
        self.store.set_setting("block", self.block)
        print(f"Vinted blockiert die Abrufe (Stufe {level + 1}) – nächster Versuch in {wait // 60} Min.",
              flush=True)

    def unblocked(self) -> None:
        """Ein Abruf ging wieder durch: Sperre vorbei, vorsichtig wieder anlaufen."""
        b = self.block
        if not b.get("since"):
            return
        now = time.time()
        hours = (now - b["since"]) / 3600
        self.block = {}
        self.store.set_setting("block", {})
        self.store.set_setting("last_block", {"since": b["since"], "until": now})
        self.pause_until, self.backoff = 0.0, 0.0
        self.ceiling = max(8.0, float(self.config["scan_rate"]) * RESUME_SHARE)
        self.ceiling_until = now + RESUME_S
        self.budget_now = min(self.budget_now, self.ceiling)
        if b.get("notified"):
            self.notify("Vinted Snipe: Scanner läuft wieder",
                        f"Vinted lässt die Abrufe wieder zu (nach {hours:.1f} Std.). Der Scanner läuft "
                        "6 Std. mit halbem Tempo an.")
        print(f"Vinted lässt die Abrufe wieder zu (Sperre dauerte {hours:.1f} Std.)", flush=True)

    def _probe(self) -> None:
        """Einzelner Testabruf während einer Sperre: eine Katalogseite."""
        try:
            self.client.fetch_page(SearchQuery(order="newest_first", domain=self.config["domain"]), 1)
        except BlockedError as e:
            self._err(e)
            self.blocked_hit()
            return
        except VintedError as e:                       # z. B. Netz weg: bald noch einmal, Stufe bleibt
            self._err(e)
            self.block["probing"] = False
            self.block["next"] = time.time() + 300
            self.store.set_setting("block", {k: v for k, v in self.block.items() if k != "probing"})
            return
        self.unblocked()

    def block_info(self, now: float | None = None) -> dict | None:
        b = self.block
        if not b.get("since"):
            return None
        now = now or time.time()
        return {"since": b["since"], "next_in": max(0, round(b.get("next", now) - now)),
                "tries": int(b.get("tries", 0)), "probing": bool(b.get("probing"))}

    def _submit(self, key: str, fn, *args, local: bool = False) -> bool:
        """Auftrag im Hintergrund starten. Höchstens 3 Vinted-Abrufe gleichzeitig; reine Rechenaufträge
        (local=True) zählen nicht mit, damit sie nicht hinter den Abrufen verhungern."""
        with self._inflight_lock:
            busy = sum(1 for k in self.inflight if not k.startswith("local:"))
            if key in self.inflight or (not local and busy >= 3):
                return False
            self.inflight.add(key)

        def run():
            try:
                fn(*args)
            except BlockedError as e:
                self._err(e)
                self.blocked_hit()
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
        if self.block.get("since"):
            b = self.block
            if b.get("probing"):
                self.status["phase"] = "prüft mit einem einzelnen Abruf, ob Vinted wieder abrufen lässt"
                return
            if now < b.get("next", 0):
                self.status["phase"] = (f"Vinted blockiert – nächster Versuch in {max(1, round((b['next'] - now) / 60))} Min.")
                return
            with self._inflight_lock:                  # erst, wenn nichts anderes mehr läuft
                busy = any(not k.startswith("local:") for k in self.inflight)
            if not busy:
                b["probing"] = True
                if not self._submit("probe", self._probe):
                    b["probing"] = False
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
        # 0. Deal-Runde (Knopf „Neue Deals suchen“): ihre Abfragen vor allem anderen
        if self._round_step(now, rate, budget):
            return
        # Deals-Seite offen: weniger Nachprüfungen, tiefe und gezielte Abfragen, mehr neue Inserate
        fc = FOCUS if self.focus(now) else {"check": 1.0, "deep": 1.0, "ticker": 1.0}
        # 1. Nachprüfungen (Verkäufe erkennen, Top-Deals bestätigen) – ihr Anteil am Tempo
        recent_checks = sum(1 for t in self.checks_done if now - t < 60)
        backlog = bool(self.verify) or bool(self.id_learn) or self.store.has_due(now) or (
            bool(self.niche.niches) and self.niche.has_due())
        if recent_checks < budget * cfg["check_share"] * fc["check"] and rate < budget and backlog:
            self._submit("check", self.check_some)
        # 1b. Kurs auf Abruf: Nischen vollständig durchlaufen (vom Nutzer angelegt, daher vor dem Übrigen)
        rate += self.niche.tick(now, rate, budget, fc["ticker"])
        # 2. Tiefe Abrufe: Inserate länger beobachten, damit auch spätere Verkäufe auffallen
        recent_deep = sum(1 for t in self.deep_done if now - t < 60)
        skip = set(cfg.get("skip_segments") or [])
        if recent_deep < budget * cfg.get("deep_share", 0.15) * fc["deep"] and rate < budget:
            due = [(s.deep_priority(now), s) for s in self.segments.values() if s.id not in skip and s.last_poll]
            due = [x for x in due if x[0] > 0]
            if due:
                seg = max(due, key=lambda x: x[0])[1]
                if self._submit("deep:" + seg.id, self.deep_sweep, seg):
                    rate += DEEP_PAGES
        # 3. Gezielte Abfragen der wichtigsten Börsen-Werte (mehr Daten und Verkäufe je Produkt)
        if now - self.last_watch > 600 and self.boerse.status.get("refreshed"):
            self.last_watch = now
            self.refresh_watch()
        recent_t = sum(1 for t in self.ticker_done if now - t < 60)
        if self.tq and recent_t < budget * cfg.get("ticker_share", 0.12) * fc["ticker"] and rate < budget:
            tot = sum(q.polls for q in self.tq.values())
            gain, q = max(((q.expected_gain(now, tot), q) for q in self.tq.values()), key=lambda x: x[0])
            if gain >= 0 and self._submit("seg:" + q.id, self.poll_segment, q):
                rate += 1
        # 3b. Markenpanel (Börse): neueste Inserate jeder Panel-Marke im festen Takt
        if self.panel_on():
            missing = any(b["key"] not in self.brand_ids for b in self.panel_brands)
            if now - self.last_panel_pick > P.PICK_EVERY or (missing and not self.id_learn
                                                              and now - self.last_panel_pick > 600):
                # erst als erledigt merken, wenn der Auftrag angenommen wurde (sonst 6 Std. kein Panel)
                if self._submit("local:panel_pick", self.refresh_panel, now, local=True):
                    self.last_panel_pick = now
            recent_p = sum(1 for t in self.panel_done if now - t < 60)
            share = float(cfg.get("panel_share", 0.15)) * fc["ticker"]
            if self.panel_segs and recent_p < budget * share and rate < budget:
                every = self.panel_interval(budget)
                due = [(now - s.last_poll) / every if s.last_poll else 9.0 for s in self.panel_segs.values()]
                best = max(range(len(due)), key=lambda i: due[i])
                if due[best] >= 1.0:
                    seg = list(self.panel_segs.values())[best]
                    if self._submit("seg:" + seg.id, self.poll_brand, seg):
                        rate += 1
        elif self.panel_segs:
            self.panel_segs = {}
        # 4. Bereiche nach erwartetem Nutzen
        total = sum(s.polls for s in self.segments.values())
        # Deals-Seite mit gewähltem Bereich offen: dessen Bereiche zuerst (sobald Vinted dort Neues hat),
        # das übrige Tempo wie sonst
        mine = self.focus_roots(now)
        keep = self.niche.reserve(now, budget, fc["ticker"])      # Anteil der Nischen freihalten
        cands = sorted(((s.expected_gain(now, total), s) for s in self.segments.values() if s.id not in skip),
                       key=lambda x: (not (mine and x[1].root in mine and x[0] >= 0), -x[0]))
        for gain, seg in cands:
            if gain < 0 or rate >= budget - keep:
                break
            if self._submit("seg:" + seg.id, self.poll_segment, seg):
                rate += 1 + (1 if seg.saturated >= 2 else 0)
        # 5. Pflege
        if now - self.last_split > 300:
            self.last_split = now
            self.maybe_split(now)
        if now - self.last_boerse > BOERSE_EVERY:
            if self._submit("boerse", self._boerse_refresh):
                self.last_boerse = now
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
        if cur:
            self.max_id = max(self.max_id, max(cur))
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
                a = assess({**d, "cat": self.base_of(d["cat"])}, idx, self.config["ship_in"])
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
        if seg.query:
            self.ticker_done.append(now)
            self.ticker_done = [t for t in self.ticker_done if now - t < 300]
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
        part = 0.25 if self.panel_on() else 0.5     # sonst die Hälfte für Stichproben, mit Panel ein Viertel
        checks_per_hour = self.budget_now * self.config["check_share"] * 60 * part
        return max(0.01, min(0.5, checks_per_hour / per_hour))

    # ---------- Nachprüfen ----------
    def check_mix(self) -> dict[str, float]:
        """Anteile der Nachprüfungen je Art (nach den Nischen). Feste Anteile statt strikter Reihenfolge:
        Sonst verdrängt ein Rückstand (z. B. nach einer Pause) alles andere – vor allem die
        Zufallsstichprobe, aus der die ehrliche Verkaufsquote kommt."""
        if self.panel_on():
            return {"panel": P.CHECK_PART, "weg": 0.35, "probe": 0.15}
        return {"weg": 0.7, "probe": 0.3}

    def _next_due(self, now: float) -> list[dict]:
        """Nächste fällige Nachprüfung, reihum nach den Anteilen aus ``check_mix`` (Defizit-Verfahren).
        Arten ohne fällige Prüfung werden übersprungen, ihr Anteil geht an die übrigen."""
        mix = self.check_mix()
        for k, w in mix.items():
            self.check_credit[k] = self.check_credit.get(k, 0.0) + w
        for k in sorted(mix, key=lambda k: -self.check_credit[k]):
            due = self.store.due_checks(now, limit=1, kind=k)
            if due:
                self.check_credit[k] -= 1.0
                break
        else:
            due = []
        for k in mix:      # ungenutztes Guthaben nicht ansammeln (sonst Schübe nach leeren Phasen)
            self.check_credit[k] = max(-1.0, min(1.0, self.check_credit[k]))
        return due

    def check_some(self) -> None:
        now = time.time()
        item, reason = None, "vorab"
        # Prüfung vor dem Anzeigen höchstens für 4 von 10 Nachprüfungen (die Deals-Seite lädt alle 30 s neu
        # und würde sonst alle Nachprüfungen für sich beanspruchen)
        vorab_ok = sum(1 for k in self.recent_check_kinds if k == "vorab") < 4
        while self.verify and vorab_ok:
            cand = self.store.get(self.verify.pop(0))
            if cand and cand["status"] == "aktiv" and (not cand["checked_at"] or now - cand["checked_at"] > 900):
                item = cand
                break
        while item is None and self.id_learn:          # Marken-ID für das Markenpanel
            cand = self.store.get(self.id_learn.pop(0))
            if cand and cand["status"] == "aktiv" and cand["brand_key"] not in self.brand_ids:
                item, reason = cand, "marke"
        if item is None:
            due = self.store.due_checks(now, limit=1, kind="nische")
            if not due:
                due = self._next_due(now)
            if not due:
                return
            item = due[0]
            panel_due = item.get("panel") == 2 or (item.get("panel") and item.get("check_due")
                                                   and item["check_due"] <= now + 60)
            reason = ("nische" if item.get("_niche") else "weg" if item["status"] == "weg" and not panel_due else "erneut" if item["status"] == "unklar"
                      else "panel" if panel_due else "erneut" if item["checked_at"]
                      else "deal" if (item["profit"] or 0) >= 10 else "stichprobe")
        self.recent_check_kinds = (self.recent_check_kinds + [reason])[-10:]
        url = f"https://www.{_host(self.config['domain'])}/items/{item['id']}"
        d = self.client.fetch_item(url)
        if d is not None and getattr(d, "brand_id", "") and item.get("brand_key") \
                and item["brand_key"] not in self.brand_ids:
            self.brand_ids[item["brand_key"]] = str(d.brand_id)     # für gezielte Abfragen per Markenfilter
        fast = item["status"] == "weg" and item.get("gone_at") and item["gone_at"] - item["first_seen"] < 6 * 3600
        t = time.time()
        status = self.store.record_check(item, d, t, fast=bool(fast), reason=reason)
        due = item.get("check_due")
        if reason == "panel":
            # „unklar“ (Kauf läuft vermutlich): die Nachprüfung zählt erst, wenn der Ausgang feststeht
            self.store.set_panel_flag(item["id"], 2 if status == "unklar" else 1)
        elif item.get("panel") and due and due > t:
            # Panel-Stichprobe vor ihrem Termin geprüft (z. B. weil sie aus der Liste verschwand)
            if status in ("verkauft", "entfernt"):     # bleibt so: Ausgang gilt auch zum geplanten Alter
                self.store.add_panel_outcome(item, due, d.price or item["price"] if d else item["price"],
                                             1 if status == "verkauft" else -1)
            else:                                       # noch offen: Termin bleibt
                self.store.set_panel_sample([(item["id"], due)])
        self.checks_done.append(time.time())
        self.checks_done = [t for t in self.checks_done if now - t < 300]

    # ---------- Bewertung ----------
    def rebuild_index(self) -> None:
        now = time.time()
        idx = MarketIndex(dict(self.index.cat_root))
        sales = [x for x in self.store.sales_since(now - 90 * 86400) if x.get("cat")]
        offer = self.config.get("offer_discount", "auto")
        base = self.base_of
        for s in sales:
            # gespeichert ist der zuletzt angezeigte Preis; bezahlt wird oft weniger (Preisvorschläge)
            s["price"] = paid_price(s["price"], offer)
            s["cat"] = base(s["cat"])
        asks = [(r[0], r[1], base(r[2])) + tuple(r)[3:] for r in self.store.asks(now - 14 * 86400)]
        checks = [(r[0], base(r[1])) + tuple(r)[2:] for r in self.store.checks_since(now - 90 * 86400)]
        idx.build(asks, sales, checks, now)
        with self._index_lock:
            self.index = idx
        self.last_rescore = 0.0           # gleich alles neu bewerten

    def rescore(self) -> None:
        now = time.time()
        idx = self.index
        rows = self.store.to_rescore(now - 48 * 3600, idx.built, limit=4000)
        scores = []
        for r in rows:
            a = assess({**r, "cat": self.base_of(r["cat"])}, idx, self.config["ship_in"])
            scores.append((a["value"], a["profit"], a["score"], _json(a["basis"]), now, r["id"]))
        self.store.set_scores(scores)

    def prune(self) -> None:
        now = time.time()
        self.store.prune(now, self.config["keep_days"])
        self.store.expire_checks(now)

    # ---------- Für die Oberfläche ----------
    def _deal_dicts(self, rows: list[dict], f: dict, now: float, seen: set) -> list[dict]:
        """Gespeicherte Inserate nach den Filtern der Deals-Seite sieben und für die Anzeige aufbereiten."""
        cfg = self.config
        roots = set(f.get("roots") or [])
        out = []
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
            if f.get("auto_profit") and (r["profit"] or 0) < 10 and roi < AUTO_MIN_ROI:
                continue
            if f.get("min_conf") and (basis.get("conf") or 0) < float(f["min_conf"]):
                continue
            if f.get("hide_risky", True) and any(x in (basis.get("flags") or []) for x in
                                                ("Fälschungsrisiko", "defekt/Fake-Hinweis im Titel",
                                                 "auffällig billig")):
                continue
            seg = self.segments.get(r["seg"]) or self.tq.get(r["seg"])
            path = self.cat_path(r["cat"])
            root = seg.root if seg else " › ".join(path.split(" › ")[:2])
            if roots and root not in roots:
                continue
            d = {**r, "basis": basis, "buy": round(buy, 2), "roi": round(roi, 3),
                 "url": f"https://www.{_host(cfg['domain'])}/items/{r['id']}",
                 "age_min": round((now - r["first_seen"]) / 60, 1), "segment": seg.label if seg else path}
            if cfg["hide_kids"] and is_kids(d):
                continue
            if is_junk(d):
                continue
            out.append(d)
        return out

    def deals(self, f: dict, limit: int = 120) -> dict:
        """Deals für die Oberfläche.

        new_min > 0: zusätzlich „fresh“ – die neuesten Deals der letzten new_min Minuten (höchstens
        new_limit, neueste zuerst). Sie fehlen dann in „items“, damit nichts doppelt steht. n_fresh zählt
        alle im Zeitraum, n_since die seit dem Zeitpunkt since (z. B. dem Start einer Deal-Runde)."""
        now = time.time()
        max_age_h = float(f.get("max_age_h") or 24)
        # „auto“: ab 10 € Gewinn oder ab 5 €, wenn das mindestens 30 % Rendite sind (günstige Bereiche)
        auto = str(f.get("min_profit") or "").strip().lower() == "auto"
        if auto:
            f = {**f, "auto_profit": True}
        min_profit = AUTO_MIN_PROFIT if auto else float(f.get("min_profit") or 0)
        new_min = min(180.0, max(0.0, float(f.get("new_min") or 0)))
        new_limit = max(0, int(f.get("new_limit") or 12))
        since = float(f.get("since") or 0)
        fresh, n_fresh, n_since, seen = [], 0, 0, set()
        if new_min:
            rows = self.store.top(now - new_min * 60, limit=3000, min_profit=min_profit)
            every = sorted(self._deal_dicts(rows, f, now, set()), key=lambda d: -d["first_seen"])
            n_fresh = len(every)
            n_since = sum(1 for d in every if since and d["first_seen"] >= since)
            fresh = every[:new_limit]
            seen = {(normalize(d["title"]), d["price"], d["brand_key"]) for d in fresh}
        shown = {d["id"] for d in fresh}
        rows = [r for r in self.store.top(now - max_age_h * 3600, limit=1500, min_profit=min_profit)
                if r["id"] not in shown]
        out = self._deal_dicts(rows, f, now, seen)
        sort = f.get("sort") or "score"
        key = {"score": lambda d: -(d["score"] or 0), "profit": lambda d: -(d["profit"] or 0),
               "roi": lambda d: -d["roi"], "new": lambda d: d["age_min"]}.get(sort, lambda d: -(d["score"] or 0))
        out.sort(key=key)
        out = out[:limit]
        # die obersten vor dem Anzeigen auf "noch zu haben" prüfen lassen
        # (Inserate ohne Bild zuerst: die Prüfung holt das Foto von der Inseratsseite)
        top = [d for d in fresh + out[:40] if not d["checked_at"] or now - d["checked_at"] > 900]
        self.verify = [d["id"] for d in sorted(top, key=lambda d: bool(d["image"]))][:12]
        return {"items": out, "fresh": fresh, "n_fresh": n_fresh, "n_since": n_since, "new_min": new_min,
                "now": now, "index_ready": bool(self.index.built), "n_asks": self.index.n_asks,
                "n_sales": self.index.n_sales, "accuracy": self.index.accuracy}

    def pulse(self) -> dict:
        now = time.time()
        c = self.store.counts(now)
        err = self.status.get("last_error") if now - (self.status.get("last_error_ts") or 0) < 180 else None
        return {"phase": self.status.get("phase"), "rate": self.status.get("rate", 0),
                "budget": round(self.budget_now), "budget_cfg": self.config["scan_rate"],
                "paused_for": max(0, round(self.pause_until - now)), "running": self.running(),
                "segments": len(self.segments), "targeted": len(self.tq),
                "checks_min": sum(1 for t in self.checks_done if now - t < 60),
                "new_hour": self.store.query("SELECT COUNT(*) FROM items WHERE first_seen >= ?", now - 3600)[0][0],
                "last_error": err, "blocked": self.block_info(now),
                "last_block": self.store.get_setting("last_block"), "focus": self.focus(now), "focus_roots": sorted(self.focus_roots(now)), "round": self.round_status(now),
                "login": self.client.login_active(), "db_mb": self.store.size_mb(),
                "panel": {"on": self.panel_on(), "brands": len(self.panel_segs),
                          "polls_min": sum(1 for t in self.panel_done if now - t < 60)}, **c}

    def segment_table(self) -> list[dict]:
        now = time.time()
        skip = set(self.config.get("skip_segments") or [])
        out = []
        for s in list(self.segments.values()) + list(self.tq.values()):
            out.append({"id": s.id, "label": s.label, "root": s.root, "polls": s.polls, "items": s.items,
                        "rate": round(s.rate, 1), "vpi": round(s.vpi, 3), "best": round(s.best, 2),
                        "last": s.last_poll or None, "ago": round(now - s.last_poll) if s.last_poll else None,
                        "skipped": s.id in skip, "kind": "wert" if s.query else "bereich",
                        "sub": s.base != s.cat and not s.query, "query": (s.query or {}).get("text")})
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
