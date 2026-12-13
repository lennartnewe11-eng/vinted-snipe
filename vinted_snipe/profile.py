"""Lernt aus Klicks, gemerkten/ausgeblendeten Inseraten und Suchen, was dem Nutzer gefällt."""

from __future__ import annotations

import math
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field

from .analysis import normalize
from .pricing import _brand_key, is_new_condition, tokens

HALF_LIFE_DAYS = 14
# "pick" = Vinteds eigene Empfehlung für dich (Startseite mit Login): schwaches positives Signal
WEIGHTS = {"click": 1.0, "save": 3.0, "hide": -2.5, "search": 1.5, "pick": 0.4}


@dataclass
class Profile:
    brands: dict[str, float] = field(default_factory=dict)
    brand_names: dict[str, str] = field(default_factory=dict)
    words: dict[str, float] = field(default_factory=dict)
    sizes: dict[str, float] = field(default_factory=dict)
    new_share: float | None = None          # Anteil "neu" bei positiven Aktionen
    log_price_mean: float | None = None
    log_price_std: float | None = None
    positive_actions: int = 0
    brand_hits: dict[str, int] = field(default_factory=dict)   # Klicks/Merken je Marke
    searches: list[dict] = field(default_factory=list)   # letzte eindeutige Suchen
    # Beispiele: gemerkte/angeklickte (positiv) und ausgeblendete (negativ) Inserate
    liked: list[dict] = field(default_factory=list)
    disliked: list[dict] = field(default_factory=list)

    @property
    def confidence(self) -> float:
        """0 … 1: wie viel der Feed schon über dich weiß."""
        return min(1.0, (self.positive_actions + 0.5 * len(self.disliked)) / 12)

    @property
    def empty(self) -> bool:
        return not (self.brands or self.words or self.sizes)

    def summary(self, n: int = 8) -> dict:
        def top(d, k=n, names=None):
            items = sorted(((v, key) for key, v in d.items() if v > 0.05), reverse=True)[:k]
            return [{"name": (names or {}).get(key, key), "weight": round(v, 2)} for v, key in items]
        price = None
        if self.log_price_mean is not None and self.positive_actions >= 3:
            lo = math.exp(self.log_price_mean - (self.log_price_std or 0.5))
            hi = math.exp(self.log_price_mean + (self.log_price_std or 0.5))
            price = {"typical": round(math.exp(self.log_price_mean)), "from": round(lo), "to": round(hi)}
        return {
            "confidence": round(self.confidence, 2),
            "liked_examples": len(self.liked),
            "brands": top(self.brands, names=self.brand_names),
            "words": top(self.words, 12),
            "sizes": top(self.sizes, 6),
            "price": price,
            "new_share": None if self.new_share is None else round(self.new_share, 2),
            "positive_actions": self.positive_actions,
            "searches": self.searches[:8],
            "clicked_brands": [self.brand_names.get(b, b) for b, n in
                               sorted(self.brand_hits.items(), key=lambda x: -x[1]) if n >= 2][:5],
        }

    # ---------- Bewertung ----------
    def score(self, l: dict) -> tuple[float, list[str]]:
        """-1 … 1 und Gründe, warum es passt."""
        if self.empty:
            return 0.0, []
        reasons: list[str] = []
        s = 0.0
        size_pen = 0.0
        b = _brand_key(l.get("brand", ""))
        if b and b in self.brands:
            w = self.brands[b]
            s += 0.45 * w
            if w > 0.2:
                reasons.append(f"Marke {l.get('brand')}")
        ts = tokens(l.get("title", ""), l.get("size", "")) - brand_tokens(l.get("brand", ""))
        word_ws = sorted((self.words.get(t, 0), t) for t in ts)
        if word_ws:
            top = [w for w in word_ws[-3:] if w[0] > 0]
            neg = [w for w in word_ws[:2] if w[0] < 0]
            s += 0.35 * (sum(w for w, _ in top) / 3 + sum(w for w, _ in neg) / 2)
            liked = [t for w, t in top if w > 0.25]
            if liked:
                reasons.append("ähnlich zu „" + " ".join(liked[-2:]) + "“")
        size = normalize(l.get("size", "")).replace(",", ".")
        if size and self.sizes:
            w = self.sizes.get(size, 0)
            if w > 0:
                s += 0.15 * w
                if w > 0.3:
                    reasons.append(f"deine Größe {l.get('size')}")
            else:
                # Falsche Größe derselben Art (Schuh 32 statt 42, XL statt M) zählt deutlich
                same_kind = [v for k, v in self.sizes.items() if v > 0 and size_kind(k) == size_kind(size)]
                size_pen = (0.6 * max(same_kind)) if same_kind else 0.05
        if self.log_price_mean is not None and l.get("price"):
            z = (math.log(l["price"]) - self.log_price_mean) / max(0.35, self.log_price_std or 0.5)
            s += 0.1 * (1 - min(abs(z), 3) / 1.5)
        if self.new_share is not None and l.get("condition"):
            want_new = self.new_share
            s += 0.05 * ((want_new if is_new_condition(l["condition"]) else 1 - want_new) - 0.5)
        # Ähnlichkeit zu konkreten Inseraten, die du gemerkt/angeklickt bzw. ausgeblendet hast
        if self.liked or self.disliked:
            ex = example(l)
            best, best_ex = 0.0, None
            for e in self.liked:
                if e["id"] == ex["id"]:
                    continue
                sim = similarity(ex, e) * e["strength"]
                if sim > best:
                    best, best_ex = sim, e
            worst = max((similarity(ex, e) * e["strength"] for e in self.disliked if e["id"] != ex["id"]),
                        default=0.0)
            s += 0.55 * best
            if worst > 0.45:
                s -= 0.6 * worst
            if best_ex and best >= 0.4:
                if best_ex.get("only_pick"):
                    reasons.insert(0, f"ähnlich wie Vinteds Empfehlung „{best_ex['title'][:40]}“")
                else:
                    verb = "gemerkten" if best_ex["saved"] else "angeklickten"
                    reasons.insert(0, f"ähnlich wie dein {verb} „{best_ex['title'][:40]}“")
        # Größe erst nach dem Deckeln abziehen: sonst gleicht eine passende Marke sie aus
        return max(-1.0, min(1.0, s) - size_pen), reasons


def size_kind(size: str) -> str:
    """Grobe Art einer Größe, damit nur Vergleichbares verglichen wird."""
    s = size.replace(" ", "")
    if re.fullmatch(r"\d{2}(\.5)?", s) and 15 <= float(s) <= 50:
        return "schuh"
    if re.fullmatch(r"\d{2,3}", s):
        return "zahl"
    if re.fullmatch(r"x*[sml]|xx*l|\d?xl|xs|xxs", s):
        return "buchstabe"
    if s.startswith("w") or "/" in s:
        return "jeans"
    return "andere:" + s


def example(l: dict) -> dict:
    b = _brand_key(l.get("brand", ""))
    return {"id": l.get("id"), "title": l.get("title", ""), "brand": b,
            "toks": tokens(l.get("title", "")) - brand_tokens(l.get("brand", "")),
            "size": normalize(l.get("size", "")).replace(",", "."), "price": l.get("price") or 0}


def similarity(a: dict, b: dict) -> float:
    """0 … 1: gleiche Marke, ähnliche Titelwörter, gleiche Größe, ähnlicher Preis."""
    ta, tb = a["toks"], b["toks"]
    jac = len(ta & tb) / len(ta | tb) if ta and tb else 0.0
    sim = 0.55 * min(1.0, jac * 1.6) + (0.3 if a["brand"] and a["brand"] == b["brand"] else 0.0)
    if a["size"] and b["size"]:
        if a["size"] == b["size"]:
            sim += 0.08
        elif size_kind(a["size"]) == size_kind(b["size"]):
            sim -= 0.12
    if a["price"] and b["price"]:
        sim += 0.07 * max(0.0, 1 - abs(math.log(a["price"] / b["price"])))
    return max(0.0, min(1.0, sim))


def brand_tokens(brand: str) -> set[str]:
    return set(tokens(brand or "")) | {_brand_key(brand)}


def build_profile(events: list[dict], listings: dict[int, dict], now: float | None = None) -> Profile:
    now = now or time.time()
    brands: dict[str, float] = defaultdict(float)
    names: dict[str, str] = {}
    words: dict[str, float] = defaultdict(float)
    sizes: dict[str, float] = defaultdict(float)
    new_w = [0.0, 0.0]
    prices: list[tuple[float, float]] = []
    positive = 0
    searches: list[dict] = []
    seen_search: set[str] = set()
    brand_hits: dict[str, int] = defaultdict(int)
    pos_ex: dict[int, dict] = {}
    neg_ex: dict[int, dict] = {}

    for e in events:
        age_days = (now - e["ts"]) / 86400
        decay = 0.5 ** (age_days / HALF_LIFE_DAYS)
        w = WEIGHTS.get(e["type"], 0) * decay
        if not w:
            continue
        if e["type"] == "search":
            spec = e["payload"]
            search_brand_toks = set().union(*[brand_tokens(b) for b in spec.get("brands", [])] or [set()])
            for t in spec.get("terms", []):
                for tok in tokens(t) - search_brand_toks:
                    words[tok] += w
            for b in spec.get("brands", []):
                brands[_brand_key(b)] += w
                names.setdefault(_brand_key(b), b)
            for s in spec.get("sizes", []):
                sizes[normalize(s).replace(",", ".")] += w * 0.5
            key = str(sorted((k, str(v)) for k, v in spec.items() if k in ("terms", "brands", "categories")))
            if key not in seen_search and (spec.get("terms") or spec.get("brands") or spec.get("categories")):
                seen_search.add(key)
                searches.append(spec)
            continue
        l = listings.get(e["listing_id"])
        if not l:
            continue
        ex_map = pos_ex if w > 0 else neg_ex
        ex = ex_map.get(l["id"]) or {**example(l), "w": 0.0, "saved": False, "ts": 0, "only_pick": True}
        ex["w"] += abs(w)
        ex["saved"] = ex["saved"] or e["type"] == "save"
        ex["only_pick"] = ex["only_pick"] and e["type"] == "pick"
        ex["ts"] = max(ex["ts"], e["ts"])
        ex_map[l["id"]] = ex
        b = _brand_key(l.get("brand", ""))
        if b:
            brands[b] += w
            names.setdefault(b, l.get("brand", ""))
        for tok in tokens(l.get("title", ""), l.get("size", "")) - brand_tokens(l.get("brand", "")):
            words[tok] += w * 0.6
        if w > 0:
            if e["type"] != "pick":
                positive += 1
            if b:
                brand_hits[b] += 1
            if l.get("size"):
                sizes[normalize(l["size"]).replace(",", ".")] += w
            if l.get("price"):
                prices.append((math.log(l["price"]), w))
            new_w[0 if is_new_condition(l.get("condition", "")) else 1] += w

    def norm(d: dict[str, float]) -> dict[str, float]:
        if not d:
            return {}
        m = max(abs(v) for v in d.values()) or 1
        return {k: v / m for k, v in d.items() if abs(v) / m > 0.02}

    # Ausgeblendet schlägt angeklickt: dasselbe Inserat nicht als positives Beispiel nutzen
    for i in neg_ex:
        pos_ex.pop(i, None)

    def strongest(d: dict[int, dict], k: int) -> list[dict]:
        out = sorted(d.values(), key=lambda x: -x["w"])[:k]
        for x in out:
            x["strength"] = 0.55 + 0.45 * min(1.0, x["w"] / 3)   # Merken zählt voll, ein Klick gut die Hälfte
        return out

    p = Profile(brands=norm(brands), brand_names=names, words=norm(words), sizes=norm(sizes),
                positive_actions=positive, searches=list(reversed(searches))[:12],
                brand_hits=dict(brand_hits), liked=strongest(pos_ex, 80), disliked=strongest(neg_ex, 40))
    if sum(new_w) > 0:
        p.new_share = new_w[0] / sum(new_w)
    if prices:
        tw = sum(w for _, w in prices)
        mean = sum(v * w for v, w in prices) / tw
        var = sum(w * (v - mean) ** 2 for v, w in prices) / tw
        p.log_price_mean, p.log_price_std = mean, math.sqrt(var) if len(prices) > 2 else None
    return p
