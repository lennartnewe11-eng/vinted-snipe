"""Börse: Kurse für Produkte und Marken, Indizes für Kategorien – aus den gesammelten Marktdaten.

Werte
-----
* **Produkte** erkennt das Tool selbst aus den Titeln: Wörter, die fast nur bei einer Marke in einer
  Kategorie vorkommen („dunk“ bei Nike-Sneakern, „501“ bei Levi's-Jeans, „airwrap“ bei Dyson),
  dazu häufige Zusätze („Dunk Low“, „Air Force 1“). Produkte mit sehr breiter Preisspanne (z. B.
  Spiele und Konsolen gemischt) werden verworfen.
* **Marken** in einer Kategorie („Nike · Sneaker“): alle Inserate der Marke dort.
* **Eigene Werte** legst du selbst an (Marke, Wörter, ausgeschlossene Wörter, Preisspanne).

Tageswerte und Kurs
-------------------
Je Wert und Tag werden die neu gesehenen Inserate (Angebotspreise) und die erkannten Verkäufe
(geschätzt bezahlt, nach Preisvorschlägen) zusammengefasst und **dauerhaft** gespeichert – auch wenn
die Inserate selbst nach der Speicherdauer gelöscht werden. Preise werden auf „sehr guter Zustand“
umgerechnet (die Faktoren lernt das Tool aus den Daten), Ausreißer fallen weg.

Der **Kurs** ist der geschätzte Verkaufspreis eines typischen Artikels in sehr gutem Zustand. Er
entsteht wie bei einem Kalman-Filter mit Glättung: Jeder Tag zählt umso stärker, je mehr Daten er
hat (Verkäufe dreifach), und jeder Tag wird mit allen Daten geschätzt – kleine Stichproben erzeugen so
keine Tagessprünge. Angebotspreise werden mit dem gemessenen Verhältnis Verkaufs-/Angebotspreis
umgerechnet. Das Band um den Kurs zeigt die Unsicherheit (95 %).

Indizes
-------
Wie ein Aktienindex: Start = 100, danach der gewichtete Durchschnitt der Kursänderungen aller
Marken-Werte einer Kategorie, eines Hauptbereichs, einer Marke oder des ganzen Markts. So
verfälscht eine andere Mischung (heute mehr teure, morgen mehr billige Inserate) den Index nicht.
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass

from .analysis import normalize
from .valuation import ACCESSORY_RE, DEFECT_RE, STOP, cond_group, paid_price, title_tokens
from .words import GROUPS, is_junk, is_kids

# Wörter, die nie ein Produkt beschreiben: Kleidungs-/Kategoriewörter, Mengen, Sprachen, Füllwörter
GENERIC = {w for g in GROUPS for w in g} | set("""
lot lots set sets bundle konvolut paket pack packs paquet sammlung collection coffret box boite scatola caja
carte cartes carta cartas card cards karte karten sammelkarten booster boosters display figur figuren figurine
figurines buch bucher livre livres libro libri book books spiel spiele jeu jeux gioco giochi game games
schuhe schuh chaussure chaussures scarpe scarpa zapatos zapatillas shoe shoes sneaker sneakers baskets basket
turnschuhe trainers boots bottes stiefel sandalen sandales sandals tasche taschen sac sacs bag bags borsa
handtasche rucksack sacoche portemonnaie geldborse wallet jacke jacken veste vestes jacket jackets coat manteau
hoodie hoodies sweat sweatshirt shirt shirts tshirt tee polo pull pullover pulli jumper cardigan gilet weste
hose hosen jeans jean pantalon pantalons pants trousers short shorts jogging jogger trainingshose kleid robe
dress rock jupe skirt top tops body bluse blouse hemd chemise kappe cap casquette mutze bonnet hat chapeau
gurtel ceinture belt uhr montre watch brille lunettes sunglasses sonnenbrille parfum perfume eau toilette
neu neuf nuovo nuevo nieuw new nouveau nouvelle neuwertig neuve wie comme come like fast kaum getragen worn porte
portato usato used gebraucht etat zustand condition size taille talla taglia grosse gr eur eu us uk fr de it en
jap eng ita fra ger esp deutsch francais english italiano original originale authentic authentique echt rare
selten rara raro homme femme damen herren men women woman man mens womens kids kid junior unisex mixte oversize
oversized ans anni jahre years year anniversary anniversaire mit avec with und and the les des une von
""".split())

# Kategorienamen, die allein nichts sagen: dann mit Oberkategorie ("Spielkonsolen › Zubehör")
GENERIC_CATS = {"zubehor", "sonstiges", "sonstige", "andere", "weitere", "accessoires", "teile", "einzelteile",
                "sonstige artikel"}

COND_DEFAULT = {"neu": 1.2, "sehr gut": 1.0, "gebraucht": 0.85}
COND_LABEL = {"neu": "neu", "sehr gut": "sehr gut", "gebraucht": "gut/zufriedenstellend"}
SPREAD_MAX = 3.5          # Produkte mit größerer Spanne (75. : 25. Perzentil) sind kein einheitliches Produkt
TRIM = 3.5                # Ausreißer: mehr als Faktor 3,5 vom Median entfernt
Q_DAY = 0.02 ** 2         # angenommene Kursbewegung pro Tag (2 %), für Filter und Glättung
SALE_WEIGHT = 3.0         # ein Verkauf zählt so viel wie drei Angebote
DISCOVER_EVERY = 6 * 3600
REFRESH_EVERY = 1800
DISCOVER_CAP = 250_000      # höchstens so viele Inserate für die Suche nach Werten
FRESH_H = 6.0             # nur Inserate, die beim ersten Sehen höchstens so alt waren, zählen als neu
ID_RATE = 140.0           # neue Vinted-Inserate (IDs) pro Sekunde, grob – wird aus den Daten gemessen


class IdClock:
    """Schätzt, wie alt ein Inserat beim ersten Sehen war – aus seiner ID.

    Vinted vergibt IDs fortlaufend (ein paar Millionen am Tag). Die höchste gesehene ID zu einem
    Zeitpunkt ist praktisch die neueste auf Vinted. Liegt die ID eines Inserats weit darunter, war es
    schon länger online. Wichtig für die Kurse: Beim Start des Scanners und in ruhigen Bereichen
    tauchen auch ältere, noch unverkaufte Inserate auf – die sind im Schnitt teurer (die günstigen
    sind längst weg) und würden die Angebotspreise nach oben verzerren."""

    def __init__(self, rows: list[tuple[float, int]]):
        self.t: list[float] = []
        self.m: list[int] = []
        top = 0
        for t, mx in sorted(rows):
            top = max(top, int(mx or 0))
            self.t.append(t)
            self.m.append(top)
        span = (self.t[-1] - self.t[0]) if self.t else 0
        rate = (self.m[-1] - self.m[0]) / span if span >= 7200 else ID_RATE
        self.rate = min(400.0, max(30.0, rate))

    def recent_rate(self, hours: float = 2.0) -> float:
        """IDs pro Sekunde in den letzten Stunden. Tagsüber kommen deutlich mehr Inserate als nachts
        (gemessen 200/s am Nachmittag gegenüber 130/s im Tagesmittel) – für Uploads pro Stunde zählt
        der aktuelle Takt, nicht der Durchschnitt."""
        if not self.t:
            return self.rate
        import bisect
        i = bisect.bisect_left(self.t, self.t[-1] - hours * 3600)
        span = self.t[-1] - self.t[i]
        if span < 1200 or self.m[-1] <= self.m[i]:
            return self.rate
        return min(400.0, max(30.0, (self.m[-1] - self.m[i]) / span))

    def age_h(self, item_id: int, first_seen: float) -> float:
        if not self.t:
            return 0.0
        import bisect
        i = bisect.bisect_right(self.t, first_seen) - 1
        top = self.m[max(0, i)]
        return max(0.0, (top - item_id) / self.rate / 3600)


def day_of(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def day_start(day: str) -> float:
    return time.mktime(time.strptime(day, "%Y-%m-%d"))


def day_add(day: str, n: int) -> str:
    return day_of(day_start(day) + n * 86400 + 3600 * 3)      # +3 Std.: Zeitumstellung


def days_between(a: str, b: str) -> int:
    return round((day_start(b) - day_start(a)) / 86400)


# ---------- Wörter ----------
def brand_words(brand: str) -> set[str]:
    """Wörter des Markennamens, auch zusammengezogen („Apple iPhone 13“ → apple, iphone13, appleiphone13 …)."""
    parts = re.findall(r"[a-z0-9]+", normalize(brand or ""))
    words = set(parts)
    for i in range(len(parts)):
        for k in range(i + 2, len(parts) + 1):
            words.add("".join(parts[i:k]))
    return {w for w in words if w}


def ticker_tokens(title: str, brand: str = "") -> list[str]:
    """Modellwörter wie in der Bewertung, ohne Markenwörter; „force“ entfällt, wenn „force1“ da ist."""
    bw = brand_words(brand)
    toks = [t for t in title_tokens(title, brand) if t not in bw]
    s = set(toks)
    return [t for t in toks if not any(o != t and o.startswith(t) and o[len(t):].isdigit() for o in s)]


def word_set(title: str, brand: str = "") -> set[str]:
    """Alle Wörter eines Titels (für eigene Werte), zusätzlich Wort+Zahl zusammengeschrieben."""
    words = re.findall(r"[a-z0-9]+", normalize(title or ""))
    out = set(words)
    for i in range(1, len(words)):
        if words[i].isdigit() and not words[i - 1].isdigit():
            out.add(words[i - 1] + words[i])
    return out


def query_words(text: str) -> list[str]:
    """Wörter eines eigenen Werts ("Air Force 1" → ["air", "force1"])."""
    words = re.findall(r"[a-z0-9]+", normalize(text or ""))
    out: list[str] = []
    for w in words:
        if w.isdigit() and out and not out[-1].isdigit():
            out[-1] += w
        else:
            out.append(w)
    return out


# ---------- Kategorien ----------
class Families:
    """Kategorie-ID → Familie (Kategoriename, Damen und Herren zusammen: „Sneaker“) und Hauptbereich."""

    def __init__(self, cats: list[dict]):
        self.by_id = {int(c["id"]): c for c in cats}
        self._cache: dict[int, tuple[str, str, str]] = {}
        self._chain: dict[int, tuple[str, ...]] = {}
        self._anc: dict[str, set[str]] | None = None

    def of(self, cat) -> tuple[str, str, str]:
        """(Schlüssel, Name, Hauptbereich)"""
        cat = int(cat or 0)
        hit = self._cache.get(cat)
        if hit:
            return hit
        c = self.by_id.get(cat)
        if not c:
            res = (str(cat), f"Kategorie {cat}", "")
        else:
            title = c["title"]
            key = normalize(title)
            parent = self.by_id.get(int(c["parent"])) if c.get("parent") is not None else None
            if key in GENERIC_CATS and parent:
                key = normalize(parent["title"]) + " › " + key
                title = f"{parent['title']} › {title}"
            res = (key, title, c["path"].split(" › ")[0])
        self._cache[cat] = res
        return res

    def chain(self, cat) -> tuple[str, ...]:
        """Familien der Oberkategorien (ohne Hauptbereich): Ein Inserat in „Stiefel › Stiefeletten“ zählt
        auch für Werte der Familie „Stiefel“ – wichtig, wenn ein Bereich aufgeteilt wurde."""
        try:
            cat = int(cat or 0)
        except (TypeError, ValueError):
            return ()
        hit = self._chain.get(cat)
        if hit is not None:
            return hit
        out, c, hops = [], self.by_id.get(cat), 0
        while c is not None and c.get("parent") is not None and hops < 8:
            c = self.by_id.get(int(c["parent"]))
            hops += 1
            if c is None or c.get("parent") is None:      # Hauptbereich (Damen, Elektronik …): nicht
                break
            out.append(self.of(c["id"])[0])
        self._chain[cat] = res = tuple(out)
        return res

    def family_ancestors(self) -> dict[str, set[str]]:
        """Familie → Familien, die über ihr liegen."""
        if self._anc is None:
            anc: dict[str, set[str]] = defaultdict(set)
            for cid in self.by_id:
                ch = self.chain(cid)
                if ch:
                    anc[self.of(cid)[0]].update(ch)
            self._anc = dict(anc)
        return self._anc


@dataclass
class Doc:
    bk: str
    brand: str
    fam: str
    root: str
    cat: int
    toks: tuple
    price: float           # auf „sehr gut“ umgerechnet
    raw: float
    cg: str
    title: str
    anc: tuple = ()        # Familien der Oberkategorien


def usable(title: str, size: str = "", price: float = 0) -> bool:
    """Für Kurse ungeeignet: Zubehör, Defektes/Fakes, Kinderartikel, Schein-Angebote."""
    nt = normalize(title or "")
    if ACCESSORY_RE.search(nt) or DEFECT_RE.search(nt):
        return False
    d = {"title": title, "size": size or "", "price": price}
    return not (is_kids(d) or is_junk(d))


def _q(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    i = (len(sorted_vals) - 1) * q
    lo, hi = math.floor(i), math.ceil(i)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (i - lo)


def trimmed(vals: list[float], center: float | None = None) -> list[float]:
    v = sorted(x for x in vals if x and x > 0)
    if not v:
        return []
    m = center or _q(v, 0.5)
    return [x for x in v if m / TRIM <= x <= m * TRIM]


# ---------- Werte finden ----------
def _best_form(forms: Counter) -> str:
    """Häufigste Schreibweise, Groß-/Kleinschreibung bevorzugt („PS4“ vor „ps4“)."""
    return max(forms, key=lambda f: (forms[f] + (0.5 if any(c.isupper() for c in f) else 0)))


def render_name(brand: str, words: list[str], surface: dict[str, Counter], order: dict[str, float],
                 joined: dict[str, Counter] | None = None, split: Counter | None = None) -> str:
    bw = brand_words(brand)
    joined, split = joined or {}, split or Counter()
    parts = []
    for w in sorted(words, key=lambda x: order.get(x, 99)):
        m = re.fullmatch(r"([a-z]+)(\d+)", w)
        alpha, digits = (m.group(1), m.group(2)) if m else (w, "")
        if alpha in bw:                       # "levis501" → "501"
            parts.append(digits or alpha)
            continue
        if digits and joined.get(w) and sum(joined[w].values()) >= split[w]:
            s = _best_form(joined[w])         # meist zusammengeschrieben: „PS4“
            parts.append(s if any(c.isupper() for c in s) else s.capitalize())
            continue
        forms = surface.get(alpha)
        s = _best_form(forms) if forms else alpha
        if (s.isupper() and len(s) > 4) or s.islower():
            s = s.capitalize() if not s.isdigit() else s
        parts.append(s + (" " + digits if digits else ""))
    return " ".join([brand] + parts).strip()


def discover(docs: list[Doc], span_days: float, existing: dict[str, dict] | None = None, min_rate: float = 3.0,
             min_n: int = 8, max_per_group: int = 12) -> list[dict]:
    """Produkte und Marken-Werte aus den Inseraten der letzten Tage.

    Ein Produkt braucht im Schnitt ``min_rate`` Inserate pro Tag (mindestens ``min_n``), eine Marke
    in einer Kategorie doppelt so viele. Bekannte Werte bleiben erhalten, solange sie Daten haben."""
    existing = existing or {}
    need = max(min_n, int(round(min_rate * max(span_days, 1.0))))
    need_brand = need * 2
    tok_brands: dict[str, Counter] = defaultdict(Counter)
    fam_tok: Counter = Counter()
    groups: dict[tuple, list[Doc]] = defaultdict(list)
    brand_n: Counter = Counter()
    for d in docs:
        groups[(d.bk, d.fam)].append(d)
        brand_n[d.bk] += 1
        for t in d.toks:
            tok_brands[t][d.bk] += 1
            fam_tok[(d.fam, t)] += 1
    bwords = set()
    for bk, n in brand_n.items():
        if n >= need:
            bwords |= brand_words(bk)

    def generic(t: str) -> bool:
        if t in GENERIC or t in STOP or t in bwords or t.isdigit() or len(t) < 3:
            return True
        c = tok_brands[t]
        tot = sum(c.values())
        return not tot or c.most_common(1)[0][1] / tot < 0.5 or len(c) >= 12

    surface: dict[str, Counter] = defaultdict(Counter)
    joined: dict[str, Counter] = defaultdict(Counter)
    split: Counter = Counter()
    order_acc: dict[str, list[float]] = defaultdict(list)
    out: list[dict] = []
    for (bk, fam), ds in groups.items():
        if len(ds) < need:
            continue
        brand = Counter(d.brand for d in ds).most_common(1)[0][0]
        fam_label = _fam_label(ds)
        cats = [c for c, _ in Counter(d.cat for d in ds).most_common(3)]
        roots = sorted({d.root for d in ds if d.root})
        base = {"brand_key": bk, "brand": brand, "family": fam, "family_label": fam_label, "cats": cats,
                "roots": roots}
        if len(ds) >= need_brand:
            p = sorted(d.price for d in ds)
            out.append({**base, "id": f"m:{bk}|{fam}", "kind": "marke", "name": f"{brand} · {fam_label}",
                        "words": [], "n": len(ds), "median": round(_q(p, 0.5), 2)})
        df = Counter(t for d in ds for t in set(d.toks))
        model = {t for t, n in df.items() if n >= need and not generic(t) and n / max(1, fam_tok[(fam, t)]) >= 0.6}
        old = [t for t in existing.values() if t.get("kind") == "produkt" and t.get("brand_key") == bk
               and t.get("family") == fam]
        if not model and not old:
            continue
        partners = {t for t, n in df.items() if n >= need and t not in GENERIC and t not in STOP and t not in bwords
                    and not t.isdigit() and len(t) >= 3}
        pairs: Counter = Counter()
        tsets = [set(d.toks) for d in ds]
        for ts in tsets:
            cand = sorted(ts & (partners | model))
            for i in range(len(cand)):
                for j in range(i + 1, len(cand)):
                    if cand[i] in model or cand[j] in model:
                        pairs[(cand[i], cand[j])] += 1
        cands = [(t,) for t in model] + [p for p, n in pairs.items() if n >= need]
        pop = {c: frozenset(i for i, ts in enumerate(tsets) if set(c) <= ts) for c in cands}
        # Einzelwort, das fast immer mit einem Zusatz steht ("force1" ~ "air force1"): Paar nehmen
        for c in [c for c in cands if len(c) == 1]:
            sup = [p for p in cands if len(p) == 2 and c[0] in p and len(pop[p]) >= 0.85 * len(pop[c])]
            if sup:
                cands.remove(c)
        # Oberbegriff, der in mehrere Produkte zerfällt ("air" → Air Max, Air Force …): weglassen
        for c in [c for c in cands if len(c) == 1]:
            subs = [p for p in cands if len(p) == 2 and c[0] in p]
            if len(subs) >= 2 and len(frozenset().union(*[pop[p] for p in subs])) >= 0.6 * len(pop[c]):
                cands.remove(c)
        # bekannte Produkte zuerst, dann die häufigsten; fast gleiche Mengen nur einmal
        known = []
        for t in old:
            w = tuple(sorted(t.get("words") or []))
            P = frozenset(i for i, ts in enumerate(tsets) if set(w) <= ts)
            if w and len(P) >= max(3, need // 3):
                known.append((w, P, t["id"]))
        chosen: list[tuple[tuple, frozenset, str | None]] = list(known)
        for c in sorted(cands, key=lambda c: -len(pop[c])):
            P = pop[c]
            if any(len(P & Q) >= 0.85 * max(len(P), len(Q)) for _, Q, _ in chosen):
                continue
            prices = sorted(ds[i].price for i in P)
            if _q(prices, 0.75) / max(0.01, _q(prices, 0.25)) > SPREAD_MAX:
                continue
            chosen.append((c, P, None))
            if len(chosen) >= max_per_group + len(known):
                break
        # Namen: häufigste Schreibweise und übliche Reihenfolge der Wörter
        need_words = {w for c, _, _ in chosen for w in c}
        by_alpha: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for w in need_words:
            mm = re.fullmatch(r"([a-z]+)(\d+)", w)
            if mm:
                by_alpha[mm.group(1)].append((w, mm.group(2)))
        for d in ds:
            raw = re.findall(r"[^\W_]+", d.title)
            norm = [normalize(x) for x in raw]
            for pos, (r, n) in enumerate(zip(raw, norm)):
                if n in need_words and re.search(r"\d$", n):
                    joined[n][r] += 1                     # zusammengeschrieben: „PS4“
                for w, dg in by_alpha.get(n, ()):
                    if pos + 1 < len(norm) and norm[pos + 1] == dg:
                        split[w] += 1                     # getrennt: „Air Force 1“
                key = re.sub(r"\d+$", "", n) or n
                if key in need_words or any(w.startswith(key) for w in need_words):
                    surface[key][re.sub(r"\d+$", "", r) or r] += 1
            for w in need_words & set(d.toks):
                alpha = re.sub(r"\d+$", "", w)
                if alpha in norm:
                    order_acc[w].append(norm.index(alpha) / max(1, len(norm)))
        order = {w: sum(v) / len(v) for w, v in order_acc.items() if v}
        for c, P, tid in chosen:
            prices = sorted(ds[i].price for i in P)
            words = sorted(c)
            out.append({**base, "id": tid or f"p:{bk}|{fam}|{'+'.join(words)}", "kind": "produkt",
                        "name": existing.get(tid, {}).get("name") if tid else None, "words": words,
                        "n": len(P), "median": round(_q(prices, 0.5), 2),
                        "spread": round(_q(prices, 0.75) / max(0.01, _q(prices, 0.25)), 2)})
            if not out[-1]["name"]:
                out[-1]["name"] = render_name(brand, words, surface, order, joined, split)
    return out


def _fam_label(ds: list[Doc]) -> str:
    return Counter(getattr(d, "fam_label", "") or d.fam for d in ds).most_common(1)[0][0]


def learn_cond_factors(docs: list[Doc], tickers: list[dict]) -> dict[str, float]:
    """Preisfaktor je Zustand im Vergleich zu „sehr gut“, aus Produkten mit genug Inseraten in beiden."""
    by: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    prods = defaultdict(list)
    for t in tickers:
        if t["kind"] == "produkt":
            prods[(t["brand_key"], t["family"])].append((t["id"], set(t["words"])))
    for d in docs:
        for tid, words in prods.get((d.bk, d.fam), ()):
            if words <= set(d.toks):
                by[tid][d.cg].append(d.raw)
    ratios: dict[str, list[float]] = defaultdict(list)
    for tid, g in by.items():
        ref = sorted(g.get("sehr gut", []))
        if len(ref) < 4:
            continue
        m = _q(ref, 0.5)
        for cg in ("neu", "gebraucht"):
            v = sorted(g.get(cg, []))
            if len(v) >= 4 and m > 0:
                ratios[cg].append(_q(v, 0.5) / m)
    out = dict(COND_DEFAULT)
    if len(ratios["neu"]) >= 8:
        out["neu"] = round(min(1.8, max(1.0, _q(sorted(ratios["neu"]), 0.5))), 3)
    if len(ratios["gebraucht"]) >= 8:
        out["gebraucht"] = round(min(1.0, max(0.5, _q(sorted(ratios["gebraucht"]), 0.5))), 3)
    return out


# ---------- Zuordnung Inserat → Werte ----------
class Matcher:
    def __init__(self, tickers: list[dict]):
        self.exact: dict[tuple, list[dict]] = defaultdict(list)
        self.custom: list[dict] = []
        for t in tickers:
            if t["kind"] == "eigen":
                t = {**t, "_w": set(t.get("words") or []), "_x": set(t.get("excl") or []),
                     "_f": set(t.get("families") or [])}
                self.custom.append(t)
            else:
                self.exact[(t["brand_key"], t["family"])].append({**t, "_w": set(t.get("words") or [])})

    def match_doc(self, d: Doc) -> list[str]:
        return self.match(d.bk, d.fam, d.toks, d.title, d.brand, d.raw, d.anc)

    def match(self, bk: str, fam: str, toks, title: str, brand: str, raw_price: float, anc=()) -> list[str]:
        """Werte, zu denen ein Inserat gehört. ``anc``: Familien der Oberkategorien – so bekommen Werte
        eines aufgeteilten Bereichs weiter die Inserate aus den Unterkategorien."""
        out = []
        ts = None
        for f in (fam, *anc):
            for t in self.exact.get((bk, f), ()):
                if t["kind"] == "marke":
                    out.append(t["id"])
                else:
                    if ts is None:
                        ts = set(toks)
                    if t["_w"] <= ts:
                        out.append(t["id"])
        if self.custom:
            ws = None
            for t in self.custom:
                if t.get("brand_key") and t["brand_key"] != bk:
                    continue
                if t["_f"] and fam not in t["_f"] and not t["_f"].intersection(anc):
                    continue
                if t.get("price_min") and raw_price < t["price_min"]:
                    continue
                if t.get("price_max") and raw_price > t["price_max"]:
                    continue
                if ws is None:
                    ws = word_set(title, brand)
                if t["_w"] <= ws and not (t["_x"] & ws):
                    out.append(t["id"])
        return out


# ---------- Kurs und Indizes ----------
def kurs_series(ticks: list[dict], ratio: float = 0.85, sd_default: float = 0.45) -> list[dict]:
    """Kurs je Tag aus den Tageswerten (nach Tag sortiert). Siehe Modulbeschreibung.

    Vorwärts ein Kalman-Filter (lokales Niveau in Log-Preisen), danach rückwärts geglättet
    (Rauch-Tung-Striebel): jeder Tag wird mit allen Daten geschätzt. So erzeugen kleine Stichproben
    keine Tagessprünge, und Veränderungen zeigen echte Verschiebungen des Preisniveaus."""
    rows = []
    for r in ticks:
        obs = []
        if r.get("n_new") and r.get("ask_med"):
            obs.append((math.log(r["ask_med"] * ratio), float(r["n_new"])))
        if r.get("n_sold") and r.get("sold_med"):
            obs.append((math.log(r["sold_med"]), SALE_WEIGHT * r["n_sold"]))
        if not obs:
            continue
        w = sum(o[1] for o in obs)
        w_sales = SALE_WEIGHT * r["n_sold"] if r.get("n_sold") and r.get("sold_med") else 0.0
        y = sum(o[0] * o[1] for o in obs) / w
        if r.get("ask_p25") and r.get("ask_p75") and r["ask_p25"] > 0:
            sd = math.log(r["ask_p75"] / r["ask_p25"]) / 1.349
        else:
            sd = sd_default
        sd = min(1.0, max(0.15, sd))
        rows.append((r, y, sd * sd / w, w, w_sales))
    n = len(rows)
    if not n:
        return []
    xf, pf, xp, pp = [0.0] * n, [0.0] * n, [0.0] * n, [0.0] * n
    for i, (r, y, R, _, _) in enumerate(rows):
        if i == 0:
            xp[i], pp[i] = y, 1.0                       # ohne Vorwissen
        else:
            dt = max(1, days_between(rows[i - 1][0]["day"], r["day"]))
            xp[i], pp[i] = xf[i - 1], pf[i - 1] + Q_DAY * dt
        k = pp[i] / (pp[i] + R)
        xf[i] = xp[i] + k * (y - xp[i])
        pf[i] = pp[i] * (1 - k)
    xs, ps = xf[:], pf[:]
    for i in range(n - 2, -1, -1):
        c = pf[i] / pp[i + 1]
        xs[i] = xf[i] + c * (xs[i + 1] - xp[i + 1])
        ps[i] = max(1e-6, pf[i] + c * c * (ps[i + 1] - pp[i + 1]))
    out: list[dict] = []
    for i, (r, _, _, w, w_sales) in enumerate(rows):
        sd = math.sqrt(ps[i])
        out.append({"day": r["day"], "kurs": round(math.exp(xs[i]), 2), "lo": round(math.exp(xs[i] - 1.96 * sd), 2),
                    "hi": round(math.exp(xs[i] + 1.96 * sd), 2), "n_new": r.get("n_new") or 0,
                    "n_sold": r.get("n_sold") or 0, "ask_med": r.get("ask_med"), "ask_p25": r.get("ask_p25"),
                    "ask_p75": r.get("ask_p75"), "sold_med": r.get("sold_med"), "hours_med": r.get("hours_med"),
                    "sales_share": round(w_sales / w, 2)})
    return out


def change(series: list[dict], days: int, key: str = "kurs") -> float | None:
    """Veränderung zum Stand vor ``days`` Tagen (letzter Wert an oder vor diesem Tag)."""
    if len(series) < 2:
        return None
    last = series[-1]
    target = day_add(last["day"], -days)
    ref = None
    for p in series[:-1]:
        if p["day"] <= target:
            ref = p
    if ref is None or not ref.get(key):
        return None
    return round(last[key] / ref[key] - 1, 4)


def index_series(members: dict[str, list[dict]], weights: dict[str, float]) -> list[dict]:
    """Verketteter Index (Start 100): je Tag der gewichtete Durchschnitt der Kursänderungen."""
    by_day: dict[str, dict[str, float]] = defaultdict(dict)
    for tid, ser in members.items():
        for p in ser:
            by_day[p["day"]][tid] = p["kurs"]
    level, last, out = 100.0, {}, []
    for d in sorted(by_day):
        num = den = 0.0
        n = 0
        for tid, k in by_day[d].items():
            if tid in last and last[tid] > 0 and k > 0:
                w = weights.get(tid, 1.0)
                num += w * math.log(k / last[tid])
                den += w
                n += 1
            last[tid] = k
        if den > 0:
            level *= math.exp(num / den)
        out.append({"day": d, "kurs": round(level, 2), "n": n, "members": len(by_day[d])})
    return out


# ---------- Die Börse ----------
class Boerse:
    def __init__(self, store, cats=None, offer=lambda: "auto", ratio=lambda: 0.85, host=lambda: "www.vinted.de",
                 ship=lambda: 4.5, floor=lambda: 0):
        self.store = store
        self._cats = cats                    # Funktion → Kategorienliste
        self.offer, self.ratio, self.host, self.ship = offer, ratio, host, ship
        self.floor = floor                   # Mindestpreis des Scanners: darunter sieht er nichts
        self.families: Families | None = None
        self.lock = threading.Lock()
        self._cache: tuple[float, dict] | None = None
        self.last_refresh = 0.0
        self.status: dict = store.get_setting("boerse_status") or {}

    # -- Grundlagen --
    def fam(self) -> Families:
        if self.families is None or (not self.families.by_id and self._cats and self._cats()):
            self.families = Families(self._cats() if self._cats else [])
        return self.families

    def cond(self) -> dict[str, float]:
        return {**COND_DEFAULT, **(self.store.get_setting("boerse_cond") or {})}

    def doc(self, row, cond: dict[str, float], nobrand: bool = False) -> Doc | None:
        """row: (id, title, brand, brand_key, cat, cond, price, size). Ohne Marke nur mit ``nobrand``
        (für eigene Werte ohne Marke)."""
        _, title, brand, bk, cat, cnd, price, size = row
        if (not bk and not nobrand) or not price or price <= 0 or not usable(title, size, price):
            return None
        fam, label, root = self.fam().of(cat)
        cg = cond_group(cnd)
        d = Doc(bk or "", brand or bk or "", fam, root, int(cat or 0), tuple(ticker_tokens(title, brand)),
                price / cond.get(cg, 1.0), price, cg, title, self.fam().chain(cat))
        d.fam_label = label
        return d

    # -- regelmäßig: Werte finden, Tageswerte schreiben --
    def refresh(self, now: float | None = None, force_discover: bool = False) -> dict:
        now = now or time.time()
        with self.lock:
            t0 = time.time()
            if force_discover or now - (self.status.get("discovered") or 0) > DISCOVER_EVERY \
                    or not self.store.tickers():
                self.discover(now)
            days = self.aggregate(now)
            self.status.update({"refreshed": now, "days_done": days, "took": round(time.time() - t0, 1)})
            self.store.set_setting("boerse_status", self.status)
            self._cache = None
            self.last_refresh = now
        return self.status

    def discover(self, now: float) -> int:
        since = now - 3 * 86400
        # bei sehr vielen Daten nur die neuesten (Speicher und Rechenzeit bleiben begrenzt)
        n = self.store.query("SELECT COUNT(*) FROM items WHERE first_seen >= ? AND brand_key != ''", since)[0][0]
        if n > DISCOVER_CAP:
            since = self.store.query("SELECT first_seen FROM items WHERE first_seen >= ? AND brand_key != '' "
                                     "ORDER BY first_seen DESC LIMIT 1 OFFSET ?", since, DISCOVER_CAP)[0][0]
        rows = self.store.query("SELECT id, title, brand, brand_key, cat, cond, price_first, size, first_seen "
                                "FROM items WHERE first_seen >= ? AND brand_key != ''", since)
        if not rows:
            return 0
        first = self.store.query("SELECT MIN(first_seen) FROM items WHERE first_seen >= ?", since)[0][0] or now
        cond = self.cond()
        clock = self.id_clock()
        # nur frisch eingestellte Inserate: ältere (z. B. beim Start gesehen) sind teurer und verzerren
        docs = [d for d in (self.doc(tuple(r)[:8], cond) for r in rows if clock.age_h(r[0], r[8]) <= FRESH_H) if d]
        del rows
        existing = {t["id"]: t for t in self.store.tickers()}
        found = discover(docs, (now - first) / 86400, existing)
        floor = float(self.floor() or 0)
        if floor:
            # Der Scanner sieht nichts unter seinem Mindestpreis: sehr billige Werte wären verzerrt
            found = [t for t in found if t["id"] in existing or (t.get("median") or 0) >= 1.5 * floor]
        factors = learn_cond_factors(docs, found)
        self.store.set_setting("boerse_cond", factors)
        self.store.upsert_tickers(found, now)
        self.status["discovered"] = now
        self.status["n_found"] = len(found)
        return len(found)

    def aggregate(self, now: float) -> list[str]:
        """Tageswerte für alle Tage seit dem letzten abgeschlossenen Tag neu berechnen."""
        tickers = self.store.tickers()
        if not tickers:
            return []
        final = self.store.get_setting("boerse_final_day") or ""
        first_item = self.store.query("SELECT MIN(first_seen) FROM items")[0][0]
        today = day_of(now)
        start = day_of(first_item) if first_item else today
        if final and final >= start:
            start = day_add(final, 1)
        days = []
        d = start
        while d <= today:
            # Tage, deren Inserate schon teilweise gelöscht sind, nicht mit Teildaten überschreiben
            if not first_item or day_start(d) >= first_item - 60 or not self.store.has_ticks_day(d):
                days.append(d)
            d = day_add(d, 1)
        matcher = Matcher(tickers)
        cond = self.cond()
        offer = self.offer()
        clock = self.id_clock()
        for d in days:
            self._aggregate_day(d, matcher, cond, offer, clock)
        # Verkäufe älterer Tage (Inserate schon gelöscht): einmalig für neue Werte nachtragen
        self._backfill_sales(tickers, matcher, cond, offer, start)
        # abgeschlossen: alles vor gestern (die Inserate dafür sind noch gespeichert)
        done = day_add(today, -2)
        if done > final:
            self.store.set_setting("boerse_final_day", done)
        return days

    def id_clock(self) -> IdClock:
        return IdClock([(r[0] * 600.0, r[1]) for r in self.store.query(
            "SELECT CAST(first_seen / 600 AS INTEGER), MAX(id) FROM items GROUP BY 1")])

    def _aggregate_day(self, day: str, matcher: Matcher, cond: dict, offer, clock: IdClock | None = None) -> None:
        t0, t1 = day_start(day), day_start(day_add(day, 1))
        clock = clock or self.id_clock()
        asks: dict[str, list[float]] = defaultdict(list)
        nobrand = any(not t.get("brand_key") for t in matcher.custom)
        for r in self.store.query("SELECT id, title, brand, brand_key, cat, cond, price_first, size, first_seen "
                                  "FROM items WHERE first_seen >= ? AND first_seen < ?"
                                  + ("" if nobrand else " AND brand_key != ''"), t0, t1):
            if clock.age_h(r[0], r[8]) > FRESH_H:
                continue                    # älteres Inserat (z. B. beim Start gesehen): verzerrt die Preise
            d = self.doc(tuple(r)[:8], cond, nobrand)
            if d:
                for tid in matcher.match_doc(d):
                    asks[tid].append(d.price)
        sold, hours = self._sales(t0, t1, matcher, cond, offer)
        rows = []
        for tid in set(asks) | set(sold):
            a = trimmed(asks.get(tid, []))
            center = _q(a, 0.5) if len(a) >= 3 else None
            s = trimmed(sold.get(tid, []), center)
            h = sorted(hours.get(tid, []))
            rows.append((tid, day, len(a), _r(_q(a, 0.5)) if a else None, _r(_q(a, 0.25)) if a else None,
                         _r(_q(a, 0.75)) if a else None, len(s), _r(_q(s, 0.5)) if s else None,
                         _r(_q(h, 0.5)) if h else None))
        self.store.put_ticks(day, rows)

    def _sales(self, t0, t1, matcher, cond, offer):
        sold: dict[str, list[float]] = defaultdict(list)
        hours: dict[str, list[float]] = defaultdict(list)
        nobrand = any(not t.get("brand_key") for t in matcher.custom)
        for r in self.store.query("SELECT id, title, brand, brand_key, cat, cond, price, size, hours FROM sales "
                                  "WHERE ts >= ? AND ts < ?" + ("" if nobrand else " AND brand_key != ''"), t0, t1):
            d = self.doc(tuple(r)[:8], cond, nobrand)
            if not d:
                continue
            paid = paid_price(d.raw, offer) / cond.get(d.cg, 1.0)
            for tid in matcher.match_doc(d):
                sold[tid].append(paid)
                if r[8] is not None:
                    hours[tid].append(r[8])
        return sold, hours

    def _backfill_sales(self, tickers, matcher, cond, offer, before_day: str) -> None:
        new = [t for t in tickers if not t.get("backfilled")]
        if not new:
            return
        first_sale = self.store.query("SELECT MIN(ts) FROM sales")[0][0]
        if first_sale:
            m = Matcher(new)
            d = day_of(first_sale)
            have = self.store.tick_keys([t["id"] for t in new])
            while d < before_day:
                sold, hours = self._sales(day_start(d), day_start(day_add(d, 1)), m, cond, offer)
                rows = []
                for tid, vals in sold.items():
                    if (tid, d) in have:
                        continue
                    s = trimmed(vals)
                    h = sorted(hours.get(tid, []))
                    rows.append((tid, d, 0, None, None, None, len(s), _r(_q(s, 0.5)) if s else None,
                                 _r(_q(h, 0.5)) if h else None))
                self.store.put_ticks(d, rows, replace=False)
                d = day_add(d, 1)
        self.store.mark_backfilled([t["id"] for t in new])

    # -- Abfragen für die Oberfläche --
    def overview(self) -> dict:
        now = time.time()
        if self._cache and now - self._cache[0] < 300:
            return self._cache[1]
        tickers = self.store.tickers()
        ticks = self.store.ticks_all()
        ratio = self.ratio()
        today = day_of(now)
        rows, series = [], {}
        for t in tickers:
            ser = kurs_series(ticks.get(t["id"], []), ratio)
            if not ser:
                continue
            series[t["id"]] = ser
            rows.append(self._row(t, ser, today))
        indices = self._indices(tickers, series, rows)
        hidden = {t["id"] for t in tickers if t.get("hidden")}
        rows = [r for r in rows if r["id"] not in hidden]
        data_days = len({p["day"] for s in series.values() for p in s})
        out = {"tickers": rows, "indices": indices, "days": data_days, "cond": self.cond(),
               "ratio": round(ratio, 3), "status": self.status, "generated": now,
               "first_day": min((s[0]["day"] for s in series.values()), default=None)}
        self._cache = (now, out)
        return out

    def _row(self, t: dict, ser: list[dict], today: str) -> dict:
        last = ser[-1]
        week = [p for p in ser if p["day"] > day_add(today, -7)]
        month = [p for p in ser if p["day"] > day_add(today, -30)]
        hrs = sorted(p["hours_med"] for p in month if p.get("hours_med") is not None)
        seen_days = max(1, len({p["day"] for p in week}))
        return {"id": t["id"], "kind": t["kind"], "name": t["name"], "family": t.get("family_label") or t.get("family"),
                "roots": t.get("roots") or [], "brand": t.get("brand") or "", "pinned": bool(t.get("pinned")),
                "kurs": last["kurs"], "lo": last["lo"], "hi": last["hi"], "day": last["day"],
                "chg1": change(ser, 1), "chg7": change(ser, 7), "chg30": change(ser, 30),
                "ask_med": last.get("ask_med"), "ask_p25": last.get("ask_p25"), "ask_p75": last.get("ask_p75"),
                "seen_day": round(sum(p["n_new"] for p in week) / seen_days, 1),
                "sales_7d": sum(p["n_sold"] for p in week), "sales_30d": sum(p["n_sold"] for p in month),
                "hours_med": hrs[len(hrs) // 2] if hrs else None,
                "turnover": round(sum(p["n_new"] + SALE_WEIGHT * p["n_sold"] for p in month) * last["kurs"], 0),
                "n_days": len(ser), "spark": [p["kurs"] for p in ser[-30:]]}

    def _handover(self, brands: list[dict], series: dict) -> dict[str, list[dict]]:
        """Nach dem Aufteilen eines Bereichs bekommt z. B. „PlayStation · Videospiele & Konsolen“ weiter
        alle Inserate, dazu entstehen Werte wie „PlayStation · Spielkonsolen“. Im Index zählt der Wert
        der Oberkategorie deshalb nur bis zum ersten Tag der Unterkategorie-Werte derselben Marke –
        sonst zählten diese Inserate doppelt."""
        anc = self.fam().family_ancestors()
        by_brand: dict[str, list[dict]] = defaultdict(list)
        for t in brands:
            by_brand[t["brand_key"]].append(t)
        out = {t["id"]: series[t["id"]] for t in brands}
        for ts in by_brand.values():
            if len(ts) < 2:
                continue
            for p in ts:
                starts = [series[c["id"]][0]["day"] for c in ts
                          if c is not p and p["family"] in anc.get(c["family"], ()) and series.get(c["id"])]
                if starts:
                    out[p["id"]] = [x for x in series[p["id"]] if x["day"] < min(starts)]
        return out

    def _indices(self, tickers: list[dict], series: dict, rows: list[dict]) -> list[dict]:
        brands = [t for t in tickers if t["kind"] == "marke" and t["id"] in series]
        turnover = {r["id"]: max(1.0, r["turnover"]) for r in rows}
        members = self._handover(brands, series)
        anc = self.fam().family_ancestors()
        groups: dict[str, dict] = {"i:alle": {"name": "Vinted gesamt", "kind": "gesamt", "m": []}}
        labels = {t["family"]: t.get("family_label") or t["family"] for t in brands}
        for t in brands:
            groups["i:alle"]["m"].append(t["id"])
            for root in t.get("roots") or []:
                groups.setdefault(f"i:root:{root}", {"name": root, "kind": "bereich", "m": []})["m"].append(t["id"])
            for f in (t["family"], *[a for a in anc.get(t["family"], ()) if a in labels]):
                groups.setdefault(f"i:fam:{f}", {"name": labels.get(f, f), "kind": "kategorie",
                                                 "m": []})["m"].append(t["id"])
            groups.setdefault(f"i:brand:{t['brand_key']}", {"name": t.get("brand") or t["brand_key"],
                                                            "kind": "marke", "m": []})["m"].append(t["id"])
        out = []
        today = day_of(time.time())
        for gid, g in groups.items():
            need = 2 if g["kind"] == "marke" else 3
            if len(g["m"]) < need:
                continue
            ser = index_series({m: members[m] for m in g["m"]}, turnover)
            if not ser:
                continue
            month = [p for p in ser if p["day"] > day_add(today, -30)]
            out.append({"id": gid, "name": g["name"], "kind": g["kind"], "level": ser[-1]["kurs"],
                        "chg1": change(ser, 1), "chg7": change(ser, 7), "chg30": change(ser, 30),
                        "members": len(g["m"]), "spark": [p["kurs"] for p in month],
                        "weight": round(sum(turnover.get(m, 0) for m in g["m"]), 0)})
        order = {"gesamt": 0, "bereich": 1, "kategorie": 2, "marke": 3}
        out.sort(key=lambda x: (order[x["kind"]], -x["weight"]))
        return out

    def detail(self, tid: str) -> dict:
        if tid.startswith("i:"):
            return self._index_detail(tid)
        t = self.store.ticker(tid)
        if not t:
            raise ValueError("Wert nicht gefunden")
        ticks = self.store.ticks_all([tid]).get(tid, [])
        ser = kurs_series(ticks, self.ratio())
        kurs = ser[-1]["kurs"] if ser else None
        cond = self.cond()
        host = self.host()
        m = Matcher([t])
        sales, offers = [], []
        brand_filter = t.get("brand_key") or None
        q = ("SELECT id, title, brand, brand_key, cat, cond, price, size, hours, ts, list_price FROM sales "
             + ("WHERE brand_key = ? " if brand_filter else "WHERE 1=1 ") + "ORDER BY ts DESC LIMIT 4000")
        for r in self.store.query(q, *([brand_filter] if brand_filter else [])):
            d = self.doc(tuple(r)[:8], cond, nobrand=True)
            if d and m.match_doc(d):
                sales.append({"id": r[0], "title": r[1], "price": r[6], "paid": paid_price(r[6], self.offer()),
                              "cond": r[5], "size": r[7], "hours": r[8], "ts": r[9], "list_price": r[10],
                              "url": f"https://{host}/items/{r[0]}"})
                if len(sales) >= 40:
                    break
        if kurs:
            since = time.time() - 3 * 86400
            q = ("SELECT id, title, brand, brand_key, cat, cond, price, size, fee, image, first_seen, profit FROM items "
                 "WHERE status = 'aktiv' AND first_seen >= ? " + ("AND brand_key = ? " if brand_filter else "")
                 + "ORDER BY first_seen DESC LIMIT 20000")
            ship = self.ship()
            for r in self.store.query(q, since, *([brand_filter] if brand_filter else [])):
                d = self.doc(tuple(r)[:8], cond, nobrand=True)
                if not d or not m.match_doc(d):
                    continue
                fair = kurs * cond.get(d.cg, 1.0)          # Kurs im Zustand dieses Inserats
                buy = r[6] + (r[8] or 0) + ship
                if fair * 0.4 <= r[6] < fair * 0.85:      # noch billiger: meist anderes Produkt oder Fake
                    offers.append({"id": r[0], "title": r[1], "price": r[6], "buy": round(buy, 2), "cond": r[5],
                                   "size": r[7], "image": r[9], "age_min": round((time.time() - r[10]) / 60),
                                   "fair": round(fair, 2), "below": round(1 - r[6] / fair, 3),
                                   "url": f"https://{host}/items/{r[0]}"})
            offers.sort(key=lambda o: -o["below"])
        row = self._row(t, ser, day_of(time.time())) if ser else None
        return {"ticker": {k: v for k, v in t.items() if not k.startswith("_")}, "row": row, "series": ser,
                "sales": sales, "offers": offers[:24], "cond": cond, "cond_label": COND_LABEL}

    def _index_detail(self, gid: str) -> dict:
        ov = self.overview()
        idx = next((i for i in ov["indices"] if i["id"] == gid), None)
        if not idx:
            raise ValueError("Index nicht gefunden")
        tickers = {t["id"]: t for t in self.store.tickers()}
        kind, _, key = gid[2:].partition(":")
        anc = self.fam().family_ancestors()
        members = []
        for t in tickers.values():
            if t["kind"] != "marke":
                continue
            if (kind == "alle" or (kind == "root" and key in (t.get("roots") or []))
                    or (kind == "fam" and (t["family"] == key or key in anc.get(t["family"], ())))
                    or (kind == "brand" and t["brand_key"] == key)):
                members.append(t["id"])
        ticks = self.store.ticks_all(members)
        ratio = self.ratio()
        series = {m: kurs_series(ticks.get(m, []), ratio) for m in members}
        series = {m: s for m, s in series.items() if s}
        rows = [dict(r) for r in ov["tickers"] if r["id"] in series]
        turnover = {r["id"]: max(1.0, r["turnover"]) for r in rows}
        ser = index_series(self._handover([tickers[m] for m in series], series), turnover)
        tot = sum(turnover.values()) or 1
        rows.sort(key=lambda r: -turnover[r["id"]])
        for r in rows:
            r["weight"] = round(turnover[r["id"]] / tot, 4)
        return {"index": idx, "series": ser, "members": rows[:60]}

    def family_list(self) -> list[dict]:
        """Kategorie-Familien (für eigene Werte): Schlüssel, Name, Hauptbereiche."""
        if getattr(self, "_fams", None) is not None:
            return self._fams
        fam = self.fam()
        out: dict[str, dict] = {}
        for cid in fam.by_id:
            key, label, root = fam.of(cid)
            if not root:
                continue
            e = out.setdefault(key, {"key": key, "label": label, "roots": set()})
            e["roots"].add(root)
        res = sorted(({**e, "roots": sorted(e["roots"])} for e in out.values()), key=lambda e: e["label"].lower())
        if res:
            self._fams = res
        return res

    # -- eigene Werte, Merkliste --
    def save_custom(self, spec: dict) -> dict:
        name = str(spec.get("name") or "").strip()
        words = query_words(spec.get("words") or "")
        if not words:
            raise ValueError("Bitte mindestens ein Wort angeben, das im Titel vorkommen muss.")
        brand = str(spec.get("brand") or "").strip()
        from .valuation import brand_key
        bk = brand_key(brand)
        fams = [normalize(f).strip() for f in (spec.get("families") or []) if str(f).strip()]
        labels = [str(x) for x in (spec.get("family_labels") or []) if str(x).strip()] or list(spec.get("families") or [])
        tid = spec.get("id") or f"e:{uuid.uuid4().hex[:10]}"
        if not str(tid).startswith("e:"):
            raise ValueError("Nur eigene Werte lassen sich bearbeiten.")
        # Kategorien für die gezielte Abfrage: die der gewählten Familien, die meistgescannten zuerst
        cats = [int(c) for c in (spec.get("cats") or []) if str(c).isdigit()]
        fam = self.fam()
        if not cats and fams:
            want = set(fams)
            cand = [cid for cid in fam.by_id if fam.of(cid)[0] in want]
            if cand:
                cnt = {r[0]: r[1] for r in self.store.query(
                    f"SELECT cat, COUNT(*) FROM items WHERE cat IN ({','.join('?' * len(cand))}) GROUP BY cat", *cand)}
                cats = sorted(cand, key=lambda c: -cnt.get(c, 0))[:6]
        roots = sorted({fam.of(c)[2] for c in cats if fam.of(c)[2]})
        typed = [w for w in re.split(r"[\s,;]+", str(spec.get("words") or "")) if w]   # wie eingegeben
        auto = " ".join([brand] + [w if any(c.isupper() for c in w) else w.capitalize() for w in typed]).strip()
        t = {"id": tid, "kind": "eigen", "name": name or auto,
             "brand_key": bk, "brand": brand, "family": "", "family_label": ", ".join(labels),
             "families": fams, "words": words, "excl": query_words(spec.get("excl") or ""),
             "price_min": _num(spec.get("price_min")), "price_max": _num(spec.get("price_max")),
             "cats": cats, "roots": roots, "pinned": 1, "n": 0, "median": None}
        self.store.upsert_tickers([t], time.time(), custom=True)
        self.store.delete_ticks(tid)                 # neu berechnen (Kriterien können sich geändert haben)
        self.store.mark_backfilled([tid], False)
        self._cache = None
        threading.Thread(target=self._recompute_one, args=(tid,), daemon=True).start()
        return t

    def _recompute_one(self, tid: str) -> None:
        with self.lock:
            t = self.store.ticker(tid)
            if not t:
                return
            m = Matcher([t])
            cond, offer = self.cond(), self.offer()
            clock = self.id_clock()
            first = self.store.query("SELECT MIN(first_seen) FROM items")[0][0]
            if first:
                d, today = day_of(first), day_of(time.time())
                while d <= today:
                    t0, t1 = day_start(d), day_start(day_add(d, 1))
                    asks = []
                    for r in self.store.query("SELECT id, title, brand, brand_key, cat, cond, price_first, size, "
                                              "first_seen FROM items WHERE first_seen >= ? AND first_seen < ?", t0, t1):
                        if clock.age_h(r[0], r[8]) > FRESH_H:
                            continue
                        dd = self.doc(tuple(r)[:8], cond, nobrand=True)
                        if dd and m.match_doc(dd):
                            asks.append(dd.price)
                    sold, hours = self._sales(t0, t1, m, cond, offer)
                    a = trimmed(asks)
                    s = trimmed(sold.get(tid, []), _q(a, 0.5) if len(a) >= 3 else None)
                    h = sorted(hours.get(tid, []))
                    if a or s:
                        self.store.put_ticks(d, [(tid, d, len(a), _r(_q(a, 0.5)) if a else None,
                                                  _r(_q(a, 0.25)) if a else None, _r(_q(a, 0.75)) if a else None,
                                                  len(s), _r(_q(s, 0.5)) if s else None, _r(_q(h, 0.5)) if h else None)],
                                             replace=True, only=[tid])
                    d = day_add(d, 1)
            self._backfill_sales([t], m, cond, offer, day_of(first) if first else day_of(time.time()))
            self._cache = None

    def delete(self, tid: str) -> None:
        t = self.store.ticker(tid)
        if not t:
            return
        if t["kind"] == "eigen":
            self.store.delete_ticker(tid)
        else:
            self.store.set_ticker(tid, hidden=1, pinned=0)
        self._cache = None

    def pin(self, tid: str, on: bool) -> None:
        self.store.set_ticker(tid, pinned=1 if on else 0)
        self._cache = None

    def watch_list(self, auto: int = 25, now: float | None = None) -> list[dict]:
        """Werte für gezielte Abfragen: Merkliste und die umsatzstärksten Produkte."""
        tickers = [t for t in self.store.tickers() if not t.get("hidden")]
        pinned = [t for t in tickers if t.get("pinned")]
        ov = self._cache[1] if self._cache else None
        top: list[dict] = []
        if ov:
            by = {t["id"]: t for t in tickers}
            for r in sorted(ov["tickers"], key=lambda r: -r["turnover"]):
                t = by.get(r["id"])
                if t and t["kind"] == "produkt" and not t.get("pinned"):
                    top.append(t)
                if len(top) >= auto:
                    break
        else:
            top = sorted((t for t in tickers if t["kind"] == "produkt" and not t.get("pinned")),
                         key=lambda t: -(t.get("n") or 0) * (t.get("median") or 0))[:auto]
        return pinned[:100] + top

    def query_text(self, t: dict) -> str:
        """Suchtext für Vinted: Modellwörter in der Reihenfolge des Namens (Zahlen wieder getrennt:
        „force1“ → „force 1“)."""
        toks = re.findall(r"[a-z0-9]+", normalize(t.get("name") or ""))
        flat = "".join(toks)
        words = sorted(t.get("words") or [], key=lambda w: flat.find(w) if w and flat.find(w) >= 0 else 10 ** 6)
        # wie im Namen geschrieben: „PS4“ bleibt zusammen, „Air Force 1“ getrennt
        words = [w if w in toks else re.sub(r"(?<=[a-z])(\d+)$", r" \1", w) for w in words]
        bw = brand_words(t.get("brand") or "")
        words = [" ".join(p for p in w.split() if p not in bw) or w for w in words]
        return " ".join(words).strip()


def _r(v):
    return None if v is None else round(v, 2)


def _num(v):
    try:
        f = float(v)
        return f if f > 0 else None
    except (TypeError, ValueError):
        return None
