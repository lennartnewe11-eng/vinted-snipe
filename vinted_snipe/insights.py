"""Auswertung der gesammelten Marktdaten für die Seite „Markt“."""

from __future__ import annotations

import time

from .mstore import MarketStore
from .valuation import paid_price


def _median(v: list[float]) -> float | None:
    if not v:
        return None
    v = sorted(v)
    n = len(v)
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2


def tracking(store: MarketStore, now: float) -> dict:
    """Wie gut werden Verkäufe erfasst? Ergebnisse der Nachprüfungen nach Anlass (7 Tage)."""
    q = store.query
    by: dict[str, dict] = {}
    for reason, sold, n in q("SELECT COALESCE(reason, 'alt'), sold, COUNT(*) FROM checks WHERE ts >= ? "
                             "GROUP BY 1, 2", now - 7 * 86400):
        d = by.setdefault(reason, {"n": 0, "sold": 0, "removed": 0, "active": 0})
        d["n"] += n
        d["sold" if sold == 1 else "removed" if sold < 0 else "active"] += n
    weg = by.get("weg", {})
    decided = (weg.get("sold") or 0) + (weg.get("removed") or 0)
    share = weg["sold"] / decided if decided >= 10 else None
    open_weg = q("SELECT COUNT(*) FROM items WHERE status='weg' AND checked_at IS NULL")[0][0]
    open_weg_24h = q("SELECT COUNT(*) FROM items WHERE status='weg' AND checked_at IS NULL AND gone_at >= ?",
                     now - 86400)[0][0]
    unklar = q("SELECT COUNT(*) FROM items WHERE status='unklar'")[0][0]
    sales_24h = q("SELECT COUNT(*) FROM sales WHERE ts >= ?", now - 86400)[0][0]
    # Letzte Stunde: zeigt sofort, ob gerade Verkäufe erkannt werden
    h = q("SELECT COUNT(*), SUM(sold=1) FROM checks WHERE ts >= ?", now - 3600)[0]
    hour = {"checks": h[0] or 0, "sold": h[1] or 0,
            "found": q("SELECT COUNT(*) FROM sales WHERE found >= ?", now - 3600)[0][0]}
    # Stichprobe nach Alter: welcher Anteil ist nach x Stunden verkauft?
    curve = []
    for lo, hi, label in ((0, 12, "bis 12 Std."), (12, 48, "1–2 Tage"), (48, 120, "2–5 Tage"), (120, 1e9, "ab 5 Tagen")):
        r = q("SELECT COUNT(*), SUM(sold=1) FROM checks WHERE reason='stichprobe' AND sold >= 0 "
              "AND age_h >= ? AND age_h < ? AND ts >= ?", lo, hi, now - 30 * 86400)[0]
        curve.append({"label": label, "n": r[0], "sold": (r[1] or 0) / r[0] if r[0] else None})
    # Wie lange bleibt ein Inserat im Blick des Scanners?
    spans = [r[0] for r in q("SELECT (last_seen - first_seen) / 60 FROM items WHERE first_seen BETWEEN ? AND ? "
                             "ORDER BY RANDOM() LIMIT 3000", now - 30 * 3600, now - 6 * 3600)]
    seen_once = sum(1 for x in spans if x < 1) / len(spans) if spans else None
    return {"by_reason": by, "weg_sold_share": share, "open_weg": open_weg, "unklar": unklar,
            "sales_24h": sales_24h, "hour": hour,
            "est_sales_24h": round(sales_24h + share * open_weg_24h) if share is not None else None,
            "curve": curve, "watch_min": _median(spans), "seen_once": seen_once}


def overview(store: MarketStore, segments: dict, now: float | None = None, days: int = 30,
             host: str = "www.vinted.de", offer="auto") -> dict:
    now = now or time.time()
    since = now - days * 86400
    q = store.query
    c = store.counts(now)

    # Verkaufsquote aus der Stichprobe: Anteil verkauft bei Prüfungen nach ≥ 2 Tagen
    chk = q("SELECT brand_key, cat, age_h, sold FROM checks WHERE ts >= ? AND sold >= 0 AND reason='stichprobe'", since)
    late = [r for r in chk if r[2] >= 48]
    sell_rate = sum(r[3] for r in late) / len(late) if len(late) >= 10 else None
    early = [r for r in chk if r[2] <= 30]
    sell_24h = sum(r[3] for r in early) / len(early) if len(early) >= 10 else None

    sales = [dict(r) for r in q("SELECT * FROM sales WHERE ts >= ?", since)]
    for s in sales:
        s["paid"] = paid_price(s["price"], offer)     # angezeigter Preis minus üblicher Preisvorschlag
    hours = [s["hours"] for s in sales if s["hours"] is not None]

    # Verlauf: neue Inserate und Verkäufe pro Stunde (48 Std.)
    h0 = int((now - 48 * 3600) // 3600)
    new_h = {int(r[0]): r[1] for r in q(
        "SELECT CAST(first_seen/3600 AS INTEGER) h, COUNT(*) FROM items WHERE first_seen >= ? GROUP BY h",
        h0 * 3600)}
    sold_h = {int(r[0]): r[1] for r in q(
        "SELECT CAST(ts/3600 AS INTEGER) h, COUNT(*) FROM sales WHERE ts >= ? GROUP BY h", h0 * 3600)}
    series = [{"t": h * 3600, "new": new_h.get(h, 0), "sold": sold_h.get(h, 0)}
              for h in range(h0, int(now // 3600) + 1)]

    # Marken
    by_brand: dict[str, dict] = {}
    for s in sales:
        b = by_brand.setdefault(s["brand_key"] or "", {"brand": s["brand"] or "ohne Marke", "sold": [], "fast": 0,
                                                        "hours": []})
        b["sold"].append(s["paid"])
        b["fast"] += 1 if (s["hours"] or 99) <= 24 else 0
        if s["hours"] is not None:
            b["hours"].append(s["hours"])
    asks: dict[str, list[float]] = {}
    for bk, p in q("SELECT brand_key, price_first FROM items WHERE first_seen >= ? AND brand_key != ''",
                   now - 7 * 86400):
        asks.setdefault(bk, []).append(p)
    rate_b: dict[str, list[int]] = {}
    for r in late:
        o = rate_b.setdefault(r[0] or "", [0, 0])
        o[0] += r[3]
        o[1] += 1
    brands = []
    for bk, b in by_brand.items():
        if not bk:
            continue
        a = asks.get(bk, [])
        ms, ma = _median(b["sold"]), _median(a)
        rb = rate_b.get(bk)
        brands.append({"brand": b["brand"], "sales": len(b["sold"]), "med_sold": ms, "listed_7d": len(a),
                       "med_ask": ma, "ratio": round(ms / ma, 2) if ms and ma else None,
                       "fast": round(b["fast"] / len(b["sold"]), 2),
                       "med_hours": round(_median(b["hours"]), 1) if b["hours"] else None,
                       "sell_rate": round(rb[0] / rb[1], 2) if rb and rb[1] >= 5 else None})
    brands.sort(key=lambda x: -x["sales"])
    # meistangebotene Marken (auch ohne Verkäufe)
    listed = sorted(((bk, len(v)) for bk, v in asks.items()), key=lambda x: -x[1])[:15]

    # Kategorien (Scan-Bereiche)
    cat_sales: dict[int, list] = {}
    for s in sales:
        cat_sales.setdefault(s["cat"], []).append(s)
    cat_listed = {r[0]: (r[1], r[2]) for r in q(
        "SELECT cat, COUNT(*), SUM(CASE WHEN profit >= 10 THEN 1 ELSE 0 END) FROM items "
        "WHERE first_seen >= ? GROUP BY cat", now - 7 * 86400)}
    rate_c: dict[int, list[int]] = {}
    for r in late:
        o = rate_c.setdefault(r[1], [0, 0])
        o[0] += r[3]
        o[1] += 1
    cats = []
    for seg in segments.values():
        ss = cat_sales.get(seg.cat, [])
        n_l, n_deals = cat_listed.get(seg.cat, (0, 0))
        rc = rate_c.get(seg.cat)
        if not (ss or n_l):
            continue
        cats.append({"label": seg.label, "listed_7d": n_l, "deals_7d": n_deals or 0, "sales": len(ss),
                     "med_sold": _median([s["paid"] for s in ss]),
                     "med_hours": round(_median([s["hours"] for s in ss if s["hours"] is not None]) or 0, 1)
                     if ss else None,
                     "sell_rate": round(rc[0] / rc[1], 2) if rc and rc[1] >= 5 else None,
                     "per_hour": round(seg.rate * 60), "vpi": round(seg.vpi, 3)})
    cats.sort(key=lambda x: -(x["sales"] * 10 + x["deals_7d"]))

    # Was mit den besten Deals passiert ist (zeigt, wie schnell gute Angebote weg sind)
    risky = ("Fälschungsrisiko", "defekt/Fake-Hinweis im Titel", "auffällig billig")
    best = [dict(r) for r in q(
        "SELECT id, title, brand, price, value, profit, status, first_seen, gone_at, checked_at, basis FROM items "
        "WHERE first_seen >= ? AND profit IS NOT NULL ORDER BY score DESC LIMIT 60", now - 7 * 86400)]
    best = [b for b in best if not any(f in (b["basis"] or "") for f in risky)][:15]
    for b in best:
        b.pop("basis", None)
    sold_ids = {r[0]: r[1] for r in q(
        f"SELECT id, hours FROM sales WHERE id IN ({','.join('?' * len(best)) or 'NULL'})", *[b['id'] for b in best])}
    for b in best:
        b["sold_after_h"] = sold_ids.get(b["id"])

    for b in best:
        b["url"] = f"https://{host}/items/{b['id']}"

    recent = [dict(r) for r in q(
        "SELECT id, ts, found, title, brand, cat_path, cat, size, cond, price, list_price, hours FROM sales "
        "ORDER BY COALESCE(found, ts) DESC LIMIT 25")]
    for r in recent:
        r["url"] = f"https://{host}/items/{r['id']}"
        r["paid"] = paid_price(r["price"], offer)

    return {"counts": c, "db_mb": store.size_mb(), "tracking": tracking(store, now), "recent_sales": recent, "sell_rate": sell_rate, "sell_24h": sell_24h,
            "checks_late": len(late), "med_hours": _median(hours), "fast_share":
            round(sum(1 for h in hours if h <= 24) / len(hours), 2) if hours else None,
            "series": series, "brands": brands[:25], "listed_brands": [{"brand": b, "listed_7d": n} for b, n in listed],
            "categories": cats[:40], "best": best, "days": days, "generated": now, "offer": offer}
