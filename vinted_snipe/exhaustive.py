"""Möglichst vollständige Erfassung einer Suche trotz der Vinted-Grenze von 960 Treffern.

Vinted liefert pro Suche höchstens 10 Seiten à 96 Inserate. Ist eine Suche größer, wird sie hier
in Preisbänder zerlegt (und ein einzelner Preis notfalls nach Zustand), bis jedes Teilstück
unter der Grenze liegt. Für jedes Teilstück meldet Vinted dann die genaue Trefferzahl, die
Grundgesamtheit ist also bekannt. Reicht das Abruf-Budget nicht für alle Seiten, werden die
Teilstücke gleichmäßig angeschnitten und Durchschnitt/Median nach ihrer Größe gewichtet
(geschichtete Stichprobe).
"""

from __future__ import annotations

import math
import statistics
from collections import deque
from dataclasses import dataclass, field, replace
from typing import Callable

from .scraper import CONDITIONS, PER_PAGE, Listing, SearchQuery, VintedClient, VintedError

CAP = 960            # Vinted liefert nicht mehr als 10 × 96 Treffer
MAX_PAGES = 10
CENT = 0.01


@dataclass
class Band:
    lo: float
    hi: float | None
    conditions: list[str]
    total: int | None = None          # Trefferzahl laut Vinted (bei Grenze: 960 = "mindestens")
    capped: bool = False              # Grenze erreicht und nicht weiter teilbar
    total_pages: int = 0
    pages_loaded: int = 0
    listings: list[Listing] = field(default_factory=list)
    matched: int = 0                  # davon passend zur Suche (Titel/Marke)

    def label(self) -> str:
        hi = "∞" if self.hi is None else f"{self.hi:g}"
        c = "" if not self.conditions else " · " + "/".join(self.conditions)
        return f"{self.lo:g}–{hi} €{c}"

    @property
    def weight(self) -> float:
        """Wie viele passende Inserate ein geladenes passendes Inserat vertritt."""
        if not self.matched or not self.listings:
            return 0.0
        share = self.matched / len(self.listings)
        return (self.total or 0) * share / self.matched


@dataclass
class CrawlResult:
    bands: list[Band]
    listings: list[Listing]
    weights: dict[int, float]
    population: int                   # geschätzte Zahl passender Inserate
    population_exact: bool            # alle Teilstücke unter der Grenze -> exakte Zahl
    raw_total: int                    # Treffer laut Vinted (vor Titel-/Markenfilter)
    pages: int
    complete: bool                    # alles geladen
    stopped_reason: str = ""
    errors: list = field(default_factory=list)


def _int(v, default: int) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _split_price(band: Band, prices: list[float]) -> list[Band] | None:
    lo, hi = band.lo, band.hi
    if hi is not None and hi - lo < CENT / 2:
        return None
    ps = sorted(p for p in prices if p >= lo and (hi is None or p <= hi))
    if not ps:
        mid = lo * 2 + 10 if hi is None else round((lo + hi) / 2, 2)
    else:
        mid = round(statistics.median(ps), 2)
    if hi is None and mid <= lo:
        mid = lo + max(1.0, lo)
    out: list[Band] = []
    if ps and ps[0] == ps[-1]:
        # Stichprobe hat nur einen Preis: diesen Preis einzeln abfragen
        p = ps[0]
        if p - CENT >= lo:
            out.append(Band(lo, round(p - CENT, 2), band.conditions))
        out.append(Band(p, p, band.conditions))
        if hi is None or p + CENT <= hi:
            out.append(Band(round(p + CENT, 2), hi, band.conditions))
        return out if len(out) > 1 else None
    mid = min(mid, hi - CENT) if hi is not None else mid
    mid = max(mid, lo)
    out = [Band(lo, mid, band.conditions), Band(round(mid + CENT, 2), hi, band.conditions)]
    return out


def _split_condition(band: Band, base_conditions: list[str]) -> list[Band] | None:
    conds = band.conditions or base_conditions or list(CONDITIONS)
    if len(conds) <= 1:
        return None
    return [Band(band.lo, band.hi, [c]) for c in conds]


def crawl(client: VintedClient, query: SearchQuery, budget: int,
          matches: Callable[[Listing], bool] = lambda l: True,
          progress: Callable[[dict], None] | None = None,
          cancelled: Callable[[], bool] = lambda: False) -> CrawlResult:
    """Lädt bis zu ``budget`` Seiten und deckt dabei möglichst die ganze Suche ab."""
    pages = 0
    seen: set[int] = set()
    leaves: list[Band] = []
    queue: deque[Band] = deque([Band(query.price_from or 0.0, query.price_to, list(query.conditions))])
    stopped = ""
    errors: list[str] = []
    MAX_ERRORS = 5

    def failed(e: VintedError) -> bool:
        """Fehler merken; True = Suche beenden (Vinted bremst oder zu viele Fehler)."""
        nonlocal stopped
        errors.append(str(e))
        if "abgelehnt" in str(e):
            stopped = "vinted_bremst"
        elif len(errors) >= MAX_ERRORS:
            stopped = "fehler"
        return bool(stopped)

    def q_for(b: Band) -> SearchQuery:
        return replace(query, price_from=b.lo if b.lo > 0 else None, price_to=b.hi,
                       conditions=b.conditions or list(query.conditions))

    def fetch(b: Band, page: int) -> list[Listing]:
        nonlocal pages
        listings, pag = client.fetch_page(q_for(b), page)
        pages += 1
        if page == 1:
            b.total = _int(pag.get("total_entries"), len(listings))
            b.total_pages = _int(pag.get("total_pages"), 1 if listings else 0)
        b.pages_loaded = max(b.pages_loaded, page)
        for l in listings:
            if l.id in seen:
                continue
            seen.add(l.id)
            b.listings.append(l)
            if matches(l):
                b.matched += 1
        return listings

    def report(phase: str):
        if progress:
            known = sum(b.total or 0 for b in leaves)
            progress({"phase": phase, "pages": pages, "budget": budget, "loaded": len(seen),
                      "bands": len(leaves) + len(queue), "known_total": known,
                      "open": len(queue)})

    # 1) Zerlegen, bis jedes Teilstück unter der Grenze liegt (Seite 1 jedes Teilstücks)
    while queue and pages < budget:
        if cancelled():
            stopped = "abgebrochen"
            break
        b = queue.popleft()
        try:
            listings = fetch(b, 1)
        except VintedError as e:
            queue.append(b)          # später noch einmal versuchen
            if failed(e):
                break
            continue
        if (b.total or 0) >= CAP:
            price_parts = _split_price(b, [l.price for l in listings])
            parts = price_parts or _split_condition(b, query.conditions)
            if parts:
                if price_parts:
                    # bereits geladene Inserate dem passenden Preisband zuordnen
                    for l in b.listings:
                        for p in parts:
                            if l.price >= p.lo and (p.hi is None or l.price <= p.hi):
                                p.listings.append(l)
                                if matches(l):
                                    p.matched += 1
                                break
                else:
                    # Zustand steht nicht eindeutig im Inserat: Teilstücke laden sie neu
                    seen.difference_update(l.id for l in b.listings)
                queue.extend(parts)
                report("teilt die Suche auf")
                continue
            b.capped = True
        leaves.append(b)
        report("teilt die Suche auf")

    # nicht mehr zerlegte Teilstücke (Budget aufgebraucht) zählen als "mindestens 960"
    for b in queue:
        b.capped = True
        b.total = b.total or CAP
        b.total_pages = b.total_pages or MAX_PAGES
        leaves.append(b)

    # 2) Restliche Seiten gleichmäßig über die Teilstücke verteilen (größte Lücke zuerst)
    def remaining(b: Band) -> int:
        return max(0, min(b.total_pages, MAX_PAGES) - b.pages_loaded) if b.pages_loaded else 0

    while pages < budget and not stopped:
        if cancelled():
            stopped = "abgebrochen"
            break
        open_bands = [b for b in leaves if remaining(b) > 0]
        if not open_bands:
            break
        # Teilstück mit dem kleinsten geladenen Anteil zuerst
        b = min(open_bands, key=lambda x: len(x.listings) / max(1, x.total or 1))
        try:
            got = fetch(b, b.pages_loaded + 1)
        except VintedError as e:
            b.total_pages = b.pages_loaded     # dieses Teilstück nicht weiter laden
            if failed(e):
                break
            continue
        if len(got) < PER_PAGE:
            b.total_pages = b.pages_loaded
        report("lädt alle Seiten")

    if pages >= budget and (queue or any(remaining(b) for b in leaves)):
        stopped = stopped or "budget"

    weights: dict[int, float] = {}
    out: list[Listing] = []
    for b in leaves:
        w = b.weight
        for l in b.listings:
            if l.id not in weights and matches(l):
                weights[l.id] = max(1.0, w)
                out.append(l)
    population = round(sum((b.total or 0) * (b.matched / len(b.listings) if b.listings else 0) for b in leaves))
    population = max(population, len(out))
    exact = not any(b.capped for b in leaves)
    complete = exact and all(remaining(b) == 0 for b in leaves)
    return CrawlResult(bands=leaves, listings=out, weights=weights, population=population,
                       population_exact=exact, raw_total=sum(b.total or 0 for b in leaves),
                       pages=pages, complete=complete, stopped_reason=stopped,
                       errors=errors)


def weighted_stats(prices_weights: list[tuple[float, float]]) -> dict:
    """Gewichteter Durchschnitt, Median und Quartile (Gewicht = vertretene Inserate)."""
    pw = sorted((p, w) for p, w in prices_weights if p > 0 and w > 0)
    if not pw:
        return {"count": 0, "mean": None, "median": None, "p25": None, "p75": None, "mean_clean": None,
                "min": None, "max": None, "outliers": 0}
    total = sum(w for _, w in pw)

    def q(frac: float) -> float:
        acc = 0.0
        for p, w in pw:
            acc += w
            if acc >= frac * total:
                return p
        return pw[-1][0]

    mean = sum(p * w for p, w in pw) / total
    p25, p75 = q(0.25), q(0.75)
    iqr = p75 - p25
    clean = [(p, w) for p, w in pw if p25 - 1.5 * iqr <= p <= p75 + 1.5 * iqr] or pw
    ct = sum(w for _, w in clean)
    return {"count": len(pw), "mean": round(mean, 2), "median": round(q(0.5), 2),
            "p25": round(p25, 2), "p75": round(p75, 2),
            "mean_clean": round(sum(p * w for p, w in clean) / ct, 2),
            "min": pw[0][0], "max": pw[-1][0], "outliers": len(pw) - len(clean)}


def weighted_histogram(prices_weights: list[tuple[float, float]], bins: int = 24) -> list[dict]:
    from .analysis import _nice_width, _quantile
    vals = sorted(p for p, _ in prices_weights)
    if not vals:
        return []
    top = _quantile(vals, 0.95) or vals[-1] or 1.0
    width = _nice_width(top / bins)
    n = max(1, math.ceil(top / width))
    counts = [0.0] * n
    for p, w in prices_weights:
        counts[min(n - 1, int(p // width))] += w
    return [{"from": round(i * width, 2),
             "to": None if i == n - 1 and vals[-1] >= n * width else round((i + 1) * width, 2),
             "count": round(c)} for i, c in enumerate(counts)]


# ---------------------------------------------------------------------------
# Nur die neuesten N Inserate
# ---------------------------------------------------------------------------

def _split_price_k(band: Band, prices: list[float], k: int) -> list[Band] | None:
    """Preisband anhand der Stichprobe in etwa k gleich große Teile zerlegen."""
    if k <= 2:
        return _split_price(band, prices)
    lo, hi = band.lo, band.hi
    ps = sorted(p for p in prices if p >= lo and (hi is None or p <= hi))
    cuts = sorted({round(ps[min(len(ps) - 1, int(len(ps) * i / k))], 2) for i in range(1, k)} if ps else set())
    cuts = [c for c in cuts if c - CENT >= lo and (hi is None or c <= hi)]
    if not cuts:
        return _split_price(band, prices)
    edges = [lo] + cuts
    out = [Band(edges[i], round(edges[i + 1] - CENT, 2), band.conditions) for i in range(len(edges) - 1)]
    out.append(Band(edges[-1], hi, band.conditions))
    return out


def crawl_newest(client: VintedClient, query: SearchQuery, n: int,
                 matches: Callable[[Listing], bool] = lambda l: True,
                 progress: Callable[[dict], None] | None = None,
                 cancelled: Callable[[], bool] = lambda: False,
                 budget: int | None = None) -> CrawlResult:
    """Lädt genau die ``n`` neuesten passenden Inserate.

    "Neu" heißt: zuletzt hochgeladen, gemessen an der Inserats-ID (sie steigt mit der Upload-Zeit).
    Vinteds "Neueste zuerst" sortiert dagegen nach Veröffentlichung, und hochgeschobene alte
    Inserate tauchen dort wieder oben auf. Ein neu hochgeladenes Inserat steht aber nie hinter
    Inseraten, die vor ihm veröffentlicht wurden. Sobald eine Seite *kein* Inserat mehr enthält,
    das neuer ist als das bisher n-t-neueste, kann danach auch keins mehr kommen.

    Eine Abfrage liefert höchstens 960. Reicht das nicht, wird das betroffene Teilstück nach Preis
    (notfalls Zustand) zerlegt – erst dann, wenn es nötig ist.
    """
    query = replace(query, order="newest_first")
    budget = budget or min(400, math.ceil(n / PER_PAGE) * 2 + 40)
    pages = 0
    found: dict[int, Listing] = {}
    stopped = ""
    errors: list[str] = []
    root_total = [0]

    class Lane:
        def __init__(self, band: Band):
            self.band = band
            self.last_max: float = math.inf  # neuestes Inserat der zuletzt geladenen Seite (inf = noch nichts)
            self.more = True
            self.dead = False                # nicht weiter zerlegbar

        def open(self, t: int) -> bool:
            return not self.dead and self.last_max > t and (
                self.more or (self.band.capped and self.band.pages_loaded > 0))

    lanes: list[Lane] = [Lane(Band(query.price_from or 0.0, query.price_to, list(query.conditions)))]
    retired: list[Band] = []
    unsplittable = False

    def q_for(b: Band) -> SearchQuery:
        return replace(query, price_from=b.lo if b.lo > 0 else None, price_to=b.hi,
                       conditions=b.conditions or list(query.conditions))

    def fetch(lane: Lane):
        nonlocal pages
        b = lane.band
        page = b.pages_loaded + 1
        listings, pag = client.fetch_page(q_for(b), page)
        pages += 1
        if page == 1:
            b.total = _int(pag.get("total_entries"), len(listings))
            b.total_pages = _int(pag.get("total_pages"), 1 if listings else 0)
            b.capped = b.total >= CAP
            root_total[0] = root_total[0] or b.total
        b.pages_loaded = page
        for l in listings:
            b.listings.append(l)
            if matches(l):
                b.matched += 1
                found.setdefault(l.id, l)
        lane.last_max = max((l.id for l in listings), default=-1)
        if len(listings) < PER_PAGE or page >= min(b.total_pages or 0, MAX_PAGES):
            lane.more = False

    def threshold() -> int:
        return sorted(found, reverse=True)[n - 1] if len(found) >= n else -1

    def failed(e: VintedError) -> bool:
        nonlocal stopped
        errors.append(str(e))
        if "abgelehnt" in str(e):
            stopped = "vinted_bremst"
        elif len(errors) >= 5:
            stopped = "fehler"
        return bool(stopped)

    while pages < budget:
        if cancelled():
            stopped = "abgebrochen"
            break
        t = threshold()
        # Teilstücke, in denen noch neuere Inserate als das n-t-neueste stecken können
        need = [l for l in lanes if l.open(t)]
        if not need:
            break
        lane = max(need, key=lambda l: l.last_max)
        if not lane.more:
            # 960 erreicht, aber noch nicht weit genug zurück: dieses Teilstück zerlegen
            b = lane.band
            share = (b.total or CAP) / max(1, root_total[0] or b.total or CAP)
            est_need = max(n - len(found), 0) + n * share
            k = max(2, min(12, math.ceil(est_need / 700)))
            parts = _split_price_k(b, [l.price for l in b.listings], k) or _split_condition(b, query.conditions)
            if not parts:
                lane.dead = True
                unsplittable = True
                continue
            lanes.remove(lane)
            retired.append(b)
            lanes.extend(Lane(p) for p in parts)
            if progress:
                progress({"phase": "teilt die Suche auf", "pages": pages, "budget": budget,
                          "loaded": min(len(found), n), "bands": len(lanes), "known_total": root_total[0], "open": 0})
            continue
        try:
            fetch(lane)
        except VintedError as e:
            lane.dead = True
            if failed(e):
                break
        if progress:
            progress({"phase": "lädt die neuesten Inserate", "pages": pages, "budget": budget,
                      "loaded": min(len(found), n), "bands": len(lanes), "known_total": root_total[0], "open": 0})
    t = threshold()
    exact = not unsplittable and not errors and not any(l.open(t) for l in lanes)
    if not exact and not stopped and pages >= budget:
        stopped = "budget"

    newest = sorted(found.values(), key=lambda l: -l.id)[:n]
    # Die Teilstücke zerlegen die Suche lückenlos; übervolle (960+) zählen als "mindestens"
    bands = [l.band for l in lanes if l.band.pages_loaded]
    population = round(sum((b.total or 0) * (b.matched / len(b.listings) if b.listings else 0) for b in bands))
    population = max(population, len(newest))
    return CrawlResult(bands=bands, listings=newest, weights={l.id: 1.0 for l in newest},
                       population=population, population_exact=not any(b.capped for b in bands),
                       raw_total=sum(b.total or 0 for b in bands), pages=pages,
                       complete=exact, stopped_reason=stopped, errors=errors)
