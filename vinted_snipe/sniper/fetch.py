"""Suchseiten von Vinted laden und auslesen (nur öffentliche Seiten, ohne Login)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from ..scraper import (_ITEMS_KEY, DOMAINS, SearchQuery, VintedError, _rsc_text, build_catalog_url)

EUR_DOMAINS = [d for d, (_, cur) in DOMAINS.items() if cur == "EUR"]


@dataclass
class Item:
    id: int
    title: str
    url: str
    price: float
    fee: float | None          # Käuferschutz laut Vinted
    total: float | None        # Preis + Käuferschutz
    brand: str
    size: str
    cond: str
    fav: int
    promoted: bool
    business: bool
    user_id: int
    photo: str                 # großes Foto (für Alarme)
    thumb: str                 # Vorschau

    def as_dict(self) -> dict:
        return dict(self.__dict__)


def _money(d) -> float | None:
    try:
        return float((d or {})["amount"])
    except (KeyError, TypeError, ValueError):
        return None


def parse_items(html: str, host: str) -> list[Item]:
    """Inserate einer Suchseite, mit allem, was der Sniper braucht (auch Käuferschutz und Foto)."""
    text = _rsc_text(html)
    start = text.find(_ITEMS_KEY)
    if start < 0:
        raise VintedError("Keine Inserate im Seiteninhalt gefunden – Vinted hat evtl. das Seitenformat "
                          "geändert oder die Anfrage blockiert.")
    raw, _ = json.JSONDecoder().raw_decode(text, start + len(_ITEMS_KEY))
    out = []
    for r in raw:
        it = r.get("productItem") or r
        price = _money(it.get("price"))
        if price is None or "id" not in it:
            continue
        box = it.get("itemBox") or {}
        second = [p.strip() for p in str(box.get("secondLine") or "").split("·") if p.strip()]
        url = str(it.get("url") or "")
        if url.startswith("/"):
            url = f"https://{host}{url}"
        photos = it.get("photos") or []
        photo = str((photos[0] or {}).get("url") or "") if photos else ""
        user = it.get("user") or {}
        try:
            uid = int(user.get("id") or 0)
        except (TypeError, ValueError):
            uid = 0
        out.append(Item(
            id=int(it["id"]), title=str(it.get("title") or ""), url=url, price=price,
            fee=_money(it.get("serviceFee")), total=_money(it.get("totalItemPrice")),
            brand=str(box.get("firstLine") or ""),
            size=" · ".join(second[:-1]) if len(second) > 1 else "",
            cond=second[-1] if second else "",
            fav=int(it.get("favouriteCount") or 0), promoted=bool(it.get("isPromoted")),
            business=bool(user.get("isBusiness")), user_id=uid,
            photo=photo or str(it.get("thumbnailUrl") or ""), thumb=str(it.get("thumbnailUrl") or "")))
    return out


def fingerprint(items: list[Item]) -> str:
    """Kennung einer Antwort: ändert sich, sobald Vinted die Ergebnisliste erneuert (IDs und Preise).
    Likes zählen nicht: die liefert Vinted live, die Liste dagegen nur etwa alle zwei Minuten neu."""
    h = hashlib.sha1()
    for it in items:
        h.update(f"{it.id}:{it.price};".encode())
    return h.hexdigest()[:16]


def watch_url(spec: dict, domain: str = "de") -> str:
    """Suchadresse (neueste zuerst) für eine Suche des Snipers."""
    extra: dict[str, list[str]] = {}
    cats = [str(int(c)) for c in spec.get("cats") or []]
    if cats:
        extra["catalog[]"] = cats
    bids = [str(b) for b in spec.get("brand_ids") or [] if b]
    if bids:
        extra["brand_ids[]"] = bids
    q = SearchQuery(text=str(spec.get("text") or ""), domain=domain if domain in DOMAINS else "de",
                    price_from=spec.get("price_from") or None, price_to=spec.get("price_to") or None,
                    conditions=[c for c in spec.get("conditions") or []], order="newest_first",
                    extra_params=extra)
    return build_catalog_url(q, 1)


def host_of(domain: str) -> str:
    return DOMAINS.get(domain, DOMAINS["de"])[0]
