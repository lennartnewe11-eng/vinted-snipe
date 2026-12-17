"""Bewertung eines Inserats mit dem Datenpaket: Wiederverkaufswert, Gewinn, Sicherheit, Nachfrage.

Dieselbe Klasse läuft beim Kunden (Sniper) und auf dem Server (beim Erstellen des Pakets, um die
ergiebigsten Nischen zu finden) – so passen Nischenauswahl und Alarme zusammen.

Grundlage sind **Verkaufspreise**: Der Kurs eines Werts ist der geschätzt *bezahlte* Preis (nach
üblichen Preisvorschlägen) eines typischen Artikels in sehr gutem Zustand. Für einzelne Modelle
(„Edwin 505“) kommen dazu verkaufte Vergleichsartikel aus dem Paket – nur Titelwörter, Preis und
Alter, ohne Titel, Links oder Verkäufer.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from ..analysis import normalize
from ..boerse import ticker_tokens
from ..valuation import (ACCESSORY_RE, DEFECT_RE, FAKE_PRONE, GENERIC_BRANDS, brand_key, buyer_fee,
                         cond_group, offer_discount)
from ..words import is_junk, is_kids

PACKAGING = 0.5          # Verpackung beim Weiterverkauf (Versand zahlt auf Vinted der Käufer)
LEVEL_CONF = {"produkt": 0.9, "modell": 0.85, "marke": 0.6}
MIN_COMPS = 4.0          # so viel Gewicht an Vergleichsartikeln braucht ein Modellpreis (Verkauf 3, Angebot 1)
COMP_SIM = 0.5           # ab dieser Wort-Übereinstimmung zählt ein Vergleichsartikel als gleiches Modell
SOLD_W = 3.0             # ein Verkauf zählt so viel wie drei Angebote


@dataclass
class Costs:
    ship_in: float = 4.5          # Versand, den du als Käufer zahlst
    packaging: float = PACKAGING
    min_profit: float = 8.0       # gewünschter Mindestgewinn (für Höchstpreis und Angebot)


@dataclass
class Estimate:
    value: float                  # erwarteter Wiederverkaufspreis (bezahlt), in diesem Zustand
    profit: float                 # Gewinn nach allen Kosten
    roi: float                    # Gewinn / Einsatz
    buy_total: float              # Preis + Käuferschutz + Versand
    fee: float
    conf: float                   # 0..1: wie sicher die Schätzung ist
    level: str                    # produkt | modell | marke
    ticker: str                   # Wert aus dem Paket
    name: str                     # lesbarer Name des Werts
    family: str
    brand: str
    demand: float                 # 0..1 relative Nachfrage (Anteil verkauft, Tempo)
    sell_days: float | None       # typische Dauer bis zum Verkauf
    score: float                  # erwarteter Gewinn: Gewinn × Sicherheit × Nachfrage
    max_buy: float                # höchster Kaufpreis für den Mindestgewinn
    offer: float | None           # Vorschlag für ein Angebot (wenn der Preis darüber liegt)
    action: str                   # kaufen | angebot | zu teuer
    list_price: float             # Empfehlung: zu diesem Preis wieder einstellen
    comps: int = 0                # verkaufte Vergleichsartikel
    flags: list[str] = field(default_factory=list)
    offer_profit: float | None = None   # Gewinn, wenn das Angebot angenommen wird

    def as_dict(self) -> dict:
        return {k: (round(v, 2) if isinstance(v, float) else v) for k, v in self.__dict__.items()}


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", normalize(text or ""))


def _plausible(price: float, value: float) -> float:
    """Je weiter der Preis unter dem Wert liegt, desto eher stimmt der Vergleich nicht (anderes Modell,
    Zubehör, Fake, Köder). Echte Schnäppchen liegen meist 20–45 % darunter."""
    if not value:
        return 1.0
    r = price / value
    if r >= 0.6:
        return 1.0
    if r >= 0.35:
        return 0.5 + 0.5 * (r - 0.35) / 0.25
    return 0.25


def max_buy_price(value: float, costs: Costs) -> float:
    """Höchster Preis, bei dem nach Käuferschutz (0,70 € + 5 %), Versand und Verpackung noch der
    Mindestgewinn bleibt."""
    x = value - costs.packaging - costs.ship_in - costs.min_profit
    return max(0.0, (x - 0.70) / 1.05)


def list_price_for(value: float, offer="auto") -> float:
    """Wiedereinstellpreis: so hoch, dass nach üblichen Preisvorschlägen etwa der Kurs bleibt."""
    p = value / max(0.6, 1 - offer_discount(value, offer))
    return float(math.ceil(p))


class Valuator:
    def __init__(self, pkg: dict):
        self.pkg = pkg
        self.offer = pkg.get("offer", "auto")
        cond = {"neu": 1.2, "sehr gut": 1.0, "gebraucht": 0.85, **(pkg.get("cond") or {})}
        # gelernte Zustandsfaktoren begrenzen: bei wenigen Daten mischt „neu“ sonst teurere Modelle hinein
        self.cond = {"neu": min(1.25, max(1.0, cond["neu"])), "sehr gut": 1.0,
                     "gebraucht": min(1.0, max(0.75, cond["gebraucht"]))}
        self.catmap: dict[int, str] = {int(k): v for k, v in (pkg.get("catmap") or {}).items()}
        self.families: dict[str, dict] = pkg.get("families") or {}
        self.anc: dict[str, list[str]] = pkg.get("anc") or {}
        self.tickers: dict[str, dict] = {}
        self.products: dict[tuple, list[dict]] = {}
        self.brandfam: dict[tuple, dict] = {}
        self.brand_fams: dict[str, set[str]] = {}
        for t in pkg.get("tickers") or []:
            t = {**t, "_w": set(t.get("words") or [])}
            self.tickers[t["id"]] = t
            key = (t["bk"], t["fam"])
            self.brand_fams.setdefault(t["bk"], set()).add(t["fam"])
            if t["kind"] == "produkt":
                self.products.setdefault(key, []).append(t)
            else:
                self.brandfam[key] = t
        for lst in self.products.values():
            lst.sort(key=lambda t: (-len(t["_w"]), -(t.get("sales_30d") or 0)))
        self.comps: dict[str, list] = pkg.get("comps") or {}
        self._idf: dict[str, dict[str, float]] = {}
        self.famwords: dict[str, list] = pkg.get("famwords") or {}
        self.brands: dict[str, dict] = pkg.get("brands") or {}
        # Marke im Titel erkennen (Inserate ohne Markenangabe): ein- und mehrwortige Markennamen
        self._brand_single: dict[str, str] = {}
        self._brand_multi: list[tuple[tuple[str, ...], str]] = []
        for bk, b in self.brands.items():
            if bk not in self.brand_fams:
                continue
            ws = tuple(_words(b.get("name") or bk))
            if not ws or (len(ws) == 1 and len(ws[0]) < 4):
                continue                     # zu kurz (z. B. „Gap“, „Mexx“ ok ab 4 Zeichen)
            if len(ws) == 1:
                self._brand_single[ws[0]] = bk
            else:
                self._brand_multi.append((ws, bk))
        self._brand_multi.sort(key=lambda x: -len(x[0]))

    # ---------- Bausteine ----------
    def family_of_cats(self, cats) -> str | None:
        fams = [self.catmap.get(int(c)) for c in cats or [] if self.catmap.get(int(c))]
        if not fams:
            return None
        return max(set(fams), key=fams.count)

    def brand_of(self, brand_field: str, title: str) -> tuple[str, str, bool]:
        """(Markenschlüssel, Markenname, Marke nur aus dem Titel erkannt)."""
        bk = brand_key(brand_field)
        if bk and bk not in GENERIC_BRANDS and normalize(brand_field) != normalize(title):
            return bk, brand_field, False
        ws = _words(title)
        for multi, key in self._brand_multi:
            n = len(multi)
            for i in range(len(ws) - n + 1):
                if tuple(ws[i:i + n]) == multi:
                    return key, self.brands[key].get("name") or key, True
        for w in ws:
            key = self._brand_single.get(w)
            if key:
                return key, self.brands[key].get("name") or key, True
        return "", "", False

    def guess_family(self, bk: str, title: str) -> str | None:
        """Kategorie-Familie aus den Titelwörtern (nur unter den Familien, in denen die Marke Werte hat)."""
        fams = self.brand_fams.get(bk) or set()
        if len(fams) == 1:
            return next(iter(fams))
        if not fams:
            return None
        score = {f: 0.0 for f in fams}
        hit = False
        for w in set(_words(title)):
            for f, lp in self.famwords.get(w, ()):
                if f in score:
                    score[f] += lp
                    hit = True
        if not hit:
            # ohne Hinweis im Titel: die Familie mit den meisten Verkäufen der Marke
            return max(fams, key=lambda f: (self.brandfam.get((bk, f)) or {}).get("sales_30d") or 0)
        return max(score, key=score.get)

    def idf(self, key: str) -> dict[str, float]:
        """Gewicht der Wörter in einer Vergleichsgruppe: seltene (z. B. „1300d“) zählen viel, häufige
        (z. B. „eos“ bei Canon-Kameras, „objektiv“) wenig."""
        hit = self._idf.get(key)
        if hit is None:
            rows = self.comps.get(key) or ()
            df: dict[str, int] = {}
            for c in rows:
                for w in set(c[0]):
                    df[w] = df.get(w, 0) + 1
            n = max(1, len(rows))
            hit = {w: min(3.0, math.log((n + 1) / (k + 0.5))) for w, k in df.items()}
            hit["_n"] = n
            self._idf[key] = hit
        return hit

    def _comp_value(self, bk: str, fams: list[str], toks: set[str]) -> tuple[float | None, int, float]:
        """Gewichteter Median ähnlicher Vergleichsartikel: (Wert, Zahl der Verkäufe darunter, Gewicht).
        Ähnlichkeit = Anteil der gemeinsamen Wortgewichte; Verkäufe zählen dreifach, ältere weniger."""
        if not toks:
            return None, 0, 0.0
        pairs = []
        n_sold = 0
        for f in fams:
            key = f"{bk}|{f}"
            rows = self.comps.get(key)
            if not rows:
                continue
            idf = self.idf(key)
            unk = 1.5                          # Wort, das in der Gruppe nie vorkommt: eher ein anderes Modell
            wt = {w: idf.get(w, unk) for w in toks}
            for c in rows:
                cs = c[0]
                if not cs:
                    continue
                inter = toks.intersection(cs)
                if not inter:
                    continue
                num = sum(wt[w] for w in inter)
                den = sum(wt.values()) + sum(idf.get(w, unk) for w in cs if w not in toks)
                sim = num / den if den else 0.0
                if sim >= COMP_SIM:
                    sold = c[4] if len(c) > 4 else 1
                    pairs.append((c[1], sim * math.exp(-(c[2] or 0) / 45) * (SOLD_W if sold else 1.0)))
                    n_sold += 1 if sold else 0
        w = sum(x[1] for x in pairs)
        if not pairs:
            return None, 0, 0.0
        pairs.sort()
        acc = 0.0
        for p, wt_ in pairs:
            acc += wt_
            if acc >= w / 2:
                return p, n_sold, w
        return pairs[-1][0], n_sold, w

    # ---------- Bewertung ----------
    def estimate(self, item: dict, fam_hint: str | None = None, costs: Costs | None = None) -> Estimate | None:
        """item: title, brand, price, cond, size; optional fee (Käuferschutz laut Vinted), category_path."""
        costs = costs or Costs()
        title = item.get("title") or ""
        price = float(item.get("price") or 0)
        if price <= 0 or is_junk({"title": title, "price": price}):
            return None
        nt = normalize(title)
        if DEFECT_RE.search(nt):
            return None
        bk, bname, from_title = self.brand_of(item.get("brand") or "", title)
        if not bk or bk not in self.brand_fams:
            return None
        fam = fam_hint if fam_hint and fam_hint in self.brand_fams[bk] else None
        if fam is None and fam_hint:
            # Familie der Suche passt nicht direkt: über Oberkategorien
            fam = next((a for a in self.anc.get(fam_hint, []) if a in self.brand_fams[bk]), None)
        fam = fam or self.guess_family(bk, title)
        if not fam:
            return None
        fams = [fam, *self.anc.get(fam, [])]
        toks = set(ticker_tokens(title, bname))
        prod = None
        for f in fams:
            for t in self.products.get((bk, f), ()):
                if t["_w"] <= toks:
                    prod = t
                    break
            if prod:
                break
        marke = next((self.brandfam[(bk, f)] for f in fams if (bk, f) in self.brandfam), None)
        comp_val, n_comps, comp_w = self._comp_value(bk, fams, toks)
        flags: list[str] = []
        if prod:
            base, level, t = prod["kurs"], "produkt", prod
            if comp_val:
                # Vergleiche mit denselben Modellwörtern sind genauer als der Kurs des ganzen Produkts
                # („Canon EOS 1000D“ statt „Canon EOS“): je mehr Vergleiche, desto mehr zählen sie
                base = (comp_w * comp_val + 4.0 * base) / (comp_w + 4.0)
        elif comp_val and comp_w >= MIN_COMPS * 0.6:
            base, level, t = comp_val, "modell", marke or {"id": "", "name": f"{bname} (Modell)"}
        elif marke:
            base, level, t = marke["kurs"], "marke", marke
        else:
            return None
        if not base or base <= 0:
            return None
        cg = cond_group(item.get("cond") or "")
        value = base * self.cond.get(cg, 1.0)
        fee = item.get("fee")
        fee = float(fee) if fee not in (None, "") else buyer_fee(price)
        buy_total = price + fee + costs.ship_in
        profit = value - costs.packaging - buy_total
        # Sicherheit
        conf = LEVEL_CONF[level]
        tk = t if t.get("id") else (marke or {})
        sales = tk.get("sales_30d") or 0
        conf *= 1.0 if sales >= 10 or n_comps >= 5 else 0.85 if sales >= 3 or n_comps >= 2 else 0.7
        if level == "marke":
            p25, p75 = tk.get("ask_p25"), tk.get("ask_p75")
            if p25 and p75 and p25 > 0:
                conf *= max(0.4, min(1.0, 1.6 / (p75 / p25)))
        conf *= _plausible(price, value)
        # Modellnummer im Titel („1300d“, „990v5“), die weder der Wert noch die Vergleiche kennen:
        # vermutlich ein anderes (oft billigeres) Modell als der Durchschnitt
        model_toks = {w for w in toks if any(ch.isdigit() for ch in w) and len(w) >= 3
                      and not w.isdigit() and w not in (prod or {}).get("_w", set())}
        if model_toks and comp_w < MIN_COMPS and level != "modell":
            conf *= 0.7
            flags.append("Modell genauer prüfen")
        if value >= 150 and price < 0.5 * value:
            conf *= 0.75
            flags.append("Betrugsrisiko prüfen (sehr günstig für den Wert)")
        if ACCESSORY_RE.search(nt):
            conf *= 0.2
            flags.append("Zubehör?")
        if is_kids({"title": title, "size": item.get("size") or "",
                    "category_path": " ".join(item.get("category_path") or [])}):
            conf *= 0.3
            flags.append("Kinderartikel?")
        if bk in FAKE_PRONE and price < 0.4 * value:
            conf *= 0.4
            flags.append("Fälschungsrisiko")
        if from_title:
            flags.append("Marke fehlt im Inserat")
        if price < 0.35 * value and "Fälschungsrisiko" not in flags:
            flags.append("auffällig billig – genau prüfen")
        demand = float(tk.get("demand") if tk.get("demand") is not None else 0.5)
        hours = tk.get("hours_med")
        sell_days = round(hours / 24, 1) if hours else None
        score = profit * conf * (0.6 + 0.4 * demand)
        mb = max_buy_price(value, costs)
        if price <= mb:
            action, offer = "kaufen", None
        elif mb >= 0.6 * price:            # Vinted lässt Angebote bis 40 % unter dem Preis zu
            action, offer = "angebot", float(math.floor(mb))
        else:
            action, offer = "zu teuer", None
        offer_profit = None
        if offer:
            offer_profit = value - costs.packaging - (offer + buyer_fee(offer) + costs.ship_in)
        return Estimate(value=value, profit=profit, roi=profit / buy_total if buy_total else 0.0,
                        buy_total=buy_total, fee=fee, conf=conf, level=level, ticker=t.get("id") or "",
                        name=t.get("name") or bname, family=(self.families.get(fam) or {}).get("label") or fam,
                        brand=bname, demand=demand, sell_days=sell_days, score=score, max_buy=mb, offer=offer,
                        action=action, list_price=list_price_for(value, self.offer), comps=n_comps, flags=flags,
                        offer_profit=offer_profit)

    # ---------- Preis-Check (Suche nach Modell) ----------
    def lookup(self, text: str, limit: int = 12) -> list[dict]:
        """Werte zu einem Suchtext („edwin 505“, „nike dunk low“): Kurs, Spanne, Verkäufe."""
        ws = set(_words(text))
        if not ws:
            return []
        out = []
        for t in self.tickers.values():
            name_ws = set(_words(t.get("name") or "")) | t["_w"] | set(_words(t.get("brand") or ""))
            hit = len(ws & name_ws)
            if hit == 0:
                continue
            out.append((hit / len(ws), t.get("sales_30d") or 0, t))
        out.sort(key=lambda x: (-x[0], -x[1]))
        res = []
        for share, _, t in out[:limit]:
            if share < 0.5:
                continue
            res.append({k: t.get(k) for k in ("id", "name", "kind", "brand", "fam", "kurs", "lo", "hi", "sales_30d",
                                              "hours_med", "seen_day", "demand", "chg7", "ask_med")}
                       | {"family": (self.families.get(t["fam"]) or {}).get("label") or t["fam"],
                          "list_price": list_price_for(t["kurs"], self.offer) if t.get("kurs") else None})
        return res
