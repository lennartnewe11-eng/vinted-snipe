"""Lückenfüller: passende Suchen, die das Radar zwischen deinen eigenen Suchen scannt.

Vinted erneuert jede Suche nur etwa alle 2 Minuten. Dazwischen hat das Radar Zeit übrig. Die nutzt
es für Suchen, die zu deinen passen, aber Inserate finden, die deine eigenen Suchen nicht sehen:

* **Übersetzungen** – „Ralph Lauren pullover“ → „Ralph Lauren pull“, „… maglione“ (vinted.de zeigt
  Inserate aus ganz Europa, die Titel sind oft französisch, italienisch, niederländisch).
* **Ähnliche Marken** – zu Ralph Lauren z. B. Tommy Hilfiger, Lacoste, Gant; dazu Marken, die du
  angeklickt oder gemerkt hast oder die Vinted dir empfiehlt.
* **Breiter** – „Carhartt jacke“ → alle neuen Carhartt-Inserate.

Welche Lückenfüller etwas bringen, lernt das Radar selbst: Jede Suche bekommt eine Quote
„gute Inserate pro Abruf“ (Deal, schnell verkauft, angeklickt, gemerkt). Gute werden öfter
gescannt, schwache seltener – neue bekommen trotzdem eine Chance (Upper Confidence Bound).
"""

from __future__ import annotations

import math
import time
from collections import Counter
from dataclasses import dataclass, field

from .analysis import normalize
from .feed import SourceQuery, expand_spec
from .profile import Profile, _brand_key
from .words import SYNONYMS, has_word, variants

# Marken mit ähnlichem Stil/Publikum (Startwissen; was der Nutzer mag, kommt aus dem Profil dazu)
BRAND_CLUSTERS: list[list[str]] = [
    ["Ralph Lauren", "Tommy Hilfiger", "Lacoste", "Gant", "Hackett", "Polo Ralph Lauren"],
    ["Carhartt", "Dickies", "Stüssy", "Patagonia", "The North Face", "Carhartt WIP"],
    ["Nike", "Adidas", "New Balance", "Jordan", "Puma", "Asics"],
    ["Levi's", "Lee", "Wrangler", "Diesel", "Pepe Jeans"],
    ["Zara", "Mango", "H&M", "COS", "& Other Stories", "Massimo Dutti"],
    ["Stone Island", "C.P. Company", "Moncler", "Canada Goose"],
    ["Arc'teryx", "Salomon", "The North Face", "Patagonia", "Mammut"],
    ["Prada", "Gucci", "Louis Vuitton", "Dior", "Saint Laurent", "Miu Miu"],
    ["Burberry", "Barbour", "Belstaff"],
    ["Dr. Martens", "Timberland", "UGG", "Birkenstock"],
    ["Fred Perry", "Ben Sherman", "Lyle & Scott"],
    ["Champion", "Fila", "Ellesse", "Kappa", "Umbro"],
    ["Hugo Boss", "Boss", "Calvin Klein", "Armani"],
    ["Acne Studios", "Ganni", "Sézane", "Arket"],
]
_CLUSTER_OF: dict[str, list[str]] = {}
for _c in BRAND_CLUSTERS:
    for _b in _c:
        _CLUSTER_OF.setdefault(_brand_key(_b), [])
        _CLUSTER_OF[_brand_key(_b)] += [x for x in _c if _brand_key(x) != _brand_key(_b)]

MIN_GAP = 100.0          # Sekunden: eine Suche öfter abzufragen bringt nichts (Vinted erneuert ~alle 2 Min.)
MAX_FILLERS = 40
WINDOW = 24 * 3600       # Ertrag der letzten 24 Std. zählt


@dataclass
class Filler:
    sq: SourceQuery
    kind: str            # uebersetzung | marke | geschmack | breiter
    reason: str          # für die Anzeige: warum diese Suche passt


@dataclass
class Stats:
    polls: list[float] = field(default_factory=list)     # Zeitpunkte der Abrufe (letzte 24 Std.)
    new: int = 0          # neu gefundene Inserate (24 Std.)
    good: float = 0.0     # davon gute (siehe credit)
    last: float = 0.0

    def trim(self, now: float):
        self.polls = [t for t in self.polls if now - t < WINDOW]


def _spec_without(spec: dict, **changes) -> dict:
    out = {k: v for k, v in spec.items() if k != "name"}
    out.update(changes)
    return out


def _word_freq(titles: list[str]) -> Counter:
    c: Counter = Counter()
    for t in titles:
        for w in set(normalize(t).replace("-", " ").split()):
            c[w] += 1
    return c


def candidates(own: list[SourceQuery], prof: Profile, titles: list[str], domain: str,
               blocked: set[str]) -> list[Filler]:
    """Passende Suchen zu deinen eigenen – nur solche, die neue Inserate erreichen können."""
    own_keys = {s.key for s in own}
    # Was deine Suchen schon komplett abdecken: Marken-Suchen ohne Begriff und ohne Kategorie
    whole_brands = {_brand_key(s.brand) for s in own if s.brand and not s.term
                    and not (s.spec or {}).get("categories")}
    own_brands = {_brand_key(s.brand) for s in own if s.brand}
    freq = _word_freq(titles)
    out: list[Filler] = []
    seen: set[str] = set()

    def add(spec: dict, kind: str, reason: str):
        for sq in expand_spec(spec, "passend")[:1]:
            if sq.key in own_keys or sq.key in seen or sq.key in blocked:
                continue
            if sq.brand and _brand_key(sq.brand) in whole_brands:
                continue              # Teilmenge einer Marken-Suche: bringt nichts Neues
            seen.add(sq.key)
            out.append(Filler(sq, kind, reason))

    for s in own:
        spec = s.spec or {}
        # 1. Übersetzungen des Suchbegriffs (die auf Vinted häufigsten zuerst)
        if s.term:
            words = normalize(s.term).split()
            for i, w in enumerate(words):
                vs = sorted(variants(w), key=lambda v: -freq.get(v, 0))
                for v in [v for v in vs if not has_word(normalize(s.term), v)][:3]:
                    term = " ".join(words[:i] + [v] + words[i + 1:])
                    add(_spec_without(spec, brands=[s.brand] if s.brand else [], terms=[term]),
                        "uebersetzung", f"„{term}“ statt „{s.term}“ – gleiche Sache, andere Sprache")
        # 2. ähnliche Marken mit demselben Begriff / derselben Kategorie – nur bei allgemeinen
        #    Begriffen ("pullover"), nicht bei Modellnamen ("dunk" gibt es nur bei Nike)
        generic = not s.term or all(w in SYNONYMS for w in normalize(s.term).split())
        if s.brand and generic and (s.term or spec.get("categories")):
            for b in _CLUSTER_OF.get(_brand_key(s.brand), [])[:4]:
                if _brand_key(b) in own_brands:
                    continue
                add(_spec_without(spec, brands=[b], terms=[s.term] if s.term else []),
                    "marke", f"ähnliche Marke wie {s.brand}")
        # 3. breiter: Marke ohne Begriff
        if s.brand and s.term:
            add(_spec_without(spec, brands=[s.brand], terms=[]), "breiter",
                f"alle neuen {s.brand}-Inserate, nicht nur „{s.term}“")

    # 4. Geschmack: Marken, die du anklickst/merkst oder die Vinted dir empfiehlt
    terms = [t for s in own for t in ([s.term] if s.term else [])]
    common_term = Counter(terms).most_common(1)[0][0] if terms else ""
    brands = sorted(((w, k) for k, w in prof.brands.items() if w > 0.15), reverse=True)
    for w, k in brands[:6]:
        if k in own_brands:
            continue
        name = prof.brand_names.get(k, k)
        add({"brands": [name], "terms": [common_term] if common_term else [], "domain": domain},
            "geschmack", f"{name} gefällt dir (Klicks, Gemerkt, Vinted-Empfehlungen)")
    return out[:MAX_FILLERS]


class Explorer:
    """Wählt den nächsten Lückenfüller und merkt sich, was jeder bringt."""

    def __init__(self, state: dict | None = None):
        self.fillers: dict[str, Filler] = {}
        self.stats: dict[str, Stats] = {}
        for k, v in (state or {}).items():
            self.stats[k] = Stats(polls=list(v.get("polls", [])), new=v.get("new", 0),
                                  good=v.get("good", 0.0), last=v.get("last", 0.0))

    def set_candidates(self, fillers: list[Filler]) -> None:
        self.fillers = {f.sq.key: f for f in fillers}

    def value(self, key: str, now: float) -> float:
        st = self.stats.get(key)
        total = sum(len(s.polls) for s in self.stats.values()) + 1
        n = len(st.polls) if st else 0
        if n == 0:
            return 10.0                                # noch nie probiert: zuerst
        rate = (st.good + 0.5) / (n + 2)               # gute Inserate pro Abruf (vorsichtig geschätzt)
        return rate + 0.35 * math.sqrt(math.log(total) / n)

    def next(self, now: float, busy: set[str]) -> Filler | None:
        best, best_v = None, -1.0
        for k, f in self.fillers.items():
            st = self.stats.get(k)
            if k in busy or (st and now - st.last < MIN_GAP):
                continue
            v = self.value(k, now)
            if v > best_v:
                best, best_v = f, v
        return best

    def polled(self, key: str, new_count: int, now: float) -> None:
        st = self.stats.setdefault(key, Stats())
        st.trim(now)
        st.polls.append(now)
        st.last = now
        st.new += new_count

    def set_good(self, credit: dict[str, float], new_counts: dict[str, int]) -> None:
        """Ertrag neu berechnen (aus den Inseraten der letzten 24 Std.)."""
        for k, st in self.stats.items():
            st.good = credit.get(k, 0.0)
            st.new = new_counts.get(k, 0)

    def summary(self, now: float) -> list[dict]:
        out = []
        for k, f in self.fillers.items():
            st = self.stats.get(k) or Stats()
            st.trim(now)
            n = len(st.polls)
            out.append({"key": k, "label": f.sq.label, "kind": f.kind, "reason": f.reason,
                        "polls": n, "new": st.new, "good": round(st.good, 1),
                        "rate": round(st.good / n, 2) if n else None,
                        "last": st.last or None})
        out.sort(key=lambda d: -(d["rate"] if d["rate"] is not None else 9))
        return out

    def state(self, now: float) -> dict:
        for st in self.stats.values():
            st.trim(now)
        return {k: {"polls": st.polls[-200:], "new": st.new, "good": st.good, "last": st.last}
                for k, st in self.stats.items() if st.polls}
