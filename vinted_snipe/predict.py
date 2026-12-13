"""Verkaufs-Prognose: Wie wahrscheinlich ist ein Inserat in der ersten Stunde nach Upload verkauft?

Startet mit von Hand gesetzten Gewichten (Preisvorteil, Likes pro Stunde, Flamme …) und lernt
dann laufend aus eigenen Beobachtungen: Das Tool prüft Inserate etwa eine Stunde nach dem Upload
erneut und sieht, ob sie verkauft sind. Jede solche Beobachtung verbessert die Gewichte
(logistische Regression, online per Gradientenabstieg).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .pricing import _brand_key, is_new_condition

FEATURES = ["bias", "disc", "disc_missing", "lph", "favs", "age", "brand_rate", "price",
            "new_cond", "business", "promoted", "hot", "pick"]

# Startwerte: plausibel, damit die Prognose vom ersten Tag an Sinn ergibt
PRIOR = {"bias": -1.7, "disc": 1.3, "disc_missing": -0.2, "lph": 1.5, "favs": 0.35, "age": -0.3,
         "brand_rate": 3.0, "price": -0.5, "new_cond": 0.1, "business": -0.3, "promoted": 0.0,
         "hot": 1.0, "pick": 0.3}

HORIZON_MIN = 60          # Ziel: verkauft innerhalb der ersten Stunde nach Upload


REF_TRUST = {"aehnlich_zustand": 1.0, "aehnlich": 0.85, "quelle": 0.35}


def ref_trust(d: dict) -> float:
    """Wie verlässlich der Vergleichspreis ist.

    "quelle" heißt: Median der ganzen Suche (z. B. alle Carhartt-Inserate). Eine Mütze wirkt daneben
    immer "billig", obwohl sie normal bepreist ist. Nur ähnliche Inserate geben einen echten Preisvorteil.
    """
    t = REF_TRUST.get(d.get("ref_method") or "", 0.5)
    if (d.get("ref_n") or 0) < 4:
        t *= 0.6
    return t


def features(d: dict, brand_rates: dict[str, float], base_rate: float) -> list[float]:
    """Merkmale eines (angereicherten) Inserats, grob auf ähnliche Größenordnung skaliert."""
    disc = d.get("discount_pct")
    if disc is not None:
        disc *= ref_trust(d)
    price = max(1.0, float(d.get("price") or 1))
    brand = _brand_key(d.get("brand") or "")
    br = brand_rates.get(brand, base_rate) - base_rate
    return [
        1.0,
        0.0 if disc is None else max(-1.0, min(1.5, disc / 50)),
        1.0 if disc is None else 0.0,
        math.log1p(max(0.0, d.get("likes_per_hour") or 0)) / 2,
        math.log1p(max(0, d.get("favs") or 0)) / 2,
        min(240.0, d.get("age_min") or 0) / 60,
        br,
        math.log(price) / 4,
        1.0 if is_new_condition(d.get("condition") or "") else 0.0,
        1.0 if d.get("business") else 0.0,
        1.0 if d.get("promoted") else 0.0,
        1.0 if d.get("vinted_flame") or d.get("hot") else 0.0,
        1.0 if d.get("pick") else 0.0,
    ]


def _sigmoid(z: float) -> float:
    if z < -30:
        return 0.0
    if z > 30:
        return 1.0
    return 1 / (1 + math.exp(-z))


@dataclass
class SellModel:
    w: list[float] = field(default_factory=lambda: [PRIOR[f] for f in FEATURES])
    n: int = 0                    # gelernte Beobachtungen
    positives: int = 0
    # Treffsicherheit, gemessen *bevor* das Modell die jeweilige Beobachtung gelernt hat
    logloss_sum: float = 0.0
    brier_sum: float = 0.0
    prior_logloss_sum: float = 0.0
    hits: int = 0                 # richtig vorhergesagt (Schwelle 0,5)

    def predict(self, x: list[float]) -> float:
        return _sigmoid(sum(wi * xi for wi, xi in zip(self.w, x)))

    def update(self, x: list[float], y: int, lr: float | None = None, l2: float = 0.002) -> float:
        """Lernt eine Beobachtung. Gibt die Prognose von vorher zurück."""
        p = self.predict(x)
        eps = 1e-6
        self.logloss_sum += -(y * math.log(p + eps) + (1 - y) * math.log(1 - p + eps))
        pp = _sigmoid(sum(PRIOR[f] * xi for f, xi in zip(FEATURES, x)))
        self.prior_logloss_sum += -(y * math.log(pp + eps) + (1 - y) * math.log(1 - pp + eps))
        self.brier_sum += (p - y) ** 2
        self.hits += int((p >= 0.5) == bool(y))
        self.n += 1
        self.positives += y
        lr = lr if lr is not None else max(0.02, 0.3 / math.sqrt(1 + self.n / 20))
        g = p - y
        for i, xi in enumerate(x):
            # zum Startwert hin regularisieren, nicht zu 0: wenig Daten -> nahe an der Vorannahme
            self.w[i] -= lr * (g * xi + l2 * (self.w[i] - PRIOR[FEATURES[i]]))
        return p

    def summary(self) -> dict:
        n = max(1, self.n)
        return {
            "observations": self.n,
            "sold_share": round(self.positives / n, 3) if self.n else None,
            "accuracy": round(self.hits / n, 3) if self.n else None,
            "brier": round(self.brier_sum / n, 4) if self.n else None,
            # >0: das gelernte Modell sagt besser vorher als die Startannahme
            "improvement": round(1 - self.logloss_sum / self.prior_logloss_sum, 3)
            if self.n >= 20 and self.prior_logloss_sum > 0 else None,
            "weights": {f: round(w, 3) for f, w in zip(FEATURES, self.w)},
        }

    def to_state(self) -> dict:
        return {"w": self.w, "n": self.n, "positives": self.positives, "logloss_sum": self.logloss_sum,
                "brier_sum": self.brier_sum, "prior_logloss_sum": self.prior_logloss_sum, "hits": self.hits,
                "features": FEATURES}

    @classmethod
    def from_state(cls, st: dict | None) -> "SellModel":
        m = cls()
        if not st or st.get("features") != FEATURES:
            return m          # Merkmale geändert: neu anfangen
        m.w = [float(v) for v in st["w"]]
        for k in ("n", "positives", "hits"):
            setattr(m, k, int(st.get(k) or 0))
        for k in ("logloss_sum", "brier_sum", "prior_logloss_sum"):
            setattr(m, k, float(st.get(k) or 0))
        return m


def brand_sell_rates(rows: list[tuple[str, int]], prior_a: float = 1.0, prior_b: float = 3.0
                     ) -> tuple[dict[str, float], float]:
    """Verkaufsquote je Marke aus (Marke, verkauft 0/1), geglättet; dazu die Gesamtquote."""
    total = len(rows)
    sold = sum(y for _, y in rows)
    base = (sold + prior_a) / (total + prior_a + prior_b)
    stats: dict[str, list[int]] = {}
    for brand, y in rows:
        s = stats.setdefault(_brand_key(brand or ""), [0, 0])
        s[0] += y
        s[1] += 1
    k = 4.0   # so viele "virtuelle" Beobachtungen mit der Gesamtquote
    return {b: (s + k * base) / (n + k) for b, (s, n) in stats.items() if b}, base


def sell_label(p: float) -> str:
    if p >= 0.6:
        return "sehr wahrscheinlich schnell weg"
    if p >= 0.4:
        return "gute Chance auf schnellen Verkauf"
    if p >= 0.2:
        return "mittlere Nachfrage"
    return "eher langsam"
