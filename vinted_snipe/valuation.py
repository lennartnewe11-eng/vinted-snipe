"""Was ist ein Inserat beim Wiederverkauf wert – und wie viel Gewinn bleibt?

Grundlage sind die Marktdaten des Scanners:

* **Verkäufe** (bestätigt auf der Inseratsseite) – der beste Beleg für einen Preis,
* **Angebotspreise** aller gesehenen Inserate – viel mehr Daten, aber Angebote liegen meist über
  dem, was tatsächlich bezahlt wird. Das Verhältnis Verkaufspreis : Angebotspreis lernt das Tool
  aus den Verkäufen und rechnet Angebotspreise damit herunter.

Verglichen wird möglichst genau und nur so grob wie nötig:

1. gleiche Marke + Kategorie + Modellwort aus dem Titel (z. B. Nike · Sneaker · „dunk“),
2. gleiche Marke + Kategorie + Zustand,
3. gleiche Marke + Kategorie,
4. gleiche Marke im selben Hauptbereich (z. B. Herren),
5. ohne Marke: Kategorie + Zustand.

Als Wiederverkaufswert gilt bewusst das 40-%-Quantil, nicht der Durchschnitt: lieber etwas
vorsichtig schätzen, als mit Ausreißern Gewinne vorzutäuschen.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from .analysis import normalize

# Marken, die eigentlich keine sind – dort sagt die Marke nichts über den Preis
GENERIC_BRANDS = {
    "", "keine marke", "ohne marke", "sonstige", "andere", "autre", "autres", "altro", "otro", "other",
    "no brand", "unbranded", "handmade", "handgemacht", "fait main", "selbstgemacht", "vintage",
    "accessories", "unknown", "unbekannt", "marque inconnue", "sans marque", "senza marca", "sin marca",
    "geen merk", "bez marki", "no name", "noname",
}

# Häufig gefälscht: sehr billige Inserate dieser Marken sind eher Fakes als Schnäppchen
FAKE_PRONE = {
    "louis vuitton", "gucci", "prada", "chanel", "dior", "christian dior", "hermes", "balenciaga",
    "saint laurent", "yves saint laurent", "moncler", "canada goose", "stone island", "off white",
    "off-white", "rolex", "cartier", "burberry", "fendi", "bottega veneta", "celine", "givenchy",
    "versace", "valentino", "miu miu", "loewe", "chrome hearts", "supreme", "bape", "a bathing ape",
    "jordan", "air jordan", "yeezy", "adidas yeezy", "arcteryx", "arc teryx", "the north face",
    "ralph lauren", "polo ralph lauren", "lacoste", "nike", "apple", "dyson", "ugg", "golden goose",
    "trapstar", "corteiz", "essentials", "fear of god", "palm angels", "amiri", "dsquared2", "pandora",
}

DEFECT_RE = re.compile(
    r"\b(defekt\w*|kaputt\w*|beschadigt|broken|for parts|ersatzteil\w*|bastler\w*|casse\w*|hs|rott[oa]|"
    r"rot[oa]|pieces detachees|nur (?:karton|box|verpackung|hulle)|leere? (?:box|karton|schachtel)|"
    r"empty box|boite vide|scatola vuota|replica|replika|fake|imitation|dupe|inspired|inspiriert|"
    r"style \w+|look ?alike|ohne funktion|funktioniert nicht|ne fonctionne pas|non funziona|no funciona)\b")

# Zubehör/Teile: würden sonst nach dem Preis des eigentlichen Geräts/Artikels bewertet
ACCESSORY_RE = re.compile(
    # deutsche Wörter auch in Zusammensetzungen ("Sportarmband", "Handyhülle", "Ladekabel")
    r"(hulle|schutzfolie|panzerglas|fernbedienung|ladekabel|ladegerat|netzteil|kabel\b|halterung|armband|"
    r"ersatzteil|schnursenkel|einlegesohle|staubbeutel|schlusselanhanger|aufkleber|verpackung|schachtel|"
    r"handbuch|anleitung)"
    # andere Sprachen nur als ganze Wörter
    r"|\b(case|cover|etui|coque|custodia|funda|telecomando|telecommande|mando|remote|charger|chargeur|"
    r"caricatore|cargador|cable|cavo|adapter|adaptateur|stand|support|bracelet|strap|band|replacement|"
    r"lacets|semelles|dustbag|dust bag|keychain|porte cle|portachiavi|sticker|"
    r"poster|katalog|catalogue|manual|becco|nozzle|embout|aufsatz|tasche fur|bag for|sacoche pour)\b")

STOP = {
    "und", "the", "and", "with", "mit", "von", "for", "fur", "pour", "per", "para", "avec", "con", "sans",
    "ohne", "der", "die", "das", "les", "des", "une", "un", "uno", "una", "del", "della", "size", "taille",
    "talla", "taglia", "grosse", "gr", "maat", "rozmiar", "neu", "new", "neuf", "nuovo", "nuevo", "nieuw",
    "nowy", "etikett", "etiquette", "tag", "tags", "top", "zustand", "etat", "condizioni", "estado",
    "damen", "herren", "women", "men", "femme", "homme", "donna", "uomo", "mujer", "hombre", "dames",
    "heren", "kids", "kinder", "enfant", "bambino", "original", "authentic", "authentique", "echt",
    "vintage", "selten", "rare", "tres", "bon", "sehr", "gut", "good", "great", "perfect", "parfait",
    "perfetto", "perfecto", "schwarz", "black", "noir", "nero", "negro", "weiss", "white", "blanc", "bianco",
    "blanco", "blau", "blue", "bleu", "blu", "azul", "rot", "red", "rouge", "rosso", "rojo", "grau", "grey",
    "gray", "gris", "grigio", "grun", "green", "vert", "verde", "beige", "braun", "brown", "marron",
    "navy", "rosa", "pink", "rose", "gelb", "yellow", "jaune", "giallo", "lila", "purple", "violet",
}

CONDITION_GROUP = {
    "neu mit etikett": "neu", "neu ohne etikett": "neu", "neu": "neu",
    "sehr gut": "sehr gut", "gut": "gebraucht", "zufriedenstellend": "gebraucht",
}

MIN_SOLD = 5        # so viele Verkäufe braucht eine Vergleichsgruppe
MIN_ASK = 10        # oder so viele Angebote
SHIP_IN = 4.5       # Versand, den du als Käufer zahlst (Schätzung)


def brand_key(brand: str) -> str:
    k = normalize(brand or "").strip()
    return "" if k in GENERIC_BRANDS else k


def cond_group(cond: str) -> str:
    return CONDITION_GROUP.get(normalize(cond or "").strip(), "gebraucht")


def buyer_fee(price: float) -> float:
    """Vinted-Käuferschutz: 0,70 € + 5 % des Preises."""
    return round(0.70 + 0.05 * price, 2)


def title_tokens(title: str, brand: str = "") -> list[str]:
    """Modellwörter aus dem Titel. Zahlen zählen mit dem Wort davor: „PlayStation 4“ → „playstation4“,
    „iPhone 13“, „Air Max 90“, „Switch 2“ – sonst wären PS4 und PS5 dasselbe."""
    bwords = set(normalize(brand or "").split())
    words = re.findall(r"[a-z0-9]+", normalize(title or ""))
    out = []
    for i, w in enumerate(words):
        if w.isdigit():
            if i and len(w) <= 4 and not words[i - 1].isdigit() and len(words[i - 1]) >= 2 \
                    and words[i - 1] not in STOP:
                t = words[i - 1] + w
                if t not in out:
                    out.append(t)
            continue
        if len(w) < 3 or w in STOP or w in bwords:
            continue
        if w not in out:
            out.append(w)
    return out[:10]


def quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    i = (len(sorted_vals) - 1) * q
    lo, hi = math.floor(i), math.ceil(i)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (i - lo)


@dataclass
class Valuation:
    value: float = 0.0          # vorsichtiger Wiederverkaufswert
    median: float = 0.0
    n: int = 0
    source: str = ""            # "verkauft" | "angebote"
    level: str = ""             # Beschreibung der Vergleichsgruppe
    spread: float = 1.0         # Streuung (IQR / Median)
    p_sell: float = 0.35        # Chance, innerhalb einer Woche zu verkaufen
    p_fast: float = 0.0         # Anteil der Verkäufe innerhalb von 24 Std.
    conf: float = 0.0           # 0..1, wie belastbar die Schätzung ist
    flags: list[str] = field(default_factory=list)


class MarketIndex:
    """Preis- und Verkaufsstatistik je Vergleichsgruppe, aus den gespeicherten Marktdaten."""

    def __init__(self, cat_root: dict[int, str] | None = None):
        self.cat_root = cat_root or {}
        self.ask: dict[tuple, list[float]] = {}
        self.sold: dict[tuple, list[float]] = {}
        self.fast: dict[tuple, list[int]] = {}
        self.sell_obs: dict[tuple, list[int]] = {}    # [verkauft, geprüft] aus Nachprüfungen
        self.ratio: dict[str, float] = {}             # Verkaufs- zu Angebotspreis je Hauptbereich
        self.ratio_all = 0.85
        self.built = 0.0
        self.n_asks = 0
        self.n_sales = 0

    def root(self, cat) -> str:
        return self.cat_root.get(cat or 0, "")

    def _keys(self, b: str, cat, cond: str, tokens: list[str]) -> list[tuple]:
        keys = []
        if b:
            keys += [("bt", b, cat, t) for t in tokens]
            keys += [("bcc", b, cat, cond), ("bc", b, cat), ("br", b, self.root(cat))]
        keys += [("cc", cat, cond), ("c", cat)]
        return keys

    def build(self, asks, sales, checks, now: float) -> "MarketIndex":
        ask: dict[tuple, list[float]] = {}
        for b, cat, cond, title, price in asks:
            if not price or price <= 0:
                continue
            b = b or ""
            for k in self._keys(b, cat, cond_group(cond), title_tokens(title, b) if b else []):
                ask.setdefault(k, []).append(price)
        for v in ask.values():
            v.sort()
        sold: dict[tuple, list[float]] = {}
        fast: dict[tuple, list[int]] = {}
        ratios: dict[str, list[float]] = {}
        for s in sales:
            b = s["brand_key"] or ""
            for k in self._keys(b, s["cat"], cond_group(s["cond"]), title_tokens(s["title"], b) if b else []):
                sold.setdefault(k, []).append(s["price"])
                f = fast.setdefault(k, [0, 0])
                f[0] += 1 if (s["hours"] or 0) <= 24 else 0
                f[1] += 1
            ref = ask.get(("bc", b, s["cat"])) if b else ask.get(("cc", s["cat"], cond_group(s["cond"])))
            if ref and len(ref) >= MIN_ASK:
                ratios.setdefault(self.root(s["cat"]), []).append(s["price"] / max(1.0, quantile(ref, 0.4)))
        for v in sold.values():
            v.sort()
        obs: dict[tuple, list[int]] = {}
        for b, cat, age_h, outcome in checks:
            if outcome < 0 or age_h < 48:
                continue            # gelöscht zählt nicht; Verkaufsquote aus Prüfungen nach ≥ 2 Tagen
            b = b or ""
            for k in ([("bc", b, cat), ("br", b, self.root(cat))] if b else []) + [("c", cat), ("all",)]:
                o = obs.setdefault(k, [0, 0])
                o[0] += outcome
                o[1] += 1
        all_r = [r for rs in ratios.values() for r in rs]
        if len(all_r) >= 20:
            self.ratio_all = max(0.5, min(1.1, sorted(all_r)[len(all_r) // 2]))
        self.ratio = {k: max(0.5, min(1.1, sorted(v)[len(v) // 2])) for k, v in ratios.items() if len(v) >= 20}
        self.ask, self.sold, self.fast, self.sell_obs = ask, sold, fast, obs
        self.built, self.n_asks, self.n_sales = now, len(asks), len(sales)
        return self

    # ---------- Bewertung eines Inserats ----------
    def _best_token(self, b: str, cat, tokens: list[str]) -> str | None:
        base = self.ask.get(("bc", b, cat))
        if not base or len(base) < MIN_ASK:
            return None
        med = quantile(base, 0.5)
        best, best_score = None, 0.0
        for t in tokens:
            v = self.ask.get(("bt", b, cat, t))
            if not v or len(v) < 5 or len(v) > 0.9 * len(base):
                continue            # zu selten oder in fast jedem Titel (sagt nichts aus)
            dev = abs(math.log(max(0.5, quantile(v, 0.5)) / max(0.5, med)))
            if dev < 0.15:
                continue
            s = dev * min(1.0, len(v) / 20)
            if s > best_score:
                best, best_score = t, s
        return best

    def p_sell(self, b: str, cat) -> float:
        prior_n, p = 6.0, 0.35
        g = self.sell_obs.get(("all",))
        if g and g[1] >= 20:
            p = g[0] / g[1]
        for k in ([("c", cat), ("br", b, self.root(cat)), ("bc", b, cat)] if b else [("c", cat)]):
            o = self.sell_obs.get(k)
            if o:
                p = (o[0] + prior_n * p) / (o[1] + prior_n)
        return max(0.02, min(0.98, p))

    def value(self, title: str, brand: str, cat, cond: str) -> Valuation:
        b = brand_key(brand)
        cg = cond_group(cond)
        levels: list[tuple[tuple, str]] = []
        if b:
            t = self._best_token(b, cat, title_tokens(title, b))
            if t:
                levels.append((("bt", b, cat, t), f"{brand} mit „{t}“"))
            levels += [(("bcc", b, cat, cg), f"{brand}, Zustand {cg}"), (("bc", b, cat), f"{brand} in dieser Kategorie"),
                       (("br", b, self.root(cat)), f"{brand} in {self.root(cat) or 'allen Kategorien'}")]
        levels += [(("cc", cat, cg), f"ähnliche Artikel ohne Marke, Zustand {cg}"),
                   (("c", cat), "ähnliche Artikel ohne Marke")]
        v = Valuation()
        used = None
        for key, label in levels:
            sold = self.sold.get(key) or []
            ask = self.ask.get(key) or []
            if len(sold) >= MIN_SOLD:
                vals, v.source = sold, "verkauft"
            elif len(ask) >= MIN_ASK:
                vals, v.source = ask, "angebote"
            else:
                continue
            med = quantile(vals, 0.5)
            v.median = med
            v.value = quantile(vals, 0.4)
            v.spread = (quantile(vals, 0.75) - quantile(vals, 0.25)) / max(1.0, med)
            if v.source == "angebote":
                r = self.ratio.get(self.root(cat), self.ratio_all)
                v.value *= r
                v.median *= r
            v.n, v.level, used = len(vals), label, key[0]
            f = self.fast.get(key)
            if f and f[1] >= 3:
                v.p_fast = f[0] / f[1]
            break
        if not v.n:
            return v
        conf = min(1.0, v.n / 15) * (1 - min(0.6, v.spread / 2))
        if v.source == "angebote":
            conf *= 0.75
        if not b:
            conf *= 0.5
            v.flags.append("ohne Marke")
        if used != "bt" and ACCESSORY_RE.search(normalize(title)):
            conf *= 0.4             # vermutlich Zubehör: Vergleich mit dem Hauptartikel trügt
            v.flags.append("Zubehör?")
        if used == "br":
            conf *= 0.8             # nur Marke im Hauptbereich: Jacke und T-Shirt gemischt
        elif b and used in ("cc", "c"):
            conf *= 0.6             # Marke unbekannt im Markt: nur Kategorie-Preise
            v.flags.append("Marke noch ohne Vergleichsdaten")
        v.conf = round(conf, 3)
        v.p_sell = self.p_sell(b, cat)
        return v


def assess(item: dict, idx: MarketIndex, ship_in: float = SHIP_IN) -> dict:
    """Gewinn-Einschätzung für ein Inserat (dict mit title, brand, cat, cond, price, fee)."""
    v = idx.value(item["title"], item.get("brand") or "", item.get("cat"), item.get("cond") or "")
    price = float(item["price"])
    fee = item.get("fee")
    fee = float(fee) if fee is not None else buyer_fee(price)
    buy = price + fee + ship_in
    flags = list(v.flags)
    text = normalize(item["title"])
    if DEFECT_RE.search(text):
        flags.append("defekt/Fake-Hinweis im Titel")
    b = brand_key(item.get("brand") or "")
    if not v.n:
        return {"value": None, "profit": None, "score": None, "roi": None, "buy": round(buy, 2),
                "basis": {"text": "noch zu wenig Vergleichsdaten", "flags": flags}}
    profit = v.value - buy
    risky = False
    if v.median and price < 0.3 * v.median:
        flags.append("auffällig billig")
        risky = True
    if b in FAKE_PRONE and v.median and price < 0.45 * v.median:
        flags.append("Fälschungsrisiko")
        risky = True
    score = profit * v.conf * (0.35 + 0.65 * v.p_sell)
    if profit > 0:
        if risky:
            score *= 0.3
        if "defekt/Fake-Hinweis im Titel" in flags:
            score *= 0.1
    basis = {"text": f"{v.level}: {v.n} {'Verkäufe' if v.source == 'verkauft' else 'Angebote'}",
             "source": v.source, "n": v.n, "median": round(v.median, 2), "spread": round(v.spread, 2),
             "p_sell": round(v.p_sell, 2), "p_fast": round(v.p_fast, 2), "conf": v.conf, "flags": flags,
             "fee": round(fee, 2), "ship": ship_in}
    return {"value": round(v.value, 2), "profit": round(profit, 2), "score": round(score, 3),
            "roi": round(profit / buy, 3) if buy else None, "buy": round(buy, 2), "basis": basis}
