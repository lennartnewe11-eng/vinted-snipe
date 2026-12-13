"""Vergleichspreis je Inserat aus ähnlichen Inseraten.

Für jedes Inserat werden die ähnlichsten anderen Inserate (gleiche Marke, ähnliche Titelwörter,
gewichtet nach Seltenheit der Wörter) gesucht. Deren Durchschnitt und Median sind der
"übliche Preis" dieses Produkts. Gibt es zu wenige ähnliche Inserate, wird auf den Median der
Suchquelle zurückgegriffen.
"""

from __future__ import annotations

import math
import re
import statistics
from collections import defaultdict

from .analysis import normalize

STOPWORDS = set("""
der die das und mit von für fur in im am an auf zu zum zur ein eine einen top neu neuwertig
gut sehr zustand original orig grosse groesse gr size taille maat taglia talla tg eu us uk
the and with for of a an new used like rare vintage authentic
le la les et de du des pour avec en un une tres bon etat neuf
il lo e di da con per nuovo nuova
el los las y con para nuevo nueva
damen herren frauen manner kinder women men woman man unisex
""".split())

MAX_POSTINGS = 1200
MAX_CANDIDATES = 1500

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def is_new_condition(cond: str) -> bool:
    c = normalize(cond or "")
    return c.startswith(("neu", "new", "neuf", "nuovo", "nuevo", "nieuw", "nowy"))


def tokens(title: str, size: str = "") -> set[str]:
    size_n = normalize(size or "").replace(",", ".")
    out = set()
    for t in _TOKEN_RE.findall(normalize(title)):
        if len(t) < 2 or t in STOPWORDS or t == size_n:
            continue
        if t.isdigit() and len(t) <= 2:     # meist Größenangaben
            continue
        out.add(t)
    return out


def _brand_key(brand: str) -> str:
    return re.sub(r"[^a-z0-9]", "", normalize(brand or ""))


class PriceIndex:
    """Index über Inserate (Dicts mit id, title, brand, size, condition, price)."""

    def __init__(self, listings: list[dict]):
        self.items = {l["id"]: l for l in listings if l.get("price") and l["price"] > 0}
        self.tok: dict[int, set[str]] = {}
        self.inv: dict[str, set[int]] = defaultdict(set)
        df: dict[str, int] = defaultdict(int)
        for i, l in self.items.items():
            ts = tokens(l.get("title", ""), l.get("size", ""))
            self.tok[i] = ts
            for t in ts:
                self.inv[t].add(i)
                df[t] += 1
        n = max(1, len(self.items))
        self.idf = {t: math.log(1 + n / c) for t, c in df.items()}

    def similar(self, l: dict, k: int = 25, min_sim: float = 0.3) -> list[tuple[float, dict]]:
        ts = tokens(l.get("title", ""), l.get("size", ""))
        if not ts:
            return []
        brand = _brand_key(l.get("brand", ""))
        # Kandidaten über die seltensten Wörter
        rare = sorted(ts, key=lambda t: -self.idf.get(t, 0))[:4]
        cand: set[int] = set()
        for t in rare:
            post = self.inv.get(t, set())
            if len(post) > MAX_POSTINGS and cand:
                continue          # sehr häufiges Wort bringt kaum Information
            if len(post) > MAX_POSTINGS:
                post = set(list(post)[:MAX_POSTINGS])
            cand |= post
            if len(cand) > MAX_CANDIDATES:
                break
        cand.discard(l["id"])
        scored = []
        for cid in cand:
            c = self.items[cid]
            cb = _brand_key(c.get("brand", ""))
            if brand and cb and brand != cb:
                continue
            ct = self.tok[cid]
            inter = sum(self.idf.get(t, 1) for t in ts & ct)
            if not inter:
                continue
            union = sum(self.idf.get(t, 1) for t in ts | ct)
            sim = inter / union
            if sim >= min_sim:
                scored.append((sim, c))
        scored.sort(key=lambda x: -x[0])
        return scored[:k]

    def reference(self, l: dict, fallback: dict[str, float] | None = None,
                  min_n: int = 4) -> tuple[float | None, float | None, int, str]:
        """(Median, Durchschnitt, Anzahl, Methode) für ein Inserat."""
        sims = self.similar(l)
        if len(sims) >= min_n:
            # gleicher Zustand (neu/gebraucht) bevorzugen, wenn genug da sind
            new = is_new_condition(l.get("condition", ""))
            same = [c for _, c in sims if is_new_condition(c.get("condition", "")) == new]
            pool = same if len(same) >= min_n else [c for _, c in sims]
            prices = sorted(c["price"] for c in pool)
            # grobe Ausreißer (Faktor 4) entfernen
            med = statistics.median(prices)
            prices = [p for p in prices if med / 4 <= p <= med * 4] or prices
            method = "aehnlich_zustand" if pool is same else "aehnlich"
            return (round(statistics.median(prices), 2), round(statistics.fmean(prices), 2),
                    len(prices), method)
        if fallback:
            for key in _sources_of(l):
                if key in fallback:
                    med, mean, n = fallback[key]
                    return med, mean, n, "quelle"
        return None, None, len(sims), "keine"


def _sources_of(l: dict) -> list[str]:
    src = l.get("sources")
    if isinstance(src, str):
        import json
        try:
            src = json.loads(src)
        except ValueError:
            src = []
    return list(src or [])


def source_medians(listings: list[dict]) -> dict[str, tuple[float, float, int]]:
    by: dict[str, list[float]] = defaultdict(list)
    for l in listings:
        for s in _sources_of(l):
            by[s].append(l["price"])
    out = {}
    for s, prices in by.items():
        if len(prices) >= 5:
            out[s] = (round(statistics.median(prices), 2), round(statistics.fmean(prices), 2), len(prices))
    return out


def compute_references(pool: list[dict], targets: list[dict]) -> dict[int, tuple]:
    index = PriceIndex(pool)
    fallback = source_medians(pool)
    return {t["id"]: index.reference(t, fallback) for t in targets}
