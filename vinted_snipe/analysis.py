"""Preisstatistik und Deal-Erkennung."""

from __future__ import annotations

import math
import re
import statistics
import unicodedata
from dataclasses import asdict, dataclass, field

from .scraper import Listing

REFERENCES = {
    "median": "Median",
    "mean_clean": "Durchschnitt ohne Ausreißer",
    "mean": "Durchschnitt",
}


@dataclass
class AnalysisOptions:
    query_text: str = ""
    match_all_words: bool = True        # Titel/Marke muss alle Suchwörter enthalten
    exclude_words: list[str] = field(default_factory=list)
    reference: str = "median"           # Vergleichspreis: median | mean_clean | mean
    group_by_condition: bool = False    # Vergleichspreis je Zustand berechnen
    min_group_size: int = 8
    min_discount: float = 30.0          # ab wie viel % unter Vergleichspreis = Deal
    suspicious_below: float = 80.0      # ab wie viel % darunter = "verdächtig billig"


@dataclass
class PriceStats:
    count: int
    mean: float | None
    mean_clean: float | None
    median: float | None
    p25: float | None
    p75: float | None
    min: float | None
    max: float | None
    outliers: int

    def reference(self, kind: str) -> float | None:
        return getattr(self, kind if kind in REFERENCES else "median")


_APOSTROPHES = str.maketrans("", "", "'’‘`´")


def normalize(s: str) -> str:
    """Kleinbuchstaben, ohne Akzente und Apostrophe ("Levi’s" -> "levis")."""
    s = unicodedata.normalize("NFKD", s.lower().translate(_APOSTROPHES))
    return "".join(c for c in s if not unicodedata.combining(c))


def _quantile(sorted_vals: list[float], q: float) -> float:
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def price_stats(prices: list[float]) -> PriceStats:
    vals = sorted(p for p in prices if p > 0)
    if not vals:
        return PriceStats(0, None, None, None, None, None, None, None, 0)
    p25, p75 = _quantile(vals, 0.25), _quantile(vals, 0.75)
    iqr = p75 - p25
    lo, hi = p25 - 1.5 * iqr, p75 + 1.5 * iqr
    clean = [v for v in vals if lo <= v <= hi] or vals
    return PriceStats(
        count=len(vals),
        mean=round(statistics.fmean(vals), 2),
        mean_clean=round(statistics.fmean(clean), 2),
        median=round(statistics.median(vals), 2),
        p25=round(p25, 2),
        p75=round(p75, 2),
        min=vals[0],
        max=vals[-1],
        outliers=len(vals) - len(clean),
    )


def is_relevant(listing: Listing, opts: AnalysisOptions) -> bool:
    hay = normalize(f"{listing.title} {listing.brand}")
    if opts.match_all_words and opts.query_text:
        words = [w for w in normalize(opts.query_text).split() if len(w) >= 2]
        if not all(w in hay for w in words):
            return False
    for w in opts.exclude_words:
        w = normalize(w.strip())
        if w and w in hay:
            return False
    return True


def histogram(prices: list[float], bins: int = 24) -> list[dict]:
    """Preisverteilung; alles über dem 95. Perzentil landet im letzten Balken."""
    vals = sorted(prices)
    if not vals:
        return []
    top = _quantile(vals, 0.95)
    if top <= 0:
        top = vals[-1] or 1.0
    width = _nice_width(top / bins)
    n = max(1, math.ceil(top / width))
    counts = [0] * n
    for v in vals:
        counts[min(n - 1, int(v // width))] += 1
    out = []
    for i, c in enumerate(counts):
        lo = round(i * width, 2)
        hi = None if i == n - 1 and vals[-1] >= n * width else round((i + 1) * width, 2)
        out.append({"from": lo, "to": hi, "count": c})
    return out


def _nice_width(raw: float) -> float:
    if raw <= 0:
        return 1.0
    exp = 10 ** math.floor(math.log10(raw))
    for m in (1, 2, 2.5, 5, 10):
        if raw <= m * exp:
            return m * exp
    return 10 * exp


def analyze(listings: list[Listing], opts: AnalysisOptions) -> dict:
    """Berechnet Statistik und bewertet jedes Inserat gegen den Vergleichspreis."""
    relevant = [l for l in listings if is_relevant(l, opts)]
    overall = price_stats([l.price for l in relevant])

    by_condition: dict[str, PriceStats] = {}
    groups: dict[str, list[float]] = {}
    for l in relevant:
        groups.setdefault(l.condition or "–", []).append(l.price)
    for cond, prices in groups.items():
        by_condition[cond] = price_stats(prices)

    items = []
    for l in relevant:
        ref_stats, ref_scope = overall, "alle"
        cond_stats = by_condition.get(l.condition or "–")
        if opts.group_by_condition and cond_stats and cond_stats.count >= opts.min_group_size:
            ref_stats, ref_scope = cond_stats, "zustand"
        ref = ref_stats.reference(opts.reference)
        discount = round((ref - l.price) / ref * 100, 1) if ref else None
        d = asdict(l)
        d.update(
            reference_price=ref,
            reference_scope=ref_scope,
            discount_pct=discount,
            is_deal=discount is not None and discount >= opts.min_discount,
            suspicious=discount is not None and discount >= opts.suspicious_below,
        )
        items.append(d)

    items.sort(key=lambda d: (d["discount_pct"] is None, -(d["discount_pct"] or 0)))
    currency = next((l.currency for l in relevant if l.currency), "")
    return {
        "stats": asdict(overall),
        "stats_by_condition": {k: asdict(v) for k, v in sorted(
            by_condition.items(), key=lambda kv: -kv[1].count)},
        "reference_kind": opts.reference,
        "reference_label": REFERENCES.get(opts.reference, "Median"),
        "reference_price": overall.reference(opts.reference),
        "currency": currency,
        "fetched": len(listings),
        "relevant": len(relevant),
        "filtered_out": len(listings) - len(relevant),
        "deal_count": sum(1 for d in items if d["is_deal"]),
        "histogram": histogram([l.price for l in relevant]),
        "items": items,
    }


def parse_size_list(text: str) -> set[str]:
    """"38, 38,5; M" -> {"38", "38.5", "m"} (Dezimalkomma wird zu Punkt)."""
    text = re.sub(r"(\d),(\d)", r"\1.\2", normalize(text or ""))
    return {t.strip() for t in re.split(r"[;,]", text) if t.strip()}


@dataclass
class DisplayFilter:
    """Filter, die nur die Trefferliste einschränken – nicht die Statistik."""
    only_deals: bool = True
    max_price: float | None = None
    min_discount: float | None = None
    hide_promoted: bool = False
    hide_business: bool = False
    hide_suspicious: bool = False
    size_contains: str = ""
    brand_contains: str = ""

    def apply(self, items: list[dict]) -> list[dict]:
        out = []
        sizes = parse_size_list(self.size_contains)
        brand_q = normalize(self.brand_contains.strip())
        for d in items:
            if self.only_deals and not d["is_deal"]:
                continue
            if self.max_price is not None and d["price"] > self.max_price:
                continue
            if self.min_discount is not None and (d["discount_pct"] or -1e9) < self.min_discount:
                continue
            if self.hide_promoted and d["promoted"]:
                continue
            if self.hide_business and d["business_seller"]:
                continue
            if self.hide_suspicious and d["suspicious"]:
                continue
            if sizes and normalize(d["size"]).replace(",", ".") not in sizes:
                continue
            if brand_q and brand_q not in normalize(d["brand"]):
                continue
            out.append(d)
        return out
