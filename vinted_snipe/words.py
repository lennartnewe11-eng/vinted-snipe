"""Kleidungs-Begriffe in den Sprachen, die auf Vinted gemischt vorkommen.

vinted.de zeigt auch Inserate aus Frankreich, Italien, den Niederlanden, Spanien und Polen.
Ein „Ralph Lauren Pullover“ heißt dort „Pull Ralph Lauren“ oder „Maglione Ralph Lauren“. Wer
nur nach dem deutschen Wort sucht, verpasst diese Inserate. Die Gruppen hier werden genutzt, um

* beim Abgleich mit deiner Suche auch übersetzte Titel gelten zu lassen und
* passende Suchen in anderen Sprachen als Lückenfüller zu scannen.

Alles kleingeschrieben und ohne Akzente (wie ``normalize``).
"""

from __future__ import annotations

import re

from .analysis import normalize

GROUPS: list[list[str]] = [
    ["pullover", "pulli", "pull", "maglione", "trui", "jersey", "sweter", "sweater", "strickpullover", "jumper"],
    ["hoodie", "kapuzenpullover", "capuche", "felpa", "hoody", "sudadera", "bluza"],
    ["sweatshirt", "sweat"],
    ["hemd", "chemise", "camicia", "overhemd", "camisa", "koszula"],
    ["t-shirt", "tshirt", "tee", "maglietta", "camiseta", "koszulka"],
    ["polo", "poloshirt"],
    ["jacke", "veste", "giacca", "jas", "chaqueta", "kurtka", "jacket", "blouson", "giubbotto"],
    ["mantel", "manteau", "cappotto", "abrigo", "plaszcz", "coat", "jas"],
    ["daunenjacke", "doudoune", "piumino", "donsjas", "plumifero", "puffer", "steppjacke"],
    ["jeans", "jean", "denim", "vaqueros", "spijkerbroek", "dzinsy"],
    ["hose", "pantalon", "pantaloni", "broek", "pantalones", "spodnie", "trousers", "pants"],
    ["shorts", "short", "pantaloncini", "bermuda"],
    ["kleid", "robe", "vestito", "abito", "jurk", "vestido", "sukienka", "dress"],
    ["rock", "jupe", "gonna", "rok", "falda", "spodnica", "skirt"],
    ["schuhe", "chaussures", "scarpe", "schoenen", "zapatos", "buty", "shoes"],
    ["sneaker", "sneakers", "baskets", "basket", "turnschuhe", "zapatillas", "sportschoenen", "trainers"],
    ["stiefel", "bottes", "stivali", "laarzen", "botas", "boots"],
    ["tasche", "sac", "borsa", "tas", "bolso", "torebka", "bag", "handtasche"],
    ["mutze", "bonnet", "berretto", "muts", "gorro", "czapka", "beanie"],
    ["weste", "gilet", "chaleco", "bodywarmer", "kamizelka", "vest"],
    ["strickjacke", "cardigan"],
    ["bluse", "chemisier", "camicetta", "blouse", "blusa"],
    ["gurtel", "ceinture", "cintura", "riem", "cinturon", "pasek", "belt"],
    ["schal", "echarpe", "sciarpa", "sjaal", "bufanda", "szalik", "scarf"],
]

SYNONYMS: dict[str, list[str]] = {}
for _g in GROUPS:
    for _w in _g:
        SYNONYMS.setdefault(_w, [])
        SYNONYMS[_w] += [x for x in _g if x != _w and x not in SYNONYMS[_w]]


def variants(word: str) -> list[str]:
    """Andere Wörter für denselben Begriff (ohne das Wort selbst)."""
    return SYNONYMS.get(normalize(word), [])


def has_word(hay: str, word: str) -> bool:
    """Ganzes Wort im (normalisierten) Text, auch mit Mehrzahl-Endung: "pull" passt zu "pulls",
    aber nicht zu "pullman"."""
    return re.search(r"(?<![a-z0-9])" + re.escape(word) + r"(?:s|e|es|en|i)?(?![a-z0-9])", hay) is not None


def term_in(hay: str, word: str) -> bool:
    """Suchwort oder eine Übersetzung davon steht im Titel."""
    if word in hay:
        return True
    return any(has_word(hay, v) for v in variants(word))


# ---------------------------------------------------------------------------
# Kinderartikel erkennen
# ---------------------------------------------------------------------------

KIDS_WORDS = ["kinder", "kind", "kids", "kid", "enfant", "enfants", "bambino", "bambina", "bambini",
              "ragazzo", "ragazza", "ragazzi", "junior", "baby", "bebe", "fille", "fillette", "garcon",
              "jungen", "junge", "madchen", "nino", "nina", "ninos", "dzieci", "chlopiec", "dziewczynka",
              "jongens", "meisjes", "girls", "boys", "toddler", "kleinkind", "infant"]
_KIDS_WORD_RE = re.compile(r"(?<![a-z0-9])(" + "|".join(KIDS_WORDS) + r")(?![a-z0-9])")
# "8 Jahre", "14 ans", "12 mesi", "18 m", "6-9 Monate", "10y"
_AGE_RE = re.compile(r"\d+\s*(jahre|jahr|j|ans|an|anni|anos|years|year|yrs|yr|y|mois|monate|monat|mesi|meses"
                     r"|months|month|m)(?![a-z])")
_CATEGORY_KIDS = ("kinder", "enfant", "bambin", "kids", "baby", "nino", "dzieci", "kinderen")


def is_kids(item: dict) -> bool:
    """Kinderartikel: Kindergröße (Alter oder 62–176 cm), Kinder-Wort im Titel oder Kinder-Kategorie."""
    size = normalize(str(item.get("size") or ""))
    if size:
        if _AGE_RE.search(size):
            return True
        for n in re.findall(r"(?<![\d.,])(\d{2,3})(?![\d.,])", size):
            if 62 <= int(n) <= 176:         # Erwachsenen-Kleidung endet bei ~60, Schuhe bei ~50
                return True
    if _KIDS_WORD_RE.search(normalize(str(item.get("title") or ""))):
        return True
    path = normalize(str(item.get("category_path") or ""))
    return any(w in path for w in _CATEGORY_KIDS)


# ---------------------------------------------------------------------------
# Keine echten Angebote: Gewinnspiele, Tausch, Suchanzeigen, Platzhalterpreise
# ---------------------------------------------------------------------------

_JUNK_RE = re.compile(
    r"(?<![a-z0-9])(jeux? concours|concours|gewinnspiel|giveaway|give away|verlosung|concorso|sorteo|"
    r"nur tausch|tausche|tausch|echange|swap|scambio|intercambio|suche|recherche|cerco|busco|iso|"
    r"nicht kaufen|ne pas acheter|non acquistare|no comprar|reserviert fur|reserve pour|riservato)"
    r"(?![a-z0-9])")


def is_junk(item: dict) -> bool:
    """Kein echtes Angebot: Gewinnspiel, Tausch, Suchanzeige oder Platzhalterpreis (unter 2 €)."""
    price = item.get("price") or 0
    if 0 < price < 2:
        return True
    return _JUNK_RE.search(normalize(str(item.get("title") or ""))) is not None
