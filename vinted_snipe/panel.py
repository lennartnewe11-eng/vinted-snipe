"""Markenpanel: eine feste, laufend nachgeprüfte Stichprobe je Marke – die Grundlage der Börse.

Warum
-----
Der Markt-Scanner sieht Inserate dort, wo er gerade Deals sucht. Für Kurse ist das zu zufällig: Eine
Marke kommt mal oft, mal kaum vor, und Verkäufe werden vor allem bei schnell weggehenden (billigen)
Inseraten erkannt. Ein Kurs braucht dagegen je Marke eine Stichprobe, die nach festen Regeln entsteht.

Wie
---
* **Uploads.** Für jede Panel-Marke ruft der Scanner regelmäßig die neuesten Inserate genau dieser Marke
  ab (Vinteds Markenfilter, eine Seite = 96 Inserate). Neue Inserate gegenüber dem letzten Abruf ergeben
  die **Upload-Menge pro Stunde**: Reicht die Seite (nicht alles neu), ist das ein vollständiger Zähler.
  Ist alles neu (große Marken), zeigt die Spanne der Inserats-IDs, wie viele Minuten die Seite abdeckt –
  Vinted vergibt IDs fortlaufend, ein paar Hundert pro Sekunde. Die Preise der frisch eingestellten
  Inserate (höchstens 6 Std. alt) ergeben die **Angebotspreise**.
* **Verkäufe.** Aus jedem Abruf kommen einige frische Inserate zufällig in die **Stichprobe**. Jedes wird
  einmal nachgeprüft, zufällig nach 6 Std., 1, 3 oder 7 Tagen („current status“): verkauft (mit Preis),
  noch zu haben oder gelöscht. Daraus ergeben sich je Marke die **Verkaufsquote** nach 6 Std. … 7 Tagen
  und die **Verkaufspreise** – ohne Verzerrung zu schnellen, billigen Verkäufen hin.
* **Gleich große Stichprobe je Marke.** Das Tempo für Nachprüfungen wird gleichmäßig auf die Marken
  verteilt: So hat auch die 150. Marke genug Daten für einen Wochenkurs.
"""

from __future__ import annotations

import json
import math
import random
import time
from collections import defaultdict

from .boerse import COND_DEFAULT, day_add, day_of, kurs_series, change
from .valuation import brand_key as _brand_key, cond_group, paid_price

SAMPLE_AGES_H = (6, 24, 72, 168)      # Nachprüfung der Stichprobe nach so vielen Stunden
FRESH_H = 6.0                          # so alt darf ein Inserat höchstens sein, um als „neu eingestellt“ zu zählen
PICK_EVERY = 6 * 3600                  # Panel-Marken so oft neu auswählen
CHECK_PART = 0.5                       # Anteil der Nachprüfungen für die Panel-Stichprobe
MIN_INTERVAL = 600.0                   # eine Marke höchstens alle 10 Min. abfragen
# Sammelbegriffe statt Marken: kein sinnvoller Kurs
GENERIC_BRANDS = {
    "diverse", "divers", "vintage", "vintage dressing", "handmade", "hand made", "fait main", "no name", "noname",
    "sans marque", "senza marca", "sin marca", "unbranded", "other", "others", "autre", "autres", "altro",
    "andere", "sonstige", "keine marke", "ohne marke", "made in italy", "made in france", "unknown", "inconnu",
    "marque inconnue", "basic", "basics", "generic", "selbstgemacht", "fatto a mano", "zelfgemaakt",
}


def is_generic(bk: str) -> bool:
    return not bk or bk in GENERIC_BRANDS or bk.startswith("vintage ") and len(bk) < 18


def choose_brands(counts: list[tuple[str, str, int]], n: int, current: list[dict], extra: list[str],
                  brand_key=_brand_key) -> list[dict]:
    """Die n häufigsten Marken (ohne Sammelbegriffe), dazu deine eigenen. Wer schon im Panel ist, bleibt,
    solange er unter den 1,5·n häufigsten ist – sonst rissen die Kursreihen ständig ab."""
    ranked = [(bk, name, c) for bk, name, c in counts if not is_generic(bk)]
    rank = {bk: i for i, (bk, _, _) in enumerate(ranked)}
    names = {bk: name for bk, name, _ in ranked}
    out: list[dict] = []
    keys: set[str] = set()
    for e in extra:
        bk = brand_key(e)
        if bk and bk not in keys:
            out.append({"key": bk, "name": names.get(bk) or e.strip(), "own": True})
            keys.add(bk)
    keep = [b for b in current if not b.get("own") and rank.get(b["key"], 10 ** 9) < 1.5 * n and b["key"] not in keys]
    for b in keep[:n]:
        out.append({"key": b["key"], "name": names.get(b["key"]) or b.get("name") or b["key"]})
        keys.add(b["key"])
    for bk, name, _ in ranked:
        if len(out) >= n + len(extra):
            break
        if bk not in keys:
            out.append({"key": bk, "name": name or bk})
            keys.add(bk)
    return out


def poll_rate(ids: list[int], new_ids: list[int], dt: float | None, id_rate: float, complete: bool) -> float | None:
    """Neue Inserate der Marke pro Stunde aus einem Abruf.

    complete: die Seite reichte bis zum letzten Abruf zurück → einfach zählen (neu / Zeit seit dem letzten
    Abruf). Sonst (alles neu): aus der ID-Spanne der neuen – sie sagt, wie viele Sekunden die Seite abdeckt.
    Hochgeschobene alte Inserate (IDs weit darunter) zählen dabei nicht."""
    if complete and dt and dt > 0:
        return len(new_ids) / dt * 3600
    fresh = sorted(new_ids, reverse=True)
    if len(fresh) < 8 or id_rate <= 0:
        return None
    top = fresh[0]
    # die obersten 80 % (unten können einzelne ältere, gerade hochgeschobene Inserate liegen)
    use = fresh[:max(8, int(len(fresh) * 0.8))]
    span_s = (top - use[-1]) / id_rate
    if span_s <= 0:
        return None
    return (len(use) - 1) / span_s * 3600


def sample_count(checks_per_day: float, n_brands: int, polls_per_day: float, fresh: int) -> int:
    """Wie viele frische Inserate dieses Abrufs in die Stichprobe kommen: gleich viele je Marke und Tag,
    zufällig gerundet."""
    if n_brands <= 0 or polls_per_day <= 0 or fresh <= 0:
        return 0
    k = checks_per_day / n_brands / polls_per_day
    whole = int(k)
    return min(fresh, whole + (1 if random.random() < k - whole else 0))


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n <= 0:
        return (0.0, 1.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def _q(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    vals = sorted(vals)
    i = (len(vals) - 1) * q
    lo = int(i)
    hi = min(len(vals) - 1, lo + 1)
    return round(vals[lo] + (vals[hi] - vals[lo]) * (i - lo), 2)


def quality(n_asks: int, n_checks: int, n_sold: int) -> tuple[str, str]:
    """Datenlage für einen Wochenkurs: (Stufe, Erklärung)."""
    if n_asks >= 300 and n_checks >= 150 and n_sold >= 40:
        return "gut", "genug für einen Wochenkurs (Preis ±5–10 %, Verkaufsquote ±5–8 Punkte)"
    if n_asks >= 100 and n_checks >= 50 and n_sold >= 12:
        return "ausreichend", "Wochenkurs mit breiterer Spanne (Preis ±10–15 %, Verkaufsquote ±8–14 Punkte)"
    return "knapp", "noch zu wenig für einen verlässlichen Wochenkurs – wird mit jedem Tag besser"


def stats(polls: list[tuple], checks: list[tuple], brands: list[dict], now: float, ratio: float,
          offer="auto", cond: dict | None = None) -> list[dict]:
    """Kennzahlen je Panel-Marke (letzte 7 und 30 Tage) und Tagesreihen für den Kurs."""
    cond = {**COND_DEFAULT, **(cond or {})}
    today = day_of(now)
    d7, d30 = day_add(today, -6), day_add(today, -29)
    up = defaultdict(lambda: defaultdict(list))          # brand → day → [rate]
    asks = defaultdict(lambda: defaultdict(list))        # brand → day → [Preis „sehr gut“]
    n_polls = defaultdict(int)
    last_poll = {}
    for bk, ts, n, n_new, n_fresh, rate, complete, prices in polls:
        d = day_of(ts)
        n_polls[bk] += 1
        last_poll[bk] = max(last_poll.get(bk, 0), ts)
        if rate is not None:
            up[bk][d].append(rate)
        for p, cg in json.loads(prices or "[]"):
            if p and p > 0:
                asks[bk][d].append(p / cond.get(cg or "sehr gut", 1.0))
    chk = defaultdict(list)                              # brand → [(age_h, sold, price, day, cond)]
    for bk, age_h, sold, price, ts, _id, cnd in checks:
        chk[bk].append((age_h, sold, price, day_of(min(ts, now)), cnd))
    out = []
    for b in brands:
        bk = b["key"]
        days = sorted(set(up[bk]) | set(asks[bk]) | {c[3] for c in chk[bk]})
        # Tageswerte wie bei den übrigen Börsen-Werten → derselbe geglättete Kurs
        sold_by_day = defaultdict(list)
        for age_h, sold, price, d, cnd in chk[bk]:
            if sold == 1 and price:
                sold_by_day[d].append(paid_price(price, offer) / (cond.get(cond_group(cnd), 1.0) if cnd else 1.0))
        ticks = []
        for d in days:
            a = asks[bk].get(d, [])
            s = sold_by_day.get(d, [])
            ticks.append({"day": d, "n_new": len(a), "ask_med": _q(a, 0.5), "ask_p25": _q(a, 0.25),
                          "ask_p75": _q(a, 0.75), "n_sold": len(s), "sold_med": _q(s, 0.5), "hours_med": None})
        ser = kurs_series(ticks, ratio)
        # Upload-Menge: je Tag Mittel der gemessenen Raten × 24
        up_days = {d: sum(v) / len(v) * 24 for d, v in up[bk].items() if v}
        up7 = [v for d, v in up_days.items() if d >= d7]
        a7 = [p for d, v in asks[bk].items() if d >= d7 for p in v]
        c30 = [c for c in chk[bk] if c[3] >= d30]
        # Verkaufsquote je Alter (current status: jede Stichprobe einmal geprüft)
        curve = []
        for age in SAMPLE_AGES_H:
            grp = [c for c in c30 if 0.6 * age <= c[0] <= 1.6 * age]
            k = sum(1 for c in grp if c[1] == 1)
            lo, hi = wilson(k, len(grp))
            curve.append({"age_h": age, "n": len(grp), "sold": round(k / len(grp), 3) if grp else None,
                          "lo": round(lo, 3), "hi": round(hi, 3),
                          "removed": round(sum(1 for c in grp if c[1] == -1) / len(grp), 3) if grp else None})
        sold30 = [paid_price(c[2], offer) for c in c30 if c[1] == 1 and c[2]]
        n7_checks = sum(1 for c in chk[bk] if c[3] >= d7)
        n7_sold = sum(1 for c in chk[bk] if c[3] >= d7 and c[1] == 1)
        lvl, why = quality(len(a7), n7_checks, n7_sold)
        week = curve[-1]
        out.append({
            "key": bk, "name": b.get("name") or bk, "own": bool(b.get("own")),
            "kurs": ser[-1]["kurs"] if ser else None, "lo": ser[-1]["lo"] if ser else None,
            "hi": ser[-1]["hi"] if ser else None,
            "chg1": change(ser, 1), "chg7": change(ser, 7), "chg30": change(ser, 30),
            "spark": [p["kurs"] for p in ser[-30:]],
            "uploads_day": round(sum(up7) / len(up7)) if up7 else None,
            "uploads_spark": [round(up_days[d]) for d in sorted(up_days)[-30:]],
            "ask_med": _q(a7, 0.5), "ask_p25": _q(a7, 0.25), "ask_p75": _q(a7, 0.75),
            "sold_med": _q(sold30, 0.5), "n_sold_30": len(sold30),
            "sell_7d": week["sold"], "sell_7d_lo": week["lo"], "sell_7d_hi": week["hi"], "curve": curve,
            "n_asks_7": len(a7), "n_checks_7": n7_checks, "n_sold_7": n7_sold, "n_checks_30": len(c30),
            "quality": lvl, "quality_text": why, "polls": n_polls[bk], "last_poll": last_poll.get(bk),
            "series": [{"day": p["day"], "kurs": p["kurs"], "lo": p["lo"], "hi": p["hi"], "n_new": p["n_new"],
                        "n_sold": p["n_sold"], "sold_med": p.get("sold_med"), "ask_med": p.get("ask_med"), "uploads": round(up_days[p["day"]]) if p["day"] in up_days else None}
                       for p in ser[-60:]],
        })
    return out
