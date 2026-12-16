"""Kurs auf Abruf: eine Nische (Marke › Kategorie › Modell, z. B. „Edwin › Jeans › 505“) vollständig verfolgen.

Ablauf
------
* **Anlegen:** Du filterst wie bei Vinted (Marke, Kategorie, optional Modellwörter). Sofort werden die
  passenden Inserate und Verkäufe übernommen, die schon in der Datenbank liegen.
* **Vollständiger Durchlauf:** Der Scanner ruft *alle* aktiven Inserate der Nische bei Vinted ab – über
  den Markenfilter, die Kategorie und den Suchtext. Hat die Nische mehr als 960 Treffer (Vinteds Grenze je
  Suche), wird sie in Preisbänder zerlegt. Die Bänder werden gespeichert: Der nächste Durchlauf braucht
  dann so wenige Seiten wie möglich.
* **Mitglied** ist ein Treffer, dessen Titel alle Modellwörter enthält (Vinteds Textsuche ist unscharf:
  unter „505“ findet sie auch Beschreibungen, in denen 505 irgendwo vorkommt) und kein ausgeschlossenes Wort.
* **Verschwunden:** Fehlt ein Mitglied in einem *vollständigen* Durchlauf, wird seine Inseratsseite
  geprüft (vor allen anderen Nachprüfungen): verkauft – mit Preis –, gelöscht oder doch noch da.
* **Neueste Seite:** In belebten Nischen wird dazwischen die neueste Seite abgefragt. So fallen auch
  Inserate auf, die eingestellt und verkauft werden, bevor der nächste Durchlauf kommt.

Kurs
----
Nur aus **Verkaufspreisen** (geschätzt bezahlt, also nach üblichen Preisvorschlägen) und auf den Zustand
„sehr gut“ umgerechnet; geglättet wie die übrigen Börsenkurse. Gibt es noch zu wenige Verkäufe, steht
„noch kein Kurs“ und die Spanne der aktuellen Angebotspreise da.

Kosten
------
Ein Durchlauf kostet je 96 Inserate eine Anfrage. Große Nischen werden seltener durchlaufen
(alle 2 bis 12 Stunden, je nach Seitenzahl), dazu kommt je verschwundenem Inserat eine Nachprüfung.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import statistics
import threading
import time
from collections import defaultdict

from .analysis import normalize
from .boerse import change, day_of, kurs_series, usable
from .exhaustive import CAP, MAX_PAGES, Band, _split_condition, _split_price
from .radar import disappeared
from .scraper import PER_PAGE, SearchQuery, VintedError, build_catalog_url
from .valuation import brand_key, buyer_fee, cond_group, paid_price

MIN_SALES = 5               # so viele Verkäufe (letzte 60 Tage) braucht ein Kurs
FULL_MIN = 2 * 3600         # vollständiger Durchlauf frühestens alle 2 Std. …
FULL_MAX = 12 * 3600        # … spätestens alle 12 Std.
PAGE_SECONDS = 1200         # je Seite eines Durchlaufs 20 Min. Abstand (große Nischen seltener)
MERGE_TARGET = 700          # benachbarte kleine Preisbänder zusammenlegen, solange darunter
MAX_BANDS = 250             # nie mehr Teilstücke je Durchlauf (sonst unvollständig, ~24.000 Inserate)
FIRST_SHARE = 0.5           # erster Durchlauf einer neuen Nische: bis zur Hälfte des Tempos (du wartest darauf)
NEW_FAST = 48               # ab so vielen Uploads am Tag die neueste Seite alle 30 Min.
NEW_SLOW = 6                # ab so vielen jede Stunde (darunter reichen die Durchläufe)
MAX_FAILS = 3               # ein Preisband nach so vielen Fehlern auslassen (Durchlauf unvollständig)
MAX_WORDS = 6


_SPLIT = re.compile(r"[^0-9a-z]+")


def tokens(text: str) -> list[str]:
    """Wörter eines Titels: nur Buchstaben und Ziffern („505,“ → „505“, „ED-55“ → „ed“, „55“)."""
    return [t for t in _SPLIT.split(normalize(text or "")) if t]


def words_of(text: str) -> list[str]:
    out: list[str] = []
    for w in tokens(text):
        if w and w not in out:
            out.append(w)
    return out[:MAX_WORDS]


def _list(v) -> list[str]:
    if isinstance(v, str):
        v = v.replace(";", ",").split(",")
    return [x.strip() for x in (v or []) if str(x).strip()]


def _has(names, name: str | None) -> bool:
    return bool(name) and any(o.lower() == name.lower() for o in (names or []))


def make_spec(body: dict, catmap: dict[int, dict]) -> dict:
    """Eingaben prüfen und eine Nische beschreiben. ``catmap``: Kategorie-ID → {id, path, parent}."""
    brand = str(body.get("brand") or "").strip()
    bk = brand_key(brand) if brand else ""
    words = [w for w in words_of(body.get("model") or "") if w not in set(words_of(brand))]
    excl: list[str] = []
    for e in _list(body.get("excl")):
        p = " ".join(words_of(e))
        if p and p not in excl:
            excl.append(p)
    cats = []
    for c in (body.get("cats") or [])[:5]:
        try:
            cid = int(c.get("id") if isinstance(c, dict) else c)
        except (TypeError, ValueError):
            continue
        info = catmap.get(cid)
        path = info["path"] if info else (c.get("path") if isinstance(c, dict) else "") or str(cid)
        if cid not in [x["id"] for x in cats]:
            cats.append({"id": cid, "path": path})
    if not bk and not words:
        raise ValueError("Bitte eine Marke oder ein Modell angeben.")
    if not cats and not words:
        raise ValueError("Bitte eine Kategorie oder ein Modell angeben – nur eine Marke wäre zu groß.")
    last = lambda p: p.split(" › ")[-1]
    name = str(body.get("name") or "").strip() or " › ".join(
        [x for x in [brand, " / ".join(last(c["path"]) for c in cats), " ".join(words) if words else ""] if x])
    return {"brand": brand, "brand_key": bk, "brand_id": str(body.get("brand_id") or "") or None,
            "cats": cats, "model": " ".join(words), "words": words, "excl": excl, "name": name[:120]}


def spec_id(spec: dict) -> str:
    key = json.dumps([spec["brand_key"], sorted(c["id"] for c in spec["cats"]), spec["words"], sorted(spec["excl"])])
    return "n:" + hashlib.sha1(key.encode()).hexdigest()[:10]


def title_ok(spec: dict, title: str) -> bool:
    """Gehört ein Titel zur Nische? Alle Modellwörter als ganze Wörter, kein ausgeschlossenes Wort."""
    toks = tokens(title)
    s = set(toks)
    words = spec.get("words") or []
    if words and not all(w in s for w in words) and "".join(words) not in s:
        return False
    if spec.get("excl"):
        padded = " " + " ".join(toks) + " "
        if any(" " + e + " " in padded for e in spec["excl"]):
            return False
    return True


class NicheTracker:
    """Plant und führt die Abrufe der Nischen aus (im Takt des Markt-Scanners) und rechnet die Kurse."""

    def __init__(self, engine):
        self.e = engine
        self.store = engine.store
        self.lock = threading.Lock()
        self.niches: dict[str, dict] = {n["id"]: n for n in self.store.niches()}
        self.done: list[float] = []          # Zeitpunkte der Seitenabrufe (für den Anteil am Tempo)
        self._brands: tuple[float, list] | None = None
        for n in self.niches.values():        # nach einem Neustart: laufende Durchläufe fortsetzen
            n["state"].pop("running", None)

    # ---------- Anlegen und Löschen ----------
    def _spec(self, body: dict) -> dict:
        self.e.categories()
        return make_spec(body, self.e.catmap or {int(c["id"]): c for c in self.e.cats})

    def create(self, body: dict, owner: str | None = None) -> dict:
        """Nische anlegen (oder, wenn es sie schon gibt, für ``owner`` mitverfolgen).

        Im Server-Betrieb verfolgen mehrere Konten dieselbe Nische gemeinsam: Vinted wird nur einmal
        abgefragt, jedes Konto sieht nur die Nischen, die es selbst angelegt hat."""
        spec = self._spec(body)
        nid = spec_id(spec)
        now = time.time()
        with self.lock:
            n = self.niches.get(nid)
            if n is None:
                n = {"id": nid, "spec": spec, "state": {"next_full": 0}, "created": now, "active": 1}
                if owner:
                    n["state"]["owners"] = [owner]
                self.niches[nid] = n
                self.store.put_niche(n)
                self.e._submit("local:nb:" + nid, self.backfill, nid, local=True)
            else:                               # schon da: gleich neu durchlaufen
                n["active"] = 1
                n["state"]["next_full"] = 0
                if owner and not _has(n["state"].get("owners"), owner):
                    n["state"].setdefault("owners", []).append(owner)
                self.store.put_niche(n)
        self.e._wake.set()
        return self.summary(n)

    def delete(self, nid: str) -> None:
        with self.lock:
            self.niches.pop(nid, None)
        self.store.delete_niche(nid)

    # ---------- Konten (Server-Betrieb) ----------
    def owners(self, nid: str) -> list[str]:
        n = self.niches.get(nid)
        return list((n or {}).get("state", {}).get("owners") or [])

    def is_owner(self, nid: str, name: str | None) -> bool:
        return bool(name) and _has(self.owners(nid), name)

    def owned(self, name: str | None) -> list[str]:
        return [nid for nid in list(self.niches) if self.is_owner(nid, name)]

    def can_add(self, name: str, body: dict, limit: int) -> bool:
        """Darf ``name`` diese Nische noch anlegen? Mitverfolgen einer eigenen zählt nicht doppelt."""
        try:
            nid = spec_id(self._spec(body))
        except ValueError:
            return True                         # Fehlermeldung kommt gleich von create()
        if self.is_owner(nid, name):
            return True
        return len(self.owned(name)) < limit

    def release(self, nid: str, name: str) -> None:
        """``name`` verfolgt die Nische nicht mehr. Verfolgt sie niemand mehr, wird sie gelöscht."""
        n = self.niches.get(nid)
        if not n:
            return
        rest = [o for o in n["state"].get("owners") or [] if o.lower() != name.lower()]
        if rest:
            n["state"]["owners"] = rest
            self.store.put_niche(n)
        else:
            self.delete(nid)

    def release_all(self, name: str) -> None:
        for nid in self.owned(name):
            self.release(nid, name)

    def adopt(self, name: str) -> None:
        """Nischen ohne Besitzer (angelegt, bevor es Konten gab) gehören ``name``."""
        for n in list(self.niches.values()):
            if not n["state"].get("owners"):
                n["state"]["owners"] = [name]
                self.store.put_niche(n)

    def refresh(self, nid: str) -> None:
        n = self.niches.get(nid)
        if not n:
            raise ValueError("Nische nicht gefunden")
        n["state"]["next_full"] = 0
        self.store.put_niche(n)
        self.e._wake.set()

    def backfill(self, nid: str) -> int:
        """Was schon in der Datenbank liegt, übernehmen: passende Inserate und Verkäufe."""
        n = self.niches.get(nid)
        if not n:
            return 0
        sp = n["spec"]
        bk = sp["brand_key"]
        rows: dict[int, tuple] = {}
        word = sp["words"][0] if sp["words"] else ""
        where, args = ("brand_key = ?", [bk]) if bk else ("title LIKE ?", [f"%{word}%"])
        for r in self.store.query(f"SELECT id, title, cat, cat_path, first_seen, last_seen, status, gone_at, "
                                  f"brand_key FROM items WHERE {where}", *args):
            if bk and r[8] != bk:
                continue
            if title_ok(sp, r[1]) and self.cat_ok(sp, r[2], r[3]):
                gone = None if r[6] == "aktiv" else (r[7] or r[5])
                rows[r[0]] = (r[0], r[4], r[5], gone, self.est_upload(r[0], r[4]))
        for r in self.store.query(f"SELECT id, title, cat, cat_path, ts, hours FROM sales WHERE {where}", *args):
            if r[0] not in rows and title_ok(sp, r[1]) and self.cat_ok(sp, r[2], r[3]):
                first = r[4] - (r[5] or 0) * 3600
                rows[r[0]] = (r[0], first, r[4], r[4], self.est_upload(r[0], first))
        return self.store.niche_add(nid, list(rows.values()))

    def cat_ok(self, spec: dict, cat, cat_path: str | None) -> bool:
        """Liegt eine (gespeicherte) Kategorie in der Nische? Für Daten, die der allgemeine Scanner sammelte:
        dort ist oft nur der Scan-Bereich bekannt (z. B. „Herren › Kleidung“ statt „Jeans“)."""
        if not spec["cats"]:
            return True
        try:
            cat = int(cat or 0)
        except (TypeError, ValueError):
            cat = 0
        catmap = self.e.catmap
        targets = {c["id"] for c in spec["cats"]}
        chain, c, hops = [], catmap.get(cat), 0
        while c is not None and hops < 10:
            chain.append(int(c["id"]))
            p = c.get("parent")
            c = catmap.get(int(p)) if p is not None else None
            hops += 1
        if targets & set(chain):
            return True                         # in der Kategorie oder darunter
        if cat_path:
            cp = normalize(cat_path)
            if any(cp.startswith(normalize(x["path"])) or normalize(x["path"]).endswith(cp) for x in spec["cats"]):
                return True
        # nur der grobe Bereich bekannt (eine Oberkategorie der Nische): mit Modellwörtern genau genug
        if spec["words"] and (cat == 0 or any(self._is_ancestor(cat, t) for t in targets)):
            return True
        return False

    def _is_ancestor(self, anc: int, cat: int) -> bool:
        c, hops = self.e.catmap.get(cat), 0
        while c is not None and hops < 10:
            p = c.get("parent")
            if p is None:
                return False
            if int(p) == anc:
                return True
            c = self.e.catmap.get(int(p))
            hops += 1
        return False

    def est_upload(self, item_id: int, fallback: float | None = None) -> float | None:
        """Upload-Zeitpunkt aus der Inserats-ID (Vinted vergibt sie fortlaufend)."""
        top = self.e.max_id
        if not top:
            return fallback
        rate = self.e.id_rate() or 150.0
        return time.time() - max(0, top - item_id) / rate

    # ---------- Planung ----------
    def has_due(self) -> bool:
        return self.store.niche_due_exists()

    def due(self, n: dict, now: float) -> tuple[str | None, float]:
        st = n["state"]
        if st.get("queue"):
            return "voll", 0.0                  # laufenden Durchlauf fortsetzen
        if now >= float(st.get("next_full") or 0):
            return "voll", float(st.get("next_full") or 0)
        nn = st.get("next_new")
        if nn and now >= nn:
            return "neu", float(nn)
        return None, 0.0

    def share(self, factor: float = 1.0) -> float:
        share = float(self.e.config.get("nische_share", 0.2)) * factor
        if share > 0 and any(n["active"] and not n["state"].get("last_full") for n in self.niches.values()):
            share = max(share, FIRST_SHARE)
        return share

    def reserve(self, now: float, budget: float, factor: float = 1.0) -> float:
        """Anfragen pro Minute, die für Nischen frei bleiben sollen (die übrigen Bereiche füllen sonst
        das ganze Tempo, und die Nischen bekämen nur den Rest)."""
        if not any(n["active"] and (n["state"].get("queue") or "niche:" + n["id"] in self.e.inflight
                                    or self.due(n, now)[0]) for n in self.niches.values()):
            return 0.0
        recent = sum(1 for t in self.done if now - t < 60)
        return max(0.0, budget * self.share(factor) - recent)

    def tick(self, now: float, rate: float, budget: float, factor: float = 1.0) -> int:
        """Höchstens einen Auftrag starten, wenn der Anteil am Tempo es erlaubt. Gibt die Anfragen zurück."""
        if not self.niches:
            return 0
        share = self.share(factor)
        recent = sum(1 for t in self.done if now - t < 60)
        if share <= 0 or recent >= max(1.0, budget * share) or rate >= budget:
            return 0
        cands = []
        for n in list(self.niches.values()):
            if not n["active"] or "niche:" + n["id"] in self.e.inflight:
                continue
            kind, at = self.due(n, now)
            if kind:
                cands.append((at, kind, n))
        if not cands:
            return 0
        at, kind, n = min(cands, key=lambda x: x[0])
        return 1 if self.e._submit("niche:" + n["id"], self.run, n["id"], kind) else 0

    # ---------- Abrufen ----------
    def query(self, n: dict, band: Band | None = None, order: str = "newest_first") -> SearchQuery:
        sp = n["spec"]
        extra: dict[str, list[str]] = {}
        if sp["cats"]:
            extra["catalog[]"] = [str(c["id"]) for c in sp["cats"]]
        text = sp["model"]
        if sp.get("brand_id"):
            extra["brand_ids[]"] = [str(sp["brand_id"])]
        elif sp["brand"]:
            text = (sp["brand"] + " " + text).strip()
        band = band or Band(0.0, None, [])
        return SearchQuery(text=text, domain=self.e.config["domain"], price_from=band.lo or None,
                           price_to=band.hi, conditions=list(band.conditions), order=order, extra_params=extra)

    def vinted_url(self, n: dict) -> str:
        return build_catalog_url(self.query(n), 1)

    def _fetch(self, n: dict, q: SearchQuery, page: int):
        n["state"]["job_pages"] = n["state"].get("job_pages", 0) + 1
        self.done.append(time.time())
        self.done = [t for t in self.done if time.time() - t < 300]
        return self.e.client.fetch_page(q, page)

    def run(self, nid: str, kind: str) -> None:
        n = self.niches.get(nid)
        if not n:
            return
        st = n["state"]
        st["job_pages"] = 0
        st["running"] = kind
        try:
            if kind == "voll":
                self.ensure_brand(n)
                self.step_full(n)
            else:
                self.step_new(n)
            st.pop("err", None)
        except VintedError as e:
            st["err"] = str(e)[:200]
            raise
        finally:
            st.pop("running", None)
            if nid in self.niches:
                self.store.put_niche(n)

    def ensure_brand(self, n: dict) -> None:
        """Vinteds Marken-ID herausfinden (für den genauen Markenfilter). Ohne ID: Markenname im Suchtext."""
        sp, st = n["spec"], n["state"]
        if not sp["brand_key"] or sp.get("brand_id") or st.get("queue"):
            return
        known = self.e.brand_ids.get(sp["brand_key"])
        if known:
            sp["brand_id"] = known
            return
        if time.time() - float(st.get("brand_tried") or 0) < 86400:
            return
        st["brand_tried"] = time.time()
        q = SearchQuery(text=sp["brand"], domain=self.e.config["domain"],
                        extra_params={"catalog[]": [str(c["id"]) for c in sp["cats"]]} if sp["cats"] else {})
        listings, _ = self._fetch(n, q, 1)
        pages = 1
        for l in [l for l in listings if brand_key(l.brand) == sp["brand_key"]][:2]:
            d = self.e.client.fetch_item(l.url)
            pages += 1
            self.done.append(time.time())
            if d is not None and getattr(d, "brand_id", ""):
                sp["brand_id"] = str(d.brand_id)
                self.e.brand_ids[sp["brand_key"]] = sp["brand_id"]
                break
        self.store.add_niche_sweep(n["id"], time.time(), "marke", pages, 0, 0, 0, bool(sp.get("brand_id")))

    def _members(self, n: dict, listings) -> tuple[list[dict], list[tuple[int, float | None]]]:
        """Treffer → Zeilen für die Inserate-Tabelle und Mitglieder der Nische."""
        sp = n["spec"]
        cat = sp["cats"][0]["id"] if len(sp["cats"]) == 1 else 0
        rows, members = [], []
        listings = list({l.id: l for l in listings}.values())   # beim Blättern rutschen Inserate auf die nächste Seite
        for l in listings:
            if l.price <= 0 or l.currency not in ("", "EUR"):
                continue
            brand = "" if normalize(l.brand) == normalize(l.title) else l.brand
            bk = brand_key(brand)
            rows.append({"id": l.id, "title": l.title, "brand": brand, "brand_key": bk, "seg": n["id"], "cat": cat,
                         "size": l.size, "cond": l.condition, "price": l.price,
                         "fee": round(l.total_price - l.price, 2) if l.total_price else buyer_fee(l.price),
                         "image": l.image, "favs": l.favourites, "business": int(l.business_seller)})
            if not title_ok(sp, l.title):
                continue
            if sp["brand_key"] and not sp.get("brand_id") and bk != sp["brand_key"]:
                continue                        # ohne Markenfilter: Marke selbst prüfen
            members.append((l.id, self.est_upload(l.id)))
        if listings:
            self.e.max_id = max(self.e.max_id, max(l.id for l in listings))
        return rows, members

    def _take(self, n: dict, listings, now: float) -> tuple[int, int]:
        rows, members = self._members(n, listings)
        self.store.upsert(rows, now)
        return len(members), self.store.niche_seen(n["id"], members, now)

    def step_full(self, n: dict) -> None:
        """Ein Preisband des vollständigen Durchlaufs abrufen (bis 10 Seiten). Ist es das letzte: auswerten."""
        st = n["state"]
        now = time.time()
        if not st.get("queue"):
            st["queue"] = [list(b[:3]) for b in (st.get("leaves") or [[0.0, None, []]])]
            st.update(sweep_start=now, sweep_pages=0, sweep_ok=True, new_leaves=[], sweep_seen=0, sweep_new=0,
                      fails=0, vinted_total_run=0)
        lo, hi, conds = st["queue"].pop(0)
        band = Band(float(lo), hi, list(conds))
        q = self.query(n, band)
        pages_before = st.get("job_pages", 0)
        try:
            listings, pag = self._fetch(n, q, 1)
            total = int(pag.get("total_entries") or len(listings))
            total_pages = int(pag.get("total_pages") or (1 if listings else 0))
            got = list(listings)
            subs = None
            if total >= CAP or total_pages > MAX_PAGES:
                subs = _split_price(band, [l.price for l in listings]) or _split_condition(band, [])
                if subs and len(st["queue"]) + len(st["new_leaves"]) + len(subs) > MAX_BANDS:
                    subs = None
            if not subs:
                if total >= CAP:
                    st["sweep_ok"] = False       # nicht weiter teilbar: Rest bleibt unsichtbar
                for page in range(2, min(total_pages, MAX_PAGES) + 1):
                    more, _ = self._fetch(n, q, page)
                    got += more
                    if len(more) < PER_PAGE - 6:
                        break
            now = time.time()
            seen, new = self._take(n, got, now)
        except Exception:
            st["queue"].insert(0, [lo, hi, conds])
            st["fails"] = st.get("fails", 0) + 1
            if st["fails"] >= MAX_FAILS:         # dieses Band auslassen, damit der Durchlauf endet
                st["queue"].pop(0)
                st["sweep_ok"] = False
                st["fails"] = 0
            st["sweep_pages"] += st.get("job_pages", 0) - pages_before
            raise
        if subs:                                # zu groß: in Teilstücke zerlegen, die später drankommen
            st["queue"] = [[b.lo, b.hi, b.conditions] for b in subs] + st["queue"]
        else:
            st["new_leaves"].append([band.lo, band.hi, band.conditions, total])
        st["fails"] = 0
        st["sweep_pages"] += st.get("job_pages", 0) - pages_before
        st["sweep_seen"] += 0 if subs else seen      # Seite 1 eines zerlegten Bands kommt in den Teilen wieder
        st["sweep_new"] += new
        if not subs:
            st["vinted_total_run"] = st.get("vinted_total_run", 0) + total
        self.store.add_niche_sweep(n["id"], now, "voll", st.get("job_pages", 0) - pages_before, seen, new, 0,
                                   False)
        if not st["queue"]:
            self.finish_full(n, now)

    def finish_full(self, n: dict, now: float) -> None:
        st = n["state"]
        gone: list[int] = []
        if st["sweep_ok"]:
            # Nur Mitglieder, die schon vor diesem Durchlauf da waren (gerade erst gesehene fehlen nicht)
            gone = self.store.niche_missing(n["id"], st["sweep_start"])
            self.store.niche_mark_gone(n["id"], gone, now)
            st["leaves"] = merge_leaves(st["new_leaves"])
        elif st["new_leaves"] and not st.get("leaves"):
            st["leaves"] = merge_leaves(st["new_leaves"])
        pages = st["sweep_pages"]
        every = max(FULL_MIN, min(FULL_MAX, pages * PAGE_SECONDS))
        up_day = self.uploads_day(n["id"], now)
        st.update(last_full=now, last_full_pages=pages, last_full_complete=st["sweep_ok"], full_every=every,
                  next_full=now + every, last_gone=len(gone), vinted_total=st.get("vinted_total_run", 0),
                  first_done=st.get("first_done") or now)
        new_every = 1800 if up_day >= NEW_FAST else 3600 if up_day >= NEW_SLOW else None
        if new_every and new_every < every:
            st["new_every"] = new_every
            st["next_new"] = now + new_every
        else:
            st.pop("new_every", None)
            st.pop("next_new", None)
        self.store.add_niche_sweep(n["id"], now, "ende", 0, st["sweep_seen"], st["sweep_new"], len(gone),
                                   st["sweep_ok"])
        for k in ("queue", "new_leaves", "sweep_seen", "sweep_new", "fails", "vinted_total_run"):
            st.pop(k, None)

    def step_new(self, n: dict) -> None:
        """Neueste Seite der Nische: neue Mitglieder sofort, schnell Verschwundene nachprüfen."""
        st = n["state"]
        q = self.query(n)
        listings, pag = self._fetch(n, q, 1)
        now = time.time()
        seen, new = self._take(n, listings, now)
        _, prev = self.store.get_snapshot(n["id"])
        cur = [l.id for l in listings]
        gone: list[int] = []
        if prev:
            open_ = set(self.store.niche_open(n["id"]))
            gone = [i for i in disappeared(prev, cur) if i in open_]
            self.store.niche_mark_gone(n["id"], gone, now)
        self.store.put_snapshot(n["id"], cur, now)
        st["last_new"] = now
        st["next_new"] = now + float(st.get("new_every") or 3600)
        self.store.add_niche_sweep(n["id"], now, "neu", 1, seen, new, len(gone), True)

    # ---------- Auswerten ----------
    def uploads_day(self, nid: str, now: float | None = None) -> float:
        now = now or time.time()
        rows = self.store.query("SELECT COUNT(*) FROM niche_items WHERE niche=? AND est_upload >= ?", nid,
                                now - 7 * 86400)
        return rows[0][0] / 7.0 if rows else 0.0

    def _sales(self, nid: str) -> list[dict]:
        cond = self.e.boerse.cond()
        offer = self.e.config.get("offer_discount", "auto")
        out = []
        for s in self.store.niche_sales(nid):
            if not usable(s["title"] or "", s.get("size") or "", s["price"] or 0):
                continue
            paid = paid_price(s["price"], offer)
            cg = cond_group(s.get("cond") or "")
            up = s.get("est_upload")
            hours = (s["ts"] - up) / 3600 if up and s["ts"] > up else s.get("hours")
            out.append({**s, "paid": paid, "adj": paid / cond.get(cg, 1.0), "cg": cg, "hours": hours})
        return out

    def _kurs(self, sales: list[dict], now: float) -> dict:
        recent = [s for s in sales if now - s["ts"] < 60 * 86400]
        by_day: dict[str, list[dict]] = defaultdict(list)
        for s in sales:
            by_day[day_of(s["ts"])].append(s)
        ticks = []
        for d in sorted(by_day):
            xs = by_day[d]
            hs = [x["hours"] for x in xs if x["hours"] is not None]
            ticks.append({"day": d, "n_new": 0, "ask_med": None, "n_sold": len(xs),
                          "sold_med": round(statistics.median(x["adj"] for x in xs), 2),
                          "hours_med": round(statistics.median(hs), 1) if hs else None})
        out: dict = {"n60": len(recent), "series": []}
        if len(recent) >= MIN_SALES:
            logs = sorted(math.log(s["adj"]) for s in recent if s["adj"] > 0)
            q1, q3 = logs[len(logs) // 4], logs[(3 * len(logs)) // 4]
            sd = max(0.15, min(1.0, (q3 - q1) / 1.349)) if q3 > q1 else 0.3
            ser = kurs_series(ticks, sd_default=sd)
            if ser:
                last = ser[-1]
                out.update(series=ser, kurs=last["kurs"], lo=last["lo"], hi=last["hi"],
                           chg7=change(ser, 7), chg30=change(ser, 30))
        else:
            out["series"] = [{"day": t["day"], "kurs": None, "n_sold": t["n_sold"], "sold_med": t["sold_med"]}
                             for t in ticks]
        m30 = [s["adj"] for s in sales if now - s["ts"] < 30 * 86400]
        out["med30"] = round(statistics.median(m30), 2) if m30 else None
        out["n30"] = len(m30)
        out["n7"] = sum(1 for s in sales if now - s["ts"] < 7 * 86400)
        hs = [s["hours"] for s in recent if s["hours"] is not None]
        out["hours_med"] = round(statistics.median(hs), 1) if hs else None
        return out

    def _cost(self, n: dict, now: float) -> dict:
        st = n["state"]
        pages, checks = self.store.niche_cost(n["id"], now - 86400)
        age_h = (now - n["created"]) / 3600
        pages_full = st.get("last_full_pages") or st.get("sweep_pages") or 0   # erster Durchlauf: bisherige Seiten
        every = float(st.get("full_every") or max(FULL_MIN, min(FULL_MAX, pages_full * PAGE_SECONDS)))
        est = pages_full * 86400 / every
        if st.get("new_every"):
            est += 86400 / float(st["new_every"])
        est += max(checks if age_h >= 24 else 0, (st.get("last_gone") or 0) * 86400 / every)
        return {"day_measured": pages + checks if age_h >= 24 else None, "day_est": round(est),
                "so_far": pages + checks}

    def _state_text(self, n: dict, now: float) -> str:
        st, sp = n["state"], n["spec"]
        if st.get("queue"):
            p, q = st.get("sweep_pages", 0), len(st["queue"])
            first = "Erster Durchlauf" if not st.get("last_full") else "Durchlauf"
            return f"{first} läuft – {p} {'Seite' if p == 1 else 'Seiten'} geladen, noch {q} {'Preisband' if q == 1 else 'Preisbänder'}"
        if not st.get("last_full"):
            return "wartet auf den ersten Durchlauf"
        mins = round((now - st["last_full"]) / 60)
        when = f"vor {mins} Min." if mins < 120 else f"vor {round(mins / 60)} Std."
        txt = ("vollständig erfasst " if st.get("last_full_complete") else "teilweise erfasst ") + when
        if sp["brand_key"] and not sp.get("brand_id"):
            txt += " · ohne Markenfilter (Marken-ID unbekannt)"
        return txt

    def summary(self, n: dict, counts: dict | None = None) -> dict:
        now = time.time()
        st, sp = n["state"], n["spec"]
        if counts is None:
            counts = self.store.niche_counts()
        total, active = counts.get(n["id"], (0, 0))
        k = self._kurs(self._sales(n["id"]), now)
        k.pop("series", None)
        return {"id": n["id"], "name": sp["name"], "spec": sp, "created": n["created"], "active": n["active"],
                "members": total, "open": active or 0, "vinted_total": st.get("vinted_total"),
                "uploads_day": round(self.uploads_day(n["id"], now), 1), "state": self._state_text(n, now),
                "running": bool(st.get("queue") or st.get("running")), "err": st.get("err"),
                "last_full": st.get("last_full"), "next_full": st.get("next_full"),
                "complete": st.get("last_full_complete"), "cost": self._cost(n, now), **k}

    def overview(self, owner: str | None = None, viewer: str | None = None) -> dict:
        """Alle Nischen – oder mit ``owner`` nur die eines Kontos (für Kunden)."""
        counts = self.store.niche_counts()
        ns = [n for n in list(self.niches.values()) if owner is None or _has(n["state"].get("owners"), owner)]
        rows = []
        for n in ns:
            r = self.summary(n, counts)
            r["mine"] = viewer is None or _has(n["state"].get("owners"), viewer)
            if owner is None:
                r["owners"] = n["state"].get("owners") or []
            rows.append(r)
        share = float(self.e.config.get("nische_share", 0.2))
        if owner is not None:                  # Kunden: Kosten nur der eigenen, Kapazität des ganzen Servers
            return {"niches": rows, "share": share,
                    "capacity_day": round(self.e.budget_now * share * 1440),
                    "cost_day": sum(r["cost"]["day_est"] for r in rows)}
        return {"niches": rows, "share": share,
                "capacity_day": round(self.e.budget_now * share * 1440),
                "cost_day": sum(r["cost"]["day_est"] for r in rows)}

    def detail(self, nid: str) -> dict:
        n = self.niches.get(nid)
        if not n:
            raise ValueError("Nische nicht gefunden")
        from .market import _host
        host = "www." + _host(self.e.config["domain"])
        now = time.time()
        sales = self._sales(nid)
        k = self._kurs(sales, now)
        cond = self.e.boerse.cond()
        ship = float(self.e.config.get("ship_in") or 0)
        members = self.store.niche_members(nid)
        open_ = [m for m in members if m["gone"] is None and m["price"] and m["status"] in ("aktiv", None)]
        prices = sorted(m["price"] for m in open_)
        ask = None
        if prices:
            ask = {"n": len(prices), "p25": prices[len(prices) // 4], "med": prices[len(prices) // 2],
                   "p75": prices[(3 * len(prices)) // 4], "min": prices[0]}
        offers = []
        for m in open_:
            if not usable(m["title"] or "", m["size"] or "", m["price"]):
                continue
            o = {"id": m["item"], "title": m["title"], "price": m["price"], "cond": m["cond"], "size": m["size"],
                 "image": m["image"], "buy": round(m["price"] + (m["fee"] or 0) + ship, 2),
                 "age_h": round((now - m["est_upload"]) / 3600, 1) if m["est_upload"] else None,
                 "url": f"https://{host}/items/{m['item']}"}
            if k.get("kurs"):
                fair = k["kurs"] * cond.get(cond_group(m["cond"] or ""), 1.0)
                if not fair * 0.4 <= m["price"] < fair * 0.85:
                    continue
                o.update(fair=round(fair, 2), below=round(1 - m["price"] / fair, 3))
            offers.append(o)
        offers.sort(key=lambda o: -o["below"] if "below" in o else o["price"])
        sold = [{"id": s["id"], "title": s["title"], "price": s["price"], "paid": s["paid"], "cond": s.get("cond"),
                 "size": s.get("size"), "hours": s["hours"], "ts": s["ts"], "list_price": s.get("list_price"),
                 "url": f"https://{host}/items/{s['id']}"} for s in sales[:60]]
        return {**self.summary(n), **k, "ask": ask, "offers": offers[:24], "sales": sold, "cond": cond,
                "vinted_url": self.vinted_url(n), "sweeps": self._recent_sweeps(nid)}

    def _recent_sweeps(self, nid: str) -> list[dict]:
        rows = self.store.query("SELECT ts, kind, pages, n_seen, n_new, n_gone, complete FROM niche_sweeps "
                                "WHERE niche=? AND kind IN ('ende','neu','marke') ORDER BY ts DESC LIMIT 12", nid)
        return [dict(zip(("ts", "kind", "pages", "seen", "new", "gone", "complete"), tuple(r))) for r in rows]

    # ---------- Hilfen für die Eingabe ----------
    def find_categories(self, q: str, limit: int = 15) -> list[dict]:
        cats = self.e.categories()
        words = normalize(q or "").split()
        if not words:
            return []
        out = []
        for c in cats:
            p = normalize(c["path"])
            if all(w in p for w in words):
                last = normalize(c["title"])
                score = (0 if any(last.startswith(w) for w in words) else 1, c.get("depth", 0), len(p))
                out.append((score, {"id": int(c["id"]), "path": c["path"]}))
        out.sort(key=lambda x: x[0])
        return [x[1] for x in out[:limit]]

    def find_brands(self, q: str, limit: int = 12) -> list[dict]:
        now = time.time()
        if not self._brands or now - self._brands[0] > 600:
            rows = self.store.brand_counts(now - 14 * 86400, limit=5000)
            self._brands = (now, [(bk, name, c) for bk, name, c in rows if name])
        key = brand_key(q or "")
        if not key:
            return []
        hits = [(0 if bk.startswith(key) else 1, -c, name) for bk, name, c in self._brands[1] if key in bk]
        hits.sort()
        return [{"name": h[2], "n": -h[1]} for h in hits[:limit]]


def merge_leaves(leaves: list[list]) -> list[list]:
    """Benachbarte kleine Preisbänder zusammenlegen (spart Seiten im nächsten Durchlauf)."""
    plain = sorted((l for l in leaves if not l[2]), key=lambda l: l[0])
    other = [l for l in leaves if l[2]]
    out: list[list] = []
    for l in plain:
        if out and out[-1][1] is not None and abs(l[0] - out[-1][1] - 0.01) < 0.006 \
                and (out[-1][3] or 0) + (l[3] or 0) < MERGE_TARGET:
            out[-1] = [out[-1][0], l[1], [], (out[-1][3] or 0) + (l[3] or 0)]
        else:
            out.append(list(l))
    return out + other
