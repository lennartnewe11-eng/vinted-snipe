"""Was ist ein Inserat beim Wiederverkauf wert – und wie viel Gewinn bleibt?

Grundlage sind die Marktdaten des Scanners:

* **Verkäufe** (bestätigt auf der Inseratsseite) – der beste Beleg für einen Preis,
* **Angebotspreise** aller gesehenen Inserate – viel mehr Daten, aber Angebote liegen meist über
  dem, was tatsächlich bezahlt wird. Das Verhältnis Verkaufspreis : Angebotspreis lernt das Tool
  aus den Verkäufen und rechnet Angebotspreise damit herunter.
* **Preisvorschläge:** Auf der Inseratsseite eines verkauften Artikels steht der zuletzt angezeigte
  Preis, nicht der bezahlte. Viele Verkäufe gehen aber über Preisvorschläge darunter weg. Davon
  wird der übliche Abschlag abgezogen (``paid_price``), bevor Verkäufe in die Bewertung eingehen.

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
from array import array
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

# Preisvorschläge: Bei Vinted gehen viele Verkäufe unter dem angezeigten Preis weg (Käufer schlagen
# einen Preis vor, Verkäufer schicken Interessenten Angebote). Den bezahlten Preis zeigt Vinted nicht.
# Grundlage: Auswertung von 198.697 Einzelverkäufen (Bleam, 21.8.–20.10.2026) – je Preisstufe der
# Anteil der Verkäufe mit Rabatt und der übliche Rabatt. Der übliche Rabatt gilt für die rabattierten
# Verkäufe; über alle Verkäufe gerechnet ist der erwartete Abschlag daher Anteil × Rabatt (11–15 %).
OFFER_BANDS = (       # (Mitte der Preisstufe in €, Anteil mit Rabatt, üblicher Rabatt)
    (5.0, 0.537, 0.222),      # unter 10 €
    (15.0, 0.753, 0.200),     # 10–20 €
    (27.5, 0.787, 0.182),     # 20–35 €
    (47.5, 0.832, 0.143),     # 35–60 €
    (80.0, 0.841, 0.136),     # ab 60 €
)
OFFER_MAX = 0.4               # Vinted erlaubt Preisvorschläge bis 40 % unter dem Preis


def offer_discount(price: float, setting="auto") -> float:
    """Erwarteter Abschlag (0 bis 0,4) vom angezeigten Preis eines verkauften Artikels.

    setting: "auto" = laut Studie je nach Preis (zwischen den Preisstufen gleitend), sonst ein fester
    Wert in Prozent (0 = nichts abziehen)."""
    if setting in (None, "", "auto"):
        pts = [(mid, share * disc) for mid, share, disc in OFFER_BANDS]
        if price <= pts[0][0]:
            return pts[0][1]
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            if price <= x1:
                return y0 + (y1 - y0) * (price - x0) / (x1 - x0)
        return pts[-1][1]
    try:
        return max(0.0, min(OFFER_MAX, float(setting) / 100))
    except (TypeError, ValueError):
        return 0.0


def paid_price(price, setting="auto"):
    """Geschätzt bezahlter Preis eines verkauften Artikels: angezeigter Preis minus üblicher Preisvorschlag."""
    return round(price * (1 - offer_discount(price, setting)), 2) if price else price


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

# Gleiche Warenart in verschiedenen Sprachen (Vinted ist europaweit): „maglione“, „pull“ und „trui“
# sind alle ein Pullover. Für den Titelvergleich werden sie auf ein Wort gebracht – sonst finden
# Kleidung, Taschen, Schuhe & Co. kaum vergleichbare Inserate.
_CANON_GROUPS = {
    "pullover": "pullover pulli maglione maglia pull trui jersey jumper sueter strickpullover knit strick",
    "sweatshirt": "sweatshirt sweat hoodie kapuzenpullover felpa sudadera capuche crewneck",
    "jacke": "jacke jacket veste giacca giubbotto chaqueta kurtka blouson windbreaker",
    "mantel": "mantel coat manteau cappotto abrigo parka trenchcoat trench",
    "daune": "daunenjacke doudoune piumino pufferjacke puffer plumifero steppjacke",
    "hose": "hose pants trousers pantalon pantaloni broek pantalones spodnie jogginghose jogger joggers",
    "jeans": "jeans jean denim spijkerbroek vaqueros",
    "tshirt": "tshirt maglietta camiseta tee shirts",
    "hemd": "hemd chemise camicia overhemd camisa",
    "kleid": "kleid dress robe vestito abito jurk vestido sukienka",
    "rock": "rock skirt jupe gonna rok falda",
    "schuhe": "schuhe shoes chaussures scarpe schoenen zapatos buty",
    "sneaker": "sneaker sneakers baskets basket turnschuhe zapatillas trainers",
    "stiefel": "stiefel boots bottes stivali laarzen botas stiefeletten bottines stivaletti enkellaarzen",
    "tasche": "tasche bag sac borsa tas bolso torebka handtasche sacoche handbag borsetta",
    "rucksack": "rucksack backpack zaino rugzak mochila plecak",
    "geldborse": "geldborse portemonnaie portmonee portefeuille portafoglio wallet cartera portemonnee geldbeutel",
    "mutze": "mutze beanie bonnet berretto muts gorro",
    "cap": "cap kappe casquette cappellino gorra",
    "gurtel": "gurtel belt ceinture cintura riem cinturon",
    "schal": "schal scarf echarpe sciarpa sjaal bufanda",
    "uhr": "uhr watch montre orologio horloge reloj armbanduhr",
    "sonnenbrille": "sonnenbrille sunglasses lunettes occhiali zonnebril gafas",
    "lampe": "lampe lamp lampada lampara leuchte tischleuchte",
    "spiel": "spiel game jeu gioco juego spel",
    "konsole": "konsole console consola",
    "controller": "controller manette joystick gamepad",
    "fahrrad": "fahrrad bike velo bici bicicletta fiets bicicleta",
    "kinderwagen": "kinderwagen poussette passeggino buggy cochecito carrozzina",
    "buch": "buch book livre libro boek",
    "kopfhorer": "kopfhorer headphones casque cuffie koptelefoon auriculares earbuds ecouteurs",
}
CANON = {w: k for k, ws in _CANON_GROUPS.items() for w in ws.split()}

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
    # Vinted schreibt "Neu, mit Etikett" – Satzzeichen weg, sonst landet "neu" bei "gebraucht"
    key = " ".join(re.findall(r"[a-z]+", normalize(cond or "")))
    return CONDITION_GROUP.get(key, "gebraucht")


def buyer_fee(price: float) -> float:
    """Vinted-Käuferschutz: 0,70 € + 5 % des Preises."""
    return round(0.70 + 0.05 * price, 2)


def title_tokens(title: str, brand: str = "", canon: bool = False) -> list[str]:
    """Modellwörter aus dem Titel. Zahlen zählen mit dem Wort davor: „PlayStation 4“ → „playstation4“,
    „iPhone 13“, „Air Max 90“, „Switch 2“ – sonst wären PS4 und PS5 dasselbe.
    canon: Warenarten aus anderen Sprachen auf ein Wort bringen („maglione“ → „pullover“)."""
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
        if canon:
            w = CANON.get(w, w)
        if w not in out:
            out.append(w)
    return out[:10]


def quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    i = (len(sorted_vals) - 1) * q
    lo, hi = math.floor(i), math.ceil(i)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (i - lo)


def wquantile(pairs: list[tuple[float, float]], q: float) -> float:
    """Gewichtetes Quantil; pairs = [(wert, gewicht)], nach Wert sortiert. Zwischen den
    Gewichts-Mittelpunkten benachbarter Werte wird linear interpoliert."""
    total = sum(w for _, w in pairs)
    if not pairs or total <= 0:
        return 0.0
    target, acc, prev = q * total, 0.0, None
    for v, w in pairs:
        mid = acc + w / 2
        if target <= mid:
            if prev is None:
                return v
            pv, pmid = prev
            return pv + (v - pv) * (target - pmid) / max(1e-9, mid - pmid)
        prev, acc = (v, mid), acc + w
    return pairs[-1][0]


K_NEIGH = 40          # höchstens so viele ähnliche Inserate
MIN_SIM = 0.3         # ab dieser Titel-Ähnlichkeit (0..1) zählt ein Inserat als vergleichbar
MAX_POSTINGS = 500    # je Wort nur die neuesten so vielen Inserate durchsuchen
IDF_CAP = 3.0         # höchstes Gewicht eines Titelworts
UNKNOWN_W = 1.5       # Gewicht eines Worts, das in der Vergleichsgruppe nie vorkommt
INFO_FULL = 3.0       # so viel Aussagekraft (Wortgewichte) braucht ein Titel für volle Sicherheit
MIN_EFF = 4.0         # so viele (gewichtete) Vergleiche braucht eine Schätzung aus ähnlichen Inseraten
SLOW_H = 2.0          # Verkäufe ab so vielen Stunden zeigen den Marktpreis (schnellere waren meist zu billig)
RATIO_PRIOR = 0.85    # Verkaufs- zu Angebotspreis, solange es kaum Daten gibt
RATIO_N = 40          # ab so vielen Verkäufen zählt nur noch das Gelernte
RARE = 10             # Marken mit weniger Inseraten in einer Kategorie gelten dort als „kleine Marke“
# Wo gesucht wird, wenn die genaue Gruppe (Marke + Kategorie) zu wenig ähnliche Inserate hat:
# dieselbe Marke im ganzen Hauptbereich (z. B. Nike in „Herren › Kleidung“), dann – nur für kleine
# Marken und Inserate ohne Marke – andere kleine Marken und markenlose Artikel derselben Kategorie.
KIND_CONF = {"bc": 1.0, "br": 0.85, "tail": 0.7}


@dataclass
class Valuation:
    value: float = 0.0          # vorsichtiger Wiederverkaufswert
    median: float = 0.0
    n: int = 0
    n_sold: int = 0             # davon bestätigte Verkäufe
    n_gone: int = 0             # davon schon weg (verkauft oder schnell verschwunden)
    source: str = ""            # "verkauft" | "angebote"
    method: str = ""            # "ähnlich" (vergleichbare Inserate) | "grob" (Marke/Kategorie)
    level: str = ""             # Beschreibung der Vergleichsgruppe
    spread: float = 1.0         # Streuung (IQR / Median)
    sim: float = 0.0            # mittlere Titel-Ähnlichkeit der Vergleiche
    p_sell: float = 0.35        # Chance, innerhalb einer Woche zu verkaufen
    p_fast: float = 0.0         # Anteil der Verkäufe innerhalb von 24 Std.
    conf: float = 0.0           # 0..1, wie belastbar die Schätzung ist
    group: str = ""             # "bc" Marke + Kategorie, "br" Marke im Hauptbereich, "tail" kleine Marken
    flags: list[str] = field(default_factory=list)
    comps: list[dict] = field(default_factory=list)   # Beispiele der Vergleiche (für die Anzeige)


class MarketIndex:
    """Vergleichsdaten aus den gespeicherten Marktdaten.

    Kern ist eine Suche nach **ähnlichen Inseraten**: gleiche Marke und Kategorie, und im Titel
    möglichst dieselben aussagekräftigen Wörter (seltene Wörter wie „dualshock“ oder „playstation4“
    zählen viel, häufige wie „schuhe“ wenig). Aus den ähnlichsten 40 wird der Preis geschätzt –
    Verkäufe zählen doppelt, gleicher Zustand voll, anderer Zustand weniger.
    Reicht das nicht, wird grob mit Marke/Kategorie verglichen, mit deutlich weniger Sicherheit.
    """

    def __init__(self, cat_root: dict[int, str] | None = None):
        self.cat_root = cat_root or {}
        # Dokumente (Angebote und Verkäufe)
        self.d_id = array("q")
        self.d_price = array("d")
        self.d_sale = bytearray()       # 1 = bestätigter Verkauf
        self.d_gone = bytearray()       # 1 = schnell verschwunden (vermutlich verkauft)
        self.d_acc = bytearray()
        self.d_cond: list[str] = []
        self.d_title: list[str] = []
        self.d_dup = array("q")
        self.d_norm = array("d")        # Titel-Vektorlänge in der Gruppe Marke + Kategorie
        self.d_norm_r = array("d")      # … in der Gruppe Marke + Hauptbereich
        self.d_norm_t = array("d")      # … in der Gruppe kleine Marken + Kategorie (0 = nicht drin)
        self.brand_cat: dict[tuple, int] = {}
        self.d_hours: dict[int, float] = {}
        self.gid: dict[tuple, int] = {}
        self.gsize: list[int] = []
        self.post: dict[tuple, list[int]] = {}
        # grobe Gruppen (Rückfall)
        self.ask: dict[tuple, list[float]] = {}
        self.sold: dict[tuple, list[float]] = {}
        self.fast: dict[tuple, list[int]] = {}
        self.sell_obs: dict[tuple, list[int]] = {}    # [verkauft, geprüft] aus Nachprüfungen
        self.ratio: dict[str, float] = {}             # Verkaufs- zu Angebotspreis je Hauptbereich
        self.ratio_all = RATIO_PRIOR
        self.accuracy: dict = {}
        self.built = 0.0
        self.n_asks = 0
        self.n_sales = 0

    def root(self, cat) -> str:
        return self.cat_root.get(cat or 0, "")

    @staticmethod
    def _keys(b: str, cat, cond: str, root: str) -> list[tuple]:
        keys = []
        if b:
            keys += [("bcc", b, cat, cond), ("bc", b, cat), ("br", b, root)]
        keys += [("cc", cat, cond), ("c", cat)]
        return keys

    # ---------- Aufbau ----------
    def _group(self, key: tuple) -> int:
        g = self.gid.get(key)
        if g is None:
            g = self.gid[key] = len(self.gsize)
            self.gsize.append(0)
        self.gsize[g] += 1
        return g

    def group_of(self, kind: str, b: str, cat):
        """Gruppen-Nummer: "bc" Marke + Kategorie, "br" Marke + Hauptbereich, "tail" kleine Marken + Kategorie."""
        if kind == "bc":
            return self.gid.get((b, cat))
        if kind == "br":
            return self.gid.get((b, ("R", self.root(cat)))) if b else None
        if not b or self.brand_cat.get((b, cat), 0) < RARE:
            return self.gid.get(("~", cat))
        return None

    def _add_doc(self, did, b, cat, cond, title, price, sale, hours, tmp_tokens, gone=False) -> None:
        g = self._group((b, cat))
        gr = self._group((b, ("R", self.root(cat)))) if b else -1
        gt = self._group(("~", cat)) if (not b or self.brand_cat.get((b, cat), 0) < RARE) else -1
        i = len(self.d_id)
        toks = title_tokens(title, b, canon=True)
        self.d_id.append(did or 0)
        self.d_price.append(float(price))
        self.d_sale.append(1 if sale else 0)
        self.d_gone.append(1 if gone else 0)
        nt = normalize(title or "")
        self.d_acc.append(1 if ACCESSORY_RE.search(nt) else 0)
        self.d_cond.append(cond)
        self.d_title.append(title or "")
        self.d_dup.append(hash((g, nt, round(float(price)))) & 0x7FFFFFFFFFFFFFFF)
        if sale:
            self.d_hours[i] = hours or 0.0
        for t in toks:
            self.post.setdefault((g, t), []).append(i)
            if gr >= 0:
                self.post.setdefault((gr, t), []).append(i)
            if gt >= 0:
                self.post.setdefault((gt, t), []).append(i)
        tmp_tokens.append((g, gr, gt, toks))

    def _idf(self, g: int, t: str) -> float:
        p = self.post.get((g, t))
        n = self.gsize[g]
        # gedeckelt: sonst bestimmt ein einziges seltenes Füllwort („retro“, „top“) die Ähnlichkeit allein
        # Wörter, die in der Gruppe nie vorkommen, zählen mäßig: sie machen den Titel anders, aber
        # oft sind es nur Füllwörter
        return min(IDF_CAP, math.log((n + 1) / len(p))) if p else UNKNOWN_W

    def build(self, asks, sales, checks, now: float) -> "MarketIndex":
        """asks: (id, brand_key, cat, cond, title, price) – neueste zuerst; sales: dicts."""
        sales = sorted(sales, key=lambda s: -(s.get("ts") or 0))
        sale_ids = {s.get("id") for s in sales if s.get("id")}
        tmp: list[tuple[int, int, int, list[str]]] = []
        # Wie viele Inserate hat jede Marke je Kategorie? (kleine Marken kommen zusätzlich in eine Sammelgruppe)
        bc: dict[tuple, int] = {}
        for s in sales:
            k = (s["brand_key"] or "", s["cat"])
            bc[k] = bc.get(k, 0) + 1
        for row in asks:
            k = (row[1] or "", row[2]) if len(row) >= 6 else (row[0] or "", row[1])
            bc[k] = bc.get(k, 0) + 1
        self.brand_cat = bc
        ask: dict[tuple, list[float]] = {}
        sold: dict[tuple, list[float]] = {}
        fast: dict[tuple, list[int]] = {}
        for s in sales:
            b, cg = s["brand_key"] or "", cond_group(s["cond"])
            self._add_doc(s.get("id"), b, s["cat"], cg, s["title"], s["price"], True, s.get("hours"), tmp)
            for k in self._keys(b, s["cat"], cg, self.root(s["cat"])):
                sold.setdefault(k, []).append(s["price"])
                f = fast.setdefault(k, [0, 0])
                f[0] += 1 if (s.get("hours") or 0) <= 24 else 0
                f[1] += 1
        n_asks = 0
        for row in asks:
            if len(row) == 7:
                did, b, cat, cond, title, price, gone = row
            else:
                (did, b, cat, cond, title, price), gone = (row if len(row) == 6 else (None, *row)), 0
            if not price or price <= 0 or (did and did in sale_ids):
                continue
            b, cg = b or "", cond_group(cond)
            n_asks += 1
            self._add_doc(did, b, cat, cg, title, price, False, None, tmp, gone=bool(gone))
            for k in self._keys(b, cat, cg, self.root(cat)):
                ask.setdefault(k, []).append(price)
        for v in ask.values():
            v.sort()
        for v in sold.values():
            v.sort()
        # Länge der Titel-Vektoren (für die Ähnlichkeit)
        idf_cache: dict[tuple, float] = {}

        def norm(g, toks):
            if g < 0:
                return 0.0
            s2 = 0.0
            for t in toks:
                w = idf_cache.get((g, t))
                if w is None:
                    w = idf_cache[(g, t)] = self._idf(g, t)
                s2 += w * w
            return math.sqrt(s2)
        norms, norms_r, norms_t = array("d"), array("d"), array("d")
        for g, gr, gt, toks in tmp:
            norms.append(norm(g, toks))
            norms_r.append(norm(gr, toks))
            norms_t.append(norm(gt, toks))
        self.d_norm, self.d_norm_r, self.d_norm_t = norms, norms_r, norms_t
        del tmp, idf_cache
        # Wortlisten kompakt speichern (spart rund die Hälfte des Speichers)
        for k, v in self.post.items():
            self.post[k] = array("i", v)
        self.ask, self.sold, self.fast = ask, sold, fast
        # Verkaufsquote aus Nachprüfungen (nach ≥ 2 Tagen)
        obs: dict[tuple, list[int]] = {}
        for b, cat, age_h, outcome in checks:
            if outcome < 0 or age_h < 48:
                continue
            b = b or ""
            for k in ([("bc", b, cat), ("br", b, self.root(cat))] if b else []) + [("c", cat), ("all",)]:
                o = obs.setdefault(k, [0, 0])
                o[0] += outcome
                o[1] += 1
        self.sell_obs = obs
        self.n_asks, self.n_sales = n_asks, len(sales)
        self._learn_ratio(sales)
        self.built = now
        self.accuracy = self.backtest(sales[:400])
        return self

    def _learn_ratio(self, sales: list[dict]) -> None:
        """Wie viel unter dem Angebotspreis ähnlicher Inserate wird tatsächlich verkauft?

        Nur Verkäufe nach mindestens SLOW_H Stunden zählen: Was in Minuten weggeht, war meist zu billig
        eingestellt – damit gelernt, hielte das Tool jedes Angebot für 35 % überteuert und fände in
        günstigen Bereichen nie einen Deal. Solange es wenige solcher Verkäufe gibt, zählt der Startwert mit."""
        ratios: dict[str, list[float]] = {}
        for s in sales[:3000]:
            if (s.get("hours") or 0) < SLOW_H:
                continue
            b = s["brand_key"] or ""
            toks = title_tokens(s["title"], b, canon=True)
            nb = []
            for kind in ("bc", "br", "tail"):
                nb = self._neighbours(b, s["cat"], toks, cond_group(s["cond"]), exclude=s.get("id"),
                                      asks_only=True, kind=kind)
                if len(nb) >= 4:
                    break
            if len(nb) < 4:
                continue
            ref = wquantile(sorted((self.d_price[d], w) for d, _, w in nb), 0.5)
            if ref > 0:
                ratios.setdefault(self.root(s["cat"]), []).append(s["price"] / ref)

        def shrink(rs: list[float], prior: float) -> float:
            med = sorted(rs)[len(rs) // 2] if rs else prior
            w = min(1.0, len(rs) / RATIO_N)
            return max(0.5, min(1.1, w * med + (1 - w) * prior))
        self.ratio_all = shrink([r for rs in ratios.values() for r in rs], RATIO_PRIOR)
        self.ratio = {k: shrink(v, self.ratio_all) for k, v in ratios.items() if len(v) >= 5}

    def backtest(self, sales: list[dict]) -> dict:
        """Treffsicherheit: jeden Verkauf schätzen, ohne ihn selbst zu kennen, und mit dem echten Preis vergleichen."""
        errs, reached = [], 0
        for s in sales:
            v = self.value(s["title"], s["brand_key"] or "", s["cat"], s["cond"], exclude_id=s.get("id"),
                           p_sell=False)
            if not v.n or not v.median:
                continue
            errs.append(abs(s["price"] - v.median) / max(1.0, s["price"]))
            reached += s["price"] >= v.value
        if len(errs) < 10:
            return {"n": len(errs)}
        errs.sort()
        return {"n": len(errs), "mdape": round(errs[len(errs) // 2], 3),
                "within25": round(sum(e <= 0.25 for e in errs) / len(errs), 3),
                "reached": round(reached / len(errs), 3)}

    # ---------- Ähnliche Inserate ----------
    def _neighbours(self, b: str, cat, tokens: list[str], cg: str, exclude=None,
                    asks_only: bool = False, kind: str = "bc") -> list[tuple[int, float, float]]:
        """[(doc, ähnlichkeit, gewicht)], ähnlichste zuerst."""
        g = self.group_of(kind, b, cat)
        if g is None or not tokens:
            return []
        dnorm = self.d_norm if kind == "bc" else self.d_norm_r if kind == "br" else self.d_norm_t
        n = self.gsize[g]
        qw = [(t, self._idf(g, t)) for t in tokens]
        qnorm = math.sqrt(sum(w * w for _, w in qw))
        if qnorm <= 0:
            return []
        acc: dict[int, float] = {}
        for t, w in qw:
            p = self.post.get((g, t))
            if not p or w < 0.05 or (n >= 20 and len(p) > 0.6 * n):
                continue
            w2 = w * w
            for d in p[:MAX_POSTINGS]:
                acc[d] = acc.get(d, 0.0) + w2
        cand = []
        for d, s in acc.items():
            dn = dnorm[d]
            if not dn:
                continue
            sim = s / (qnorm * dn)
            if sim >= MIN_SIM:
                cand.append((sim, d))
        cand.sort(reverse=True)
        out, seen = [], set()
        for sim, d in cand:
            if exclude and self.d_id[d] == exclude:
                continue
            if asks_only and self.d_sale[d]:
                continue
            if not self.d_sale[d]:
                if self.d_dup[d] in seen:      # gleiches Inserat mehrfach eingestellt: nur einmal zählen
                    continue
                seen.add(self.d_dup[d])
            kind = 2.0 if self.d_sale[d] else (1.5 if self.d_gone[d] else 1.0)
            w = sim * sim * kind * (1.0 if self.d_cond[d] == cg else 0.6)
            out.append((d, sim, w))
            if len(out) >= K_NEIGH:
                break
        return out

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

    def value(self, title: str, brand: str, cat, cond: str, exclude_id=None, p_sell: bool = True) -> Valuation:
        b = brand_key(brand)
        cg = cond_group(cond)
        ratio = self.ratio.get(self.root(cat), self.ratio_all)
        v = Valuation()
        v.p_sell = self.p_sell(b, cat) if p_sell else 0.35
        acc_title = bool(ACCESSORY_RE.search(normalize(title or "")))
        toks = title_tokens(title, b, canon=True)
        # Verkaufspreis zählt wie er ist; schnell verschwundene liegen zwischen Angebot und Verkauf
        k_gone = (1 + ratio) / 2
        # erst Marke + Kategorie, dann dieselbe Marke im Hauptbereich, dann kleine Marken der Kategorie
        kind, pts, sw, n_eff = "bc", [], 0.0, 0.0
        for kind in ("bc", "br", "tail"):
            nb = self._neighbours(b, cat, toks, cg, exclude=exclude_id, kind=kind)
            pts = [(self.d_price[d] * (1.0 if self.d_sale[d] else k_gone if self.d_gone[d] else ratio), w, d, sim)
                   for d, sim, w in nb]
            if pts:
                # Ausreißer weg (falsch eingestellte Preise, Bundles, Zubehör im Hauptartikel …)
                med = wquantile(sorted((p, w) for p, w, _, _ in pts), 0.5)
                pts = [x for x in pts if med / 2.5 <= x[0] <= med * 2.5]
            sw = sum(x[1] for x in pts)
            n_eff = sw * sw / sum(x[1] ** 2 for x in pts) if pts else 0.0
            if len(pts) >= 4 and n_eff >= MIN_EFF:
                break
        # Wie viel sagt der Titel überhaupt? „Carte Pokémon“ oder „Jacke“ passt zu vielem
        g = self.group_of(kind, b, cat)
        info = math.sqrt(sum(self._idf(g, t) ** 2 for t in toks if (g, t) in self.post)) if g is not None else 0.0
        if len(pts) >= 4 and n_eff >= MIN_EFF:
            pairs = sorted((p, w) for p, w, _, _ in pts)
            v.method = "ähnlich"
            v.median = wquantile(pairs, 0.5)
            v.value = wquantile(pairs, 0.4)
            v.spread = (wquantile(pairs, 0.75) - wquantile(pairs, 0.25)) / max(1.0, v.median)
            v.n = len(pts)
            v.n_sold = sum(1 for x in pts if self.d_sale[x[2]])
            sale_w = sum(x[1] for x in pts if self.d_sale[x[2]]) / sw
            gone_w = sum(x[1] for x in pts if self.d_gone[x[2]]) / sw
            v.source = "verkauft" if sale_w >= 0.5 else "angebote"
            v.sim = sum(x[3] * x[1] for x in pts) / sw
            # Nachfrage: wie viele der ähnlichen Inserate sind schon weg (verkauft/verschwunden)?
            v.n_gone = sum(1 for x in pts if self.d_sale[x[2]] or self.d_gone[x[2]])
            if p_sell:
                local = min(0.95, 1.5 * v.n_gone / len(pts))
                v.p_sell = (6 * v.p_sell + len(pts) * local) / (6 + len(pts))
            hours = [self.d_hours[x[2]] for x in pts if self.d_sale[x[2]]]
            if len(hours) >= 3:
                v.p_fast = sum(h <= 24 for h in hours) / len(hours)
            where = {"bc": "", "br": f" in {self.root(cat) or 'diesem Bereich'}",
                     "tail": " kleiner Marken und ohne Marke"}[kind]
            v.level = f"{brand + ' · ' if b else ''}{v.n} ähnliche Inserate{where}"
            v.group = kind
            v.comps = [{"t": self.d_title[x[2]][:70], "p": round(self.d_price[x[2]], 2),
                        "s": 1 if self.d_sale[x[2]] else 2 if self.d_gone[x[2]] else 0}
                       for x in sorted(pts, key=lambda x: -x[3])[:4]]
            conf = min(1.0, n_eff / 10) * (0.4 + 0.6 * min(1.0, v.sim / 0.6)) * (1 - min(0.6, v.spread / 2))
            if info < INFO_FULL:
                conf *= max(0.25, info / INFO_FULL)
                if info < 2.0:
                    v.flags.append("Titel sehr allgemein")
            if sale_w + 0.5 * gone_w < 0.3:
                conf *= 0.8          # fast nur Angebote: Verkaufspreis ist geschätzt
            if acc_title and sum(x[1] for x in pts if self.d_acc[x[2]]) / sw < 0.5:
                conf *= 0.4
                v.flags.append("Zubehör?")
            conf *= KIND_CONF[kind]
            if kind == "tail" and b:
                v.flags.append("mit anderen Marken verglichen")
        else:
            self._coarse(v, b, brand, cat, cg, ratio)
            if not v.n:
                return v
            conf = min(1.0, v.n / 15) * (1 - min(0.6, v.spread / 2)) * 0.45
            if v.source == "angebote":
                conf *= 0.8
            if acc_title:
                conf *= 0.4
                v.flags.append("Zubehör?")
            v.flags.append("nur grob verglichen")
        if not b:
            conf *= 0.6
            v.flags.append("ohne Marke")
        v.conf = round(conf, 3)
        return v

    def _coarse(self, v: Valuation, b: str, brand: str, cat, cg: str, ratio: float) -> None:
        """Rückfall: Marke/Kategorie ohne Titelvergleich."""
        levels: list[tuple[tuple, str]] = []
        if b:
            levels += [(("bcc", b, cat, cg), f"{brand}, Zustand {cg}"), (("bc", b, cat), f"{brand} in dieser Kategorie")]
        levels += [(("cc", cat, cg), f"Kategorie, Zustand {cg}")] if not b else []
        for key, label in levels:
            sold = self.sold.get(key) or []
            ask = self.ask.get(key) or []
            if len(sold) >= MIN_SOLD:
                vals, v.source = sold, "verkauft"
            elif len(ask) >= MIN_ASK:
                vals, v.source = ask, "angebote"
            else:
                continue
            k = 1.0 if v.source == "verkauft" else ratio
            v.method = "grob"
            v.median = quantile(vals, 0.5) * k
            v.value = quantile(vals, 0.4) * k
            v.spread = (quantile(vals, 0.75) - quantile(vals, 0.25)) / max(1.0, quantile(vals, 0.5))
            v.n, v.level = len(vals), label
            f = self.fast.get(key)
            if f and f[1] >= 3:
                v.p_fast = f[0] / f[1]
            return


def plausibility(price: float, median: float) -> float:
    """Je weiter ein Preis unter vergleichbaren liegt, desto eher stimmt der Vergleich nicht
    (anderes Produkt, Zubehör, Fake, Tippfehler). Echte Schnäppchen liegen meist 20–50 % darunter."""
    if not median:
        return 1.0
    r = price / median
    if r >= 0.5:
        return 1.0
    if r >= 0.2:
        return 0.25 + 0.75 * (r - 0.2) / 0.3
    return 0.15


def assess(item: dict, idx: MarketIndex, ship_in: float = SHIP_IN) -> dict:
    """Gewinn-Einschätzung für ein Inserat (dict mit title, brand, cat, cond, price, fee)."""
    v = idx.value(item["title"], item.get("brand") or "", item.get("cat"), item.get("cond") or "",
                  exclude_id=item.get("id"))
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
    plaus = plausibility(price, v.median)
    if v.median and price < 0.3 * v.median:
        flags.append("auffällig billig")
    if b in FAKE_PRONE and v.median and price < 0.45 * v.median:
        flags.append("Fälschungsrisiko")
        plaus *= 0.5
    score = profit * v.conf * (0.35 + 0.65 * v.p_sell)
    if profit > 0:
        score *= plaus
        if "defekt/Fake-Hinweis im Titel" in flags:
            score *= 0.1
    if v.method == "ähnlich":
        what = f"{v.n} ähnlichen Inseraten" + (f", davon {v.n_gone} schon weg" if v.n_gone else "")
        text_ = f"Verglichen mit {what}"
    else:
        text_ = f"Nur grob: {v.level}, {v.n} {'Verkäufe' if v.source == 'verkauft' else 'Angebote'}"
    basis = {"text": text_, "method": v.method, "source": v.source, "n": v.n, "n_sold": v.n_sold, "n_gone": v.n_gone,
             "median": round(v.median, 2), "spread": round(v.spread, 2), "sim": round(v.sim, 2),
             "p_sell": round(v.p_sell, 2), "p_fast": round(v.p_fast, 2), "conf": v.conf, "flags": flags,
             "fee": round(fee, 2), "ship": ship_in, "plaus": round(plaus, 2), "comps": v.comps}
    return {"value": round(v.value, 2), "profit": round(profit, 2), "score": round(score, 3),
            "roi": round(profit / buy, 3) if buy else None, "buy": round(buy, 2), "basis": basis}
