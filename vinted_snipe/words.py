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
