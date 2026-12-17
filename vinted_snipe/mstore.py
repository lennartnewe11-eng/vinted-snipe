"""Marktdaten: jedes gesehene Inserat, jede Nachprüfung, jeder erkannte Verkauf.

Eigene Datei (``market.db`` neben ``data.db``), damit das alte Radar unberührt bleibt.

* ``items``  – alle gesehenen Inserate (kompakt, nach einigen Tagen gelöscht, sofern nicht verkauft)
* ``sales``  – bestätigte Verkäufe mit Preis und Zeit bis zum Verkauf (bleiben dauerhaft)
* ``checks`` – Ergebnis jeder Nachprüfung (verkauft ja/nein nach x Stunden) für Verkaufsquoten
* ``daily``  – Tageszahlen je Marke und Kategorie, damit Trends auch nach dem Löschen bleiben
* ``history`` – Inserate mit bekanntem Ausgang (verkauft, verschwunden, gelöscht, nachgeprüft); bleiben
  dauerhaft, auch wenn ``items`` nach der Speicherdauer aufgeräumt wird
* ``tickers`` / ``ticks`` – Börse: Werte (Produkte, Marken, eigene) und ihre Tageswerte (dauerhaft)

Sicherungen (``backup``) kopieren die dauerhaften Tabellen in eine eigene kleine Datei.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id          INTEGER PRIMARY KEY,
    title       TEXT NOT NULL,
    brand       TEXT,
    brand_key   TEXT,
    seg         TEXT,               -- Scan-Bereich (Kategorie-ID)
    cat         INTEGER,            -- Kategorie-ID des Bereichs
    cat_path    TEXT,               -- genaue Kategorie (aus der Inseratsseite, falls geprüft)
    size        TEXT,
    cond        TEXT,
    price       REAL NOT NULL,
    price_first REAL NOT NULL,
    fee         REAL,
    image       TEXT,
    favs        INTEGER DEFAULT 0,
    business    INTEGER DEFAULT 0,
    first_seen  REAL NOT NULL,
    last_seen   REAL NOT NULL,
    status      TEXT DEFAULT 'aktiv',  -- aktiv | weg (aus der Liste verschwunden) | verkauft | entfernt
    gone_at     REAL,
    check_due   REAL,                  -- geplante Nachprüfung (Stichprobe für Verkaufsquoten)
    checked_at  REAL,
    value       REAL,                  -- geschätzter Wiederverkaufswert
    profit      REAL,
    score       REAL,
    basis       TEXT,                  -- JSON: worauf die Schätzung beruht
    scored_at   REAL
);
CREATE INDEX IF NOT EXISTS items_score ON items(status, score);
CREATE INDEX IF NOT EXISTS items_seen ON items(first_seen);
CREATE INDEX IF NOT EXISTS items_check ON items(check_due);
CREATE INDEX IF NOT EXISTS items_group ON items(brand_key, cat);

CREATE TABLE IF NOT EXISTS sales (
    id          INTEGER PRIMARY KEY,
    ts          REAL NOT NULL,         -- geschätzter Verkaufszeitpunkt
    title       TEXT,
    brand       TEXT,
    brand_key   TEXT,
    cat         INTEGER,
    cat_path    TEXT,
    size        TEXT,
    cond        TEXT,
    price       REAL NOT NULL,         -- Verkaufspreis (letzter Preis)
    list_price  REAL,                  -- Preis beim Einstellen
    hours       REAL,                  -- Stunden vom ersten Sehen bis (spätestens) zum Verkauf
    fast        INTEGER DEFAULT 0      -- verschwand schon beim nächsten Abruf aus der Liste
);
CREATE INDEX IF NOT EXISTS sales_group ON sales(brand_key, cat);
CREATE INDEX IF NOT EXISTS sales_ts ON sales(ts);

CREATE TABLE IF NOT EXISTS checks (
    item_id   INTEGER NOT NULL,
    ts        REAL NOT NULL,
    age_h     REAL NOT NULL,
    brand_key TEXT,
    cat       INTEGER,
    price     REAL,
    sold      INTEGER NOT NULL,       -- 1 verkauft, 0 noch zu haben, -1 gelöscht/ausgeblendet
    reason    TEXT                    -- weg | stichprobe | deal | vorab | erneut
);
CREATE INDEX IF NOT EXISTS checks_group ON checks(brand_key, cat);

CREATE TABLE IF NOT EXISTS daily (
    day       TEXT NOT NULL,
    brand_key TEXT NOT NULL,
    cat       INTEGER NOT NULL,
    listed    INTEGER DEFAULT 0,
    med_price REAL,
    PRIMARY KEY (day, brand_key, cat)
);

CREATE TABLE IF NOT EXISTS history (
    id          INTEGER PRIMARY KEY,
    title       TEXT,
    brand       TEXT,
    brand_key   TEXT,
    cat         INTEGER,
    cat_path    TEXT,
    size        TEXT,
    cond        TEXT,
    price_first REAL,
    price       REAL,
    first_seen  REAL,
    last_seen   REAL,
    status      TEXT,
    gone_at     REAL,
    checked_at  REAL
);

CREATE TABLE IF NOT EXISTS tickers (
    id         TEXT PRIMARY KEY,
    kind       TEXT NOT NULL,          -- produkt | marke | eigen
    name       TEXT,
    data       TEXT,                   -- JSON: Marke, Kategorie, Wörter, Kategorien …
    created    REAL,
    seen       REAL,                   -- zuletzt beim Suchen nach Werten bestätigt
    pinned     INTEGER DEFAULT 0,      -- Merkliste (wird gezielt abgefragt)
    hidden     INTEGER DEFAULT 0,
    backfilled INTEGER DEFAULT 0       -- ältere Verkäufe schon nachgetragen
);

CREATE TABLE IF NOT EXISTS ticks (
    ticker    TEXT NOT NULL,
    day       TEXT NOT NULL,
    n_new     INTEGER,                 -- neu gesehene Inserate
    ask_med   REAL,                    -- Angebotspreise (auf „sehr gut“ umgerechnet)
    ask_p25   REAL,
    ask_p75   REAL,
    n_sold    INTEGER,                 -- erkannte Verkäufe
    sold_med  REAL,                    -- geschätzt bezahlt (auf „sehr gut“ umgerechnet)
    hours_med REAL,                    -- Stunden bis zum Verkauf
    PRIMARY KEY (ticker, day)
);
CREATE INDEX IF NOT EXISTS ticks_day ON ticks(day);

CREATE TABLE IF NOT EXISTS snapshots (
    seg  TEXT PRIMARY KEY,
    ts   REAL NOT NULL,
    ids  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Markenpanel: je Abruf der neuesten Inserate einer Marke (für die Börse)
CREATE TABLE IF NOT EXISTS panel_polls (
    brand_key TEXT NOT NULL,
    ts        REAL NOT NULL,
    n         INTEGER,                 -- Inserate auf der Seite
    n_new     INTEGER,                 -- davon seit dem letzten Abruf neu
    n_fresh   INTEGER,                 -- davon frisch eingestellt (höchstens 6 Std. alt)
    rate      REAL,                    -- geschätzte neue Inserate der Marke pro Stunde
    complete  INTEGER,                 -- 1: alle seit dem letzten Abruf gesehen, 0: Seite reichte nicht
    prices    TEXT                     -- JSON [[Preis, Zustand], …] der frisch eingestellten
);
CREATE INDEX IF NOT EXISTS panel_polls_b ON panel_polls(brand_key, ts);

-- Kurs auf Abruf: Nischen (Marke › Kategorie › Modell), die vollständig verfolgt werden
CREATE TABLE IF NOT EXISTS niches (
    id       TEXT PRIMARY KEY,
    spec     TEXT NOT NULL,            -- JSON: Marke, Kategorien, Modellwörter, ausgeschlossene Wörter
    state    TEXT,                     -- JSON: Preisbänder, laufender Durchlauf, Termine
    created  REAL,
    active   INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS niche_items (
    niche      TEXT NOT NULL,
    item       INTEGER NOT NULL,
    first_seen REAL,
    last_seen  REAL,                   -- zuletzt in einem Durchlauf gesehen
    gone       REAL,                   -- fehlte im letzten vollständigen Durchlauf (dann nachgeprüft)
    est_upload REAL,                   -- geschätzter Upload-Zeitpunkt (aus der Inserats-ID)
    PRIMARY KEY (niche, item)
);
CREATE INDEX IF NOT EXISTS niche_items_item ON niche_items(item);
CREATE TABLE IF NOT EXISTS niche_sweeps (
    niche    TEXT NOT NULL,
    ts       REAL NOT NULL,
    kind     TEXT,                     -- voll | neu | marke
    pages    INTEGER,                  -- Anfragen bei Vinted
    n_seen   INTEGER,
    n_new    INTEGER,
    n_gone   INTEGER,
    complete INTEGER
);
CREATE INDEX IF NOT EXISTS niche_sweeps_n ON niche_sweeps(niche, ts);
"""


def market_db_path(main_db) -> Path:
    p = Path(main_db)
    return p.with_name("market.db") if str(main_db) != ":memory:" else Path(":memory:")


class MarketStore:
    def __init__(self, path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL" if self.path != ":memory:" else "PRAGMA journal_mode=MEMORY")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self.lock = threading.RLock()
        with self.lock:
            self._db.executescript(SCHEMA)
            cols = {r[1] for r in self._db.execute("PRAGMA table_info(checks)")}
            if "reason" not in cols:          # ältere Datenbank
                self._db.execute("ALTER TABLE checks ADD COLUMN reason TEXT")
            if "panel" not in {r[1] for r in self._db.execute("PRAGMA table_info(items)")}:
                self._db.execute("ALTER TABLE items ADD COLUMN panel INTEGER")   # Stichprobe des Markenpanels
            if "found" not in {r[1] for r in self._db.execute("PRAGMA table_info(sales)")}:
                self._db.execute("ALTER TABLE sales ADD COLUMN found REAL")      # wann der Verkauf erkannt wurde
            self._db.execute("CREATE INDEX IF NOT EXISTS sales_found ON sales(found)")
            self._db.execute("CREATE INDEX IF NOT EXISTS items_panel_due ON items(check_due) WHERE panel IN (1,2)")

    # ---------- Einstellungen ----------
    def get_setting(self, key, default=None):
        with self.lock:
            r = self._db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def set_setting(self, key, value) -> None:
        with self.lock:
            self._db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, json.dumps(value)))

    # ---------- Inserate ----------
    def upsert(self, rows: list[dict], now: float) -> list[int]:
        """Neue Inserate anlegen, bekannte auffrischen. Gibt die IDs der neuen zurück."""
        if not rows:
            return []
        rows = list({r["id"]: r for r in rows}.values())   # dasselbe Inserat auf zwei Seiten: einmal
        with self.lock:
            ids = [r["id"] for r in rows]
            known = {r[0]: r for r in self._db.execute(
                f"SELECT id, price, status FROM items WHERE id IN ({','.join('?' * len(ids))})", ids)}
            new = []
            self._db.execute("BEGIN")
            try:
                for r in rows:
                    k = known.get(r["id"])
                    if k is None:
                        self._db.execute(
                            "INSERT INTO items (id,title,brand,brand_key,seg,cat,size,cond,price,price_first,fee,"
                            "image,favs,business,first_seen,last_seen,check_due) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (r["id"], r["title"], r["brand"], r["brand_key"], r["seg"], r["cat"], r["size"],
                             r["cond"], r["price"], r["price"], r["fee"], r["image"], r["favs"], r["business"],
                             now, now, r.get("check_due")))
                        new.append(r["id"])
                    else:
                        # wieder gesehen: noch zu haben (eine "weg"-Markierung war falsch)
                        self._db.execute(
                            "UPDATE items SET last_seen=?, price=?, favs=?, "
                            "status=CASE WHEN status='weg' THEN 'aktiv' ELSE status END, "
                            # zuerst nur übers Markenpanel gesehen (ohne Kategorie): Kategorie nachtragen
                            "seg=CASE WHEN COALESCE(cat,0)=0 AND ?>0 THEN ? ELSE seg END, "
                            "cat=CASE WHEN COALESCE(cat,0)=0 AND ?>0 THEN ? ELSE cat END WHERE id=?",
                            (now, r["price"], r["favs"], r["cat"] or 0, r["seg"], r["cat"] or 0, r["cat"] or 0,
                             r["id"]))
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return new

    def set_scores(self, scores: list[tuple]) -> None:
        """(value, profit, score, basis_json, now, id)"""
        if not scores:
            return
        with self.lock:
            # Platz sparen: Begründung nur bei Inseraten mit Gewinn behalten (Bilder räumt prune() auf)
            self._db.executemany(
                "UPDATE items SET value=?1, profit=?2, score=?3, basis=CASE WHEN ?2 > 0 THEN ?4 END, scored_at=?5 "
                "WHERE id=?6", scores)

    def mark_gone(self, ids: list[int], now: float) -> list[int]:
        if not ids:
            return []
        with self.lock:
            q = f"UPDATE items SET status='weg', gone_at=? WHERE status='aktiv' AND id IN ({','.join('?' * len(ids))})"
            n = self._db.execute(q, (now, *ids)).rowcount
        return ids if n else []

    def get(self, item_id: int) -> dict | None:
        with self.lock:
            r = self._db.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
        return dict(r) if r else None

    def record_check(self, item: dict, d, now: float, fast: bool = False, reason: str = "") -> str:
        """Ergebnis einer Nachprüfung speichern. Gibt den neuen Status zurück.

        * 404 → gelöscht, * verkauft → Verkauf mit Preis,
        * reserviert → noch zu haben, in 6 Std. erneut prüfen (wird oft verkauft),
        * nicht kaufbar, aber (noch) nicht als verkauft markiert → meist läuft gerade ein Kauf:
          „unklar“, in 3 Std. erneut prüfen (nach 7 Tagen gilt es als gelöscht).
        """
        age_h = (now - item["first_seen"]) / 3600
        due = None
        if d.gone:
            status, sold = "entfernt", -1
        elif d.sold:
            status, sold = "verkauft", 1
        elif d.reserved:
            status, sold, due = "aktiv", 0, now + 6 * 3600
        elif d.closed:
            if age_h < 7 * 24:
                status, sold, due = "unklar", None, now + 3 * 3600
            else:
                status, sold = "entfernt", -1
        else:
            status, sold = "aktiv", 0
        price = d.price if d.price else item["price"]
        cat_path = " › ".join(d.category_path) if d.category_path else item.get("cat_path")
        with self.lock:
            self._db.execute(
                "UPDATE items SET status=?, checked_at=?, check_due=?, price=?, cat_path=COALESCE(?, cat_path), "
                "favs=COALESCE(?, favs), image=COALESCE(image, ?) WHERE id=?",
                (status, now, due, price, cat_path, d.favourites, getattr(d, "photo", "") or None, item["id"]))
            if sold is not None:
                self._db.execute("INSERT INTO checks VALUES (?,?,?,?,?,?,?,?)",
                                 (item["id"], now, age_h, item["brand_key"], item["cat"], price, sold, reason or None))
            if sold == 1:
                # Verkauft irgendwann zwischen "zuletzt gesehen" und jetzt
                last = item.get("gone_at") or item["last_seen"]
                ts = (min(last, now) + now) / 2 if not fast else last
                hours = max(0.0, (ts - item["first_seen"]) / 3600)
                self._db.execute(
                    "INSERT OR REPLACE INTO sales (id, ts, title, brand, brand_key, cat, cat_path, size, cond, "
                    "price, list_price, hours, fast, found) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (item["id"], ts, item["title"], item["brand"], item["brand_key"], item["cat"], cat_path,
                     item["size"], item["cond"], price, item["price_first"], hours, 1 if fast else 0, now))
        return status

    CHECK_KINDS = ("nische", "panel", "weg", "probe")
    FRESH_GONE_S = 6 * 3600       # so lange verschwundene Inserate zuerst prüfen (Verkaufszeit noch genau)

    def due_checks(self, now: float, limit: int = 20, kind: str | None = None) -> list[dict]:
        """Was als Nächstes nachgeprüft werden sollte, je Art:

        * ``nische``: im vollständigen Durchlauf einer Nische fehlende Inserate,
        * ``panel``: fällige Stichprobe des Markenpanels (Grundlage der Börse),
        * ``weg``: aus der Liste verschwundene – zuerst die der letzten Stunden, dann nach Wert,
        * ``probe``: übrige fällige Stichproben und Wiederholungen („reserviert“, Kauf läuft).

        Ohne ``kind`` alle Arten in dieser Reihenfolge. Der Scanner fragt die Arten einzeln ab und teilt
        die Nachprüfungen anteilig auf, damit keine Art die anderen dauerhaft verdrängt."""
        q = {
            "nische": ("SELECT i.*, 1 AS _niche FROM items i JOIN niche_items n ON n.item = i.id "
                       "WHERE n.gone IS NOT NULL AND i.status = 'weg' AND (i.checked_at IS NULL OR i.checked_at < n.gone) "
                       "GROUP BY i.id ORDER BY MIN(n.gone) LIMIT ?", ()),
            # „+status“: nach Termin suchen, nicht über den Status-Index (sonst alle aktiven Inserate durchgehen)
            "panel": ("SELECT * FROM items WHERE panel IN (1,2) AND check_due IS NOT NULL AND check_due <= ? "
                      "AND +status IN ('aktiv','unklar','weg') ORDER BY check_due LIMIT ?", (now,)),
            "weg": ("SELECT * FROM items WHERE status='weg' AND checked_at IS NULL "
                    "ORDER BY (gone_at >= ?) DESC, COALESCE(value,0) DESC, gone_at DESC LIMIT ?",
                    (now - self.FRESH_GONE_S,)),
            "probe": ("SELECT * FROM items WHERE check_due IS NOT NULL AND check_due <= ? "
                      "AND +status IN ('aktiv','unklar') AND COALESCE(panel,0)=0 ORDER BY check_due LIMIT ?", (now,)),
        }
        queries = [q[kind]] if kind else [q[k] for k in self.CHECK_KINDS]
        out: list[dict] = []
        seen: set[int] = set()
        with self.lock:
            for sql, args in queries:
                if len(out) >= limit:
                    break
                for r in self._db.execute(sql, (*args, limit)).fetchall():
                    if r["id"] not in seen and len(out) < limit:
                        seen.add(r["id"])
                        out.append(dict(r))
        return out

    def schedule_check(self, ids: list[int], at: float) -> None:
        """Nachprüfung vorziehen (z. B. für Deals: Wie schnell sind gute Angebote weg?)."""
        if not ids:
            return
        with self.lock:
            self._db.execute(
                f"UPDATE items SET check_due=? WHERE checked_at IS NULL AND (check_due IS NULL OR check_due > ?) "
                f"AND id IN ({','.join('?' * len(ids))})", (at, at, *ids))

    # ---------- Kurs auf Abruf (Nischen) ----------
    def niches(self) -> list[dict]:
        with self.lock:
            rows = self._db.execute("SELECT * FROM niches ORDER BY created").fetchall()
        return [{"id": r["id"], "spec": json.loads(r["spec"]), "state": json.loads(r["state"] or "{}"),
                 "created": r["created"], "active": r["active"]} for r in rows]

    def put_niche(self, n: dict) -> None:
        with self.lock:
            self._db.execute("INSERT OR REPLACE INTO niches VALUES (?,?,?,?,?)",
                             (n["id"], json.dumps(n["spec"]), json.dumps(n["state"]), n["created"], n["active"]))

    def delete_niche(self, nid: str) -> None:
        """Nische entfernen. Erkannte Verkäufe bleiben in ``sales``."""
        with self.lock:
            for t, col in (("niches", "id"), ("niche_items", "niche"), ("niche_sweeps", "niche")):
                self._db.execute(f"DELETE FROM {t} WHERE {col}=?", (nid,))

    def niche_seen(self, nid: str, members: list[tuple[int, float | None]], now: float) -> int:
        """In einem Durchlauf gesehene Mitglieder (item, geschätzter Upload). Gibt die Zahl der neuen zurück."""
        if not members:
            return 0
        with self.lock:
            ids = [m[0] for m in members]
            known = {r[0] for r in self._db.execute(
                f"SELECT item FROM niche_items WHERE niche=? AND item IN ({','.join('?' * len(ids))})", (nid, *ids))}
            self._db.execute("BEGIN")
            try:
                self._db.executemany("INSERT OR IGNORE INTO niche_items VALUES (?,?,?,?,NULL,?)",
                                     [(nid, i, now, now, up) for i, up in members if i not in known])
                self._db.executemany("UPDATE niche_items SET last_seen=?, gone=NULL WHERE niche=? AND item=?",
                                     [(now, nid, i) for i in known])
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return len(set(ids) - known)

    def niche_add(self, nid: str, rows: list[tuple]) -> int:
        """Bekannte Inserate nachtragen: (item, first_seen, last_seen, gone, est_upload)."""
        with self.lock:
            return self._db.executemany("INSERT OR IGNORE INTO niche_items VALUES (?,?,?,?,?,?)",
                                        [(nid, *r) for r in rows]).rowcount

    def niche_missing(self, nid: str, before: float) -> list[int]:
        with self.lock:
            return [r[0] for r in self._db.execute(
                "SELECT item FROM niche_items WHERE niche=? AND gone IS NULL AND last_seen < ?", (nid, before))]

    def niche_mark_gone(self, nid: str, ids: list[int], now: float) -> None:
        if not ids:
            return
        with self.lock:
            self._db.executemany("UPDATE niche_items SET gone=? WHERE niche=? AND item=? AND gone IS NULL",
                                 [(now, nid, i) for i in ids])
        self.mark_gone(ids, now)

    def niche_open(self, nid: str) -> list[int]:
        """Mitglieder, die zuletzt noch zu haben waren."""
        with self.lock:
            return [r[0] for r in self._db.execute("SELECT item FROM niche_items WHERE niche=? AND gone IS NULL",
                                                   (nid,))]

    def add_niche_sweep(self, nid: str, ts: float, kind: str, pages: int, n_seen: int, n_new: int, n_gone: int,
                        complete: bool) -> None:
        with self.lock:
            self._db.execute("INSERT INTO niche_sweeps VALUES (?,?,?,?,?,?,?,?)",
                             (nid, ts, kind, pages, n_seen, n_new, n_gone, int(complete)))

    def niche_due_exists(self) -> bool:
        with self.lock:
            return bool(self._db.execute(
                "SELECT 1 FROM niche_items n JOIN items i ON i.id = n.item WHERE n.gone IS NOT NULL "
                "AND i.status = 'weg' AND (i.checked_at IS NULL OR i.checked_at < n.gone) LIMIT 1").fetchone())

    def niche_members(self, nid: str) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self._db.execute(
                "SELECT n.item, n.first_seen AS n_first, n.last_seen AS n_last, n.gone, n.est_upload, i.title, "
                "i.price, i.fee, i.cond, i.size, i.image, i.status, i.favs FROM niche_items n "
                "LEFT JOIN items i ON i.id = n.item WHERE n.niche=?", (nid,))]

    def niche_sales(self, nid: str) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self._db.execute(
                "SELECT s.*, n.est_upload FROM sales s JOIN niche_items n ON n.item = s.id WHERE n.niche=? "
                "ORDER BY s.ts DESC", (nid,))]

    def niche_cost(self, nid: str, since: float) -> tuple[int, int]:
        """(Seitenabrufe, Nachprüfungen) seit ``since``."""
        with self.lock:
            pages = self._db.execute("SELECT COALESCE(SUM(pages),0) FROM niche_sweeps WHERE niche=? AND ts >= ?",
                                     (nid, since)).fetchone()[0]
            checks = self._db.execute(
                "SELECT COUNT(*) FROM checks c JOIN niche_items n ON n.item = c.item_id AND n.niche=? "
                "WHERE c.ts >= ? AND c.reason = 'nische'", (nid, since)).fetchone()[0]
        return int(pages), int(checks)

    def niche_counts(self) -> dict[str, tuple[int, int]]:
        """Je Nische: (Mitglieder insgesamt, davon noch zu haben)."""
        with self.lock:
            return {r[0]: (r[1], r[2]) for r in self._db.execute(
                "SELECT niche, COUNT(*), SUM(gone IS NULL) FROM niche_items GROUP BY niche")}

    # ---------- Markenpanel ----------
    def put_panel_poll(self, bk: str, ts: float, n: int, n_new: int, n_fresh: int, rate: float | None,
                       complete: bool, prices: list) -> None:
        with self.lock:
            self._db.execute("INSERT INTO panel_polls VALUES (?,?,?,?,?,?,?,?)",
                             (bk, ts, n, n_new, n_fresh, rate, int(complete), json.dumps(prices)))

    def panel_polls(self, since: float) -> list[tuple]:
        """(brand_key, ts, n, n_new, n_fresh, rate, complete, prices_json)"""
        with self.lock:
            return self._db.execute("SELECT * FROM panel_polls WHERE ts >= ? ORDER BY ts", (since,)).fetchall()

    def set_panel_sample(self, dues: list[tuple[int, float]]) -> None:
        """Inserate in die Stichprobe des Markenpanels aufnehmen: Nachprüfung zum Zeitpunkt ``due``."""
        if not dues:
            return
        with self.lock:
            self._db.executemany("UPDATE items SET panel=1, check_due=? WHERE id=? AND checked_at IS NULL",
                                 [(due, i) for i, due in dues])

    def set_panel_flag(self, item_id: int, flag: int) -> None:
        with self.lock:
            self._db.execute("UPDATE items SET panel=? WHERE id=?", (flag, item_id))

    def add_panel_outcome(self, item: dict, due: float, price: float, sold: int) -> None:
        """Ausgang einer Panel-Stichprobe, der schon vor ihrem Termin feststeht (verkauft oder gelöscht –
        das bleibt so): als Prüfung zum geplanten Alter speichern, damit die Verkaufsquoten stimmen."""
        with self.lock:
            self._db.execute("INSERT INTO checks VALUES (?,?,?,?,?,?,?,?)",
                             (item["id"], due, (due - item["first_seen"]) / 3600, item["brand_key"], item["cat"],
                              price, sold, "panel"))

    def panel_checks(self, since: float) -> list[tuple]:
        """(brand_key, age_h, sold, price, ts, item_id, cond) der Panel-Stichprobe."""
        with self.lock:
            return self._db.execute(
                "SELECT c.brand_key, c.age_h, c.sold, c.price, c.ts, c.item_id, s.cond FROM checks c "
                "LEFT JOIN sales s ON s.id = c.item_id WHERE c.reason='panel' AND c.ts >= ?", (since,)).fetchall()

    def brand_counts(self, since: float, limit: int = 2000) -> list[tuple[str, str, int]]:
        """(brand_key, Markenname, Anzahl) der zuletzt gesehenen Inserate, häufigste zuerst."""
        with self.lock:
            return self._db.execute(
                "SELECT brand_key, MAX(brand), COUNT(*) c FROM items WHERE first_seen >= ? AND brand_key != '' "
                "GROUP BY brand_key ORDER BY c DESC LIMIT ?", (since, limit)).fetchall()

    def recent_of_brand(self, bk: str, limit: int = 3) -> list[int]:
        with self.lock:
            return [r[0] for r in self._db.execute(
                "SELECT id FROM items WHERE brand_key=? AND status='aktiv' ORDER BY first_seen DESC LIMIT ?",
                (bk, limit))]

    def has_due(self, now: float) -> bool:
        with self.lock:
            return bool(self._db.execute(
                "SELECT 1 FROM items WHERE (status='weg' AND checked_at IS NULL) OR "
                "(check_due IS NOT NULL AND check_due <= ? AND status IN ('aktiv','unklar','weg')) LIMIT 1",
                (now,)).fetchone())

    def expire_checks(self, now: float, max_late_h: float = 12) -> int:
        """Stichproben, die wir nicht rechtzeitig geschafft haben, verfallen lassen."""
        with self.lock:
            return self._db.execute("UPDATE items SET check_due=NULL WHERE check_due < ? AND status != 'unklar' "
                                    "AND COALESCE(panel,0)=0", (now - max_late_h * 3600,)).rowcount

    def top(self, since: float, limit: int = 600, min_profit: float = -1e9) -> list[dict]:
        with self.lock:
            rows = self._db.execute(
                "SELECT * FROM items WHERE status IN ('aktiv','weg') AND first_seen >= ? AND score IS NOT NULL "
                "AND profit >= ? ORDER BY score DESC LIMIT ?", (since, min_profit, limit)).fetchall()
        return [dict(r) for r in rows]

    def to_rescore(self, since: float, older_than: float, limit: int = 3000) -> list[dict]:
        with self.lock:
            rows = self._db.execute(
                "SELECT * FROM items WHERE status='aktiv' AND first_seen >= ? AND (scored_at IS NULL OR scored_at < ?) "
                "AND COALESCE(cat,0) != 0 "
                "ORDER BY first_seen DESC LIMIT ?", (since, older_than, limit)).fetchall()
        return [dict(r) for r in rows]

    # ---------- Grundlage für die Bewertung ----------
    def asks(self, since: float, limit: int = 300000) -> list[tuple]:
        """(id, brand_key, cat, cond, title, price, weg) der zuletzt gesehenen Inserate, neueste zuerst.
        weg = 1: binnen 2 Tagen aus den Listen verschwunden (meist verkauft, aber nicht nachgeprüft)."""
        with self.lock:
            return self._db.execute(
                "SELECT id, brand_key, cat, cond, title, price_first, "
                "status='weg' AND gone_at - first_seen < 172800 FROM items WHERE first_seen >= ? "
                "AND COALESCE(cat,0) != 0 ORDER BY first_seen DESC LIMIT ?", (since, limit)).fetchall()

    def sales_since(self, since: float) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self._db.execute("SELECT * FROM sales WHERE ts >= ?", (since,))]

    def checks_since(self, since: float) -> list[tuple]:
        with self.lock:
            # nur unverzerrte Stichproben: Verschwundene und Deals verkaufen sich überdurchschnittlich oft
            return self._db.execute("SELECT brand_key, cat, age_h, sold FROM checks WHERE ts >= ? "
                                    "AND reason = 'stichprobe'", (since,)).fetchall()

    # ---------- Momentaufnahmen je Bereich (für "aus der Liste verschwunden") ----------
    def get_snapshot(self, seg: str) -> tuple[float, list[int]]:
        with self.lock:
            r = self._db.execute("SELECT ts, ids FROM snapshots WHERE seg=?", (seg,)).fetchone()
        return (r[0], json.loads(r[1])) if r else (0.0, [])

    def put_snapshot(self, seg: str, ids: list[int], now: float) -> None:
        with self.lock:
            self._db.execute("INSERT OR REPLACE INTO snapshots VALUES (?,?,?)", (seg, now, json.dumps(ids)))

    # ---------- Aufräumen und Tageszahlen ----------
    def roll_daily(self, now: float) -> None:
        """Tageszahlen der vergangenen Tage festschreiben (bevor Inserate gelöscht werden)."""
        with self.lock:
            done = self.get_setting("daily_done", "")
            rows = self._db.execute(
                "SELECT date(first_seen,'unixepoch','localtime') d, brand_key, cat, price_first FROM items "
                "WHERE date(first_seen,'unixepoch','localtime') > ? AND date(first_seen,'unixepoch','localtime') < "
                "date(?,'unixepoch','localtime')", (done, now)).fetchall()
            groups: dict[tuple, list[float]] = {}
            for d, b, c, p in rows:
                groups.setdefault((d, b or "", c or 0), []).append(p)
            for (d, b, c), ps in groups.items():
                ps.sort()
                self._db.execute("INSERT OR REPLACE INTO daily VALUES (?,?,?,?,?)", (d, b, c, len(ps), ps[len(ps) // 2]))
            last = max((k[0] for k in groups), default=done)
            if last and last != done:
                self.set_setting("daily_done", last)

    def prune(self, now: float, keep_days: float) -> int:
        """Alte Inserate löschen (Verkäufe und Prüfergebnisse bleiben in sales/checks)."""
        self.roll_daily(now)
        cutoff = now - keep_days * 86400
        with self.lock:
            self.archive(cutoff)
            # Inserate mit ausstehender Nachprüfung (Stichproben bis 7 Tage) bleiben bis dahin
            # Mitglieder verfolgter Nischen bleiben (ihr Verschwinden soll erkannt werden)
            n = self._db.execute("DELETE FROM items WHERE first_seen < ? AND (check_due IS NULL OR first_seen < ?) "
                                 "AND id NOT IN (SELECT item FROM niche_items)",
                                 (cutoff, now - 9 * 86400)).rowcount
            # Bilder nur so lange behalten, wie ein Inserat noch ein Deal werden kann (spart Platz)
            self._db.execute("UPDATE items SET image=NULL WHERE first_seen < ? AND image IS NOT NULL "
                             "AND (profit IS NULL OR profit <= 0) AND id NOT IN (SELECT item FROM niche_items)",
                             (now - 12 * 3600,))
            self._db.execute("DELETE FROM checks WHERE ts < ?", (now - 120 * 86400,))
        return n

    def archive(self, before: float = 1e12) -> int:
        """Inserate mit bekanntem Ausgang dauerhaft in ``history`` übernehmen."""
        with self.lock:
            return self._db.execute(
                "INSERT OR REPLACE INTO history SELECT id, title, brand, brand_key, cat, cat_path, size, cond, "
                "price_first, price, first_seen, last_seen, status, gone_at, checked_at FROM items "
                "WHERE first_seen < ? AND (status != 'aktiv' OR checked_at IS NOT NULL)", (before,)).rowcount

    # ---------- Sichern und Exportieren ----------
    BACKUP_TABLES = ("sales", "checks", "history", "daily", "settings", "tickers", "ticks", "panel_polls",
                     "niches", "niche_items", "niche_sweeps")

    def backup(self, dest_dir, full: bool = False, keep: int = 14, now: float | None = None) -> dict:
        """Sicherung in eine eigene Datei. Standard: nur die dauerhaften Daten (Verkäufe, Prüfungen,
        Verlauf, Tageszahlen, Einstellungen) – klein. ``full``: die komplette Datenbank."""
        now = now or time.time()
        dest = Path(os.path.expanduser(str(dest_dir)))
        dest.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d_%H-%M", time.localtime(now))
        prefix = "vinted-markt-komplett-" if full else "vinted-markt-"
        fn = dest / f"{prefix}{stamp}.db"
        tmp = fn.with_suffix(".tmp")
        for t in dest.glob(prefix + "*.tmp"):      # Reste abgebrochener Sicherungen
            try:
                if t == tmp or now - t.stat().st_mtime > 3600:
                    t.unlink()
            except OSError:
                pass
        with self.lock:
            self.archive(now)                      # was bisher bekannt ist, kommt mit in die Sicherung
            if full:
                dst = sqlite3.connect(str(tmp))
                self._db.backup(dst)
                dst.close()
            else:
                self._db.execute("ATTACH DATABASE ? AS bk", (str(tmp),))
                try:
                    for t in self.BACKUP_TABLES:
                        self._db.execute(f"CREATE TABLE bk.{t} AS SELECT * FROM main.{t}")
                finally:
                    self._db.execute("DETACH DATABASE bk")
        os.replace(tmp, fn)
        # alte Sicherungen derselben Art aufräumen
        old = sorted(p for p in dest.glob(prefix + "*.db") if (full or "komplett" not in p.name))
        for p in old[:-keep]:
            try:
                p.unlink()
            except OSError:
                pass
        return {"path": str(fn), "mb": round(fn.stat().st_size / 1e6, 2), "ts": now}

    def export_rows(self, what: str, offer="auto") -> tuple[list[str], list[tuple]]:
        """Spalten und Zeilen für den CSV-Export (ohne Link; den ergänzt der Server).
        Bei Verkäufen zusätzlich der geschätzt bezahlte Preis (angezeigter Preis minus üblicher Preisvorschlag)."""
        from .valuation import paid_price
        with self.lock:
            if what == "sales":
                cols = ["id", "verkauft_um", "titel", "marke", "kategorie", "groesse", "zustand", "verkaufspreis",
                        "geschaetzt_bezahlt", "angebotspreis", "stunden_bis_verkauf"]
                rows = [(*r[:8], paid_price(r[7], offer), *r[8:]) for r in self._db.execute(
                    "SELECT id, datetime(ts,'unixepoch','localtime'), title, brand, COALESCE(cat_path, cat), size, "
                    "cond, price, list_price, round(hours,1) FROM sales ORDER BY ts DESC")]
            elif what == "history":
                self.archive()
                cols = ["id", "zuerst_gesehen", "titel", "marke", "kategorie", "groesse", "zustand", "preis_anfangs",
                        "preis_zuletzt", "geschaetzt_bezahlt", "status", "verschwunden_um", "geprueft_um"]
                rows = [(*r[:9], paid_price(r[8], offer) if r[9] == "verkauft" else None, *r[9:]) for r in self._db.execute(
                    "SELECT id, datetime(first_seen,'unixepoch','localtime'), title, brand, COALESCE(cat_path, cat), "
                    "size, cond, price_first, price, status, datetime(gone_at,'unixepoch','localtime'), "
                    "datetime(checked_at,'unixepoch','localtime') FROM history ORDER BY first_seen DESC")]
            else:
                raise ValueError(what)
        return cols, [tuple(r) for r in rows]

    def touch(self, ids: list[int], now: float) -> int:
        """Bekannte Inserate wurden (tiefer in der Liste) wieder gesehen: noch zu haben."""
        if not ids:
            return 0
        with self.lock:
            return self._db.execute(
                f"UPDATE items SET last_seen=?, status=CASE WHEN status='weg' THEN 'aktiv' ELSE status END "
                f"WHERE id IN ({','.join('?' * len(ids))})", (now, *ids)).rowcount

    def known(self, ids: list[int]) -> set[int]:
        if not ids:
            return set()
        with self.lock:
            return {r[0] for r in self._db.execute(
                f"SELECT id FROM items WHERE id IN ({','.join('?' * len(ids))})", ids)}

    def size_mb(self) -> float:
        if self.path == ":memory:":
            return 0.0
        total = 0
        for suffix in ("", "-wal"):
            try:
                total += os.path.getsize(self.path + suffix)
            except OSError:
                pass
        return round(total / 1e6, 1)

    # ---------- Kennzahlen ----------
    def counts(self, now: float) -> dict:
        with self.lock:
            q = lambda sql, *a: self._db.execute(sql, a).fetchone()[0]
            return {
                "items": q("SELECT COUNT(*) FROM items"),
                "items_24h": q("SELECT COUNT(*) FROM items WHERE first_seen >= ?", now - 86400),
                "active": q("SELECT COUNT(*) FROM items WHERE status='aktiv'"),
                "sales": q("SELECT COUNT(*) FROM sales"),
                "sales_24h": q("SELECT COUNT(*) FROM sales WHERE ts >= ?", now - 86400),
                "checks": q("SELECT COUNT(*) FROM checks"),
                "gone_unchecked": q("SELECT COUNT(*) FROM items WHERE status='weg' AND checked_at IS NULL"),
                "first": q("SELECT MIN(first_seen) FROM items"),
            }

    def query(self, sql: str, *args) -> list[sqlite3.Row]:
        with self.lock:
            return self._db.execute(sql, args).fetchall()

    # ---------- Börse ----------
    _TCOLS = ("id", "kind", "name", "created", "seen", "pinned", "hidden", "backfilled")

    def _ticker(self, r) -> dict:
        d = json.loads(r["data"] or "{}")
        d.update({k: r[k] for k in self._TCOLS})
        return d

    def tickers(self) -> list[dict]:
        with self.lock:
            return [self._ticker(r) for r in self._db.execute("SELECT * FROM tickers")]

    def ticker(self, tid: str) -> dict | None:
        with self.lock:
            r = self._db.execute("SELECT * FROM tickers WHERE id=?", (tid,)).fetchone()
        return self._ticker(r) if r else None

    def upsert_tickers(self, items: list[dict], now: float, custom: bool = False) -> None:
        """Werte anlegen oder auffrischen. Merkliste/ausgeblendet bleiben erhalten (außer bei eigenen)."""
        with self.lock:
            self._db.execute("BEGIN")
            try:
                for t in items:
                    data = json.dumps({k: v for k, v in t.items() if k not in self._TCOLS}, ensure_ascii=False)
                    self._db.execute(
                        "INSERT INTO tickers (id, kind, name, data, created, seen, pinned) VALUES (?,?,?,?,?,?,?) "
                        "ON CONFLICT(id) DO UPDATE SET name=excluded.name, data=excluded.data, seen=excluded.seen"
                        + (", pinned=excluded.pinned" if custom else ""),
                        (t["id"], t["kind"], t["name"], data, now, now, int(bool(t.get("pinned")))))
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def set_ticker(self, tid: str, **fields) -> None:
        cols = {k: int(v) for k, v in fields.items() if k in ("pinned", "hidden", "backfilled")}
        if not cols:
            return
        with self.lock:
            self._db.execute(f"UPDATE tickers SET {', '.join(f'{k}=?' for k in cols)} WHERE id=?", (*cols.values(), tid))

    def mark_backfilled(self, ids: list[str], value: bool = True) -> None:
        if not ids:
            return
        with self.lock:
            self._db.execute(f"UPDATE tickers SET backfilled=? WHERE id IN ({','.join('?' * len(ids))})",
                             (int(value), *ids))

    def delete_ticker(self, tid: str) -> None:
        with self.lock:
            self._db.execute("DELETE FROM tickers WHERE id=?", (tid,))
            self._db.execute("DELETE FROM ticks WHERE ticker=?", (tid,))

    def delete_ticks(self, tid: str) -> None:
        with self.lock:
            self._db.execute("DELETE FROM ticks WHERE ticker=?", (tid,))

    def put_ticks(self, day: str, rows: list[tuple], replace: bool = True, only: list[str] | None = None) -> None:
        """Tageswerte eines Tages schreiben. replace: vorher alle (bzw. ``only``) Werte des Tages löschen."""
        with self.lock:
            self._db.execute("BEGIN")
            try:
                if replace and only:
                    self._db.execute(f"DELETE FROM ticks WHERE day=? AND ticker IN ({','.join('?' * len(only))})",
                                     (day, *only))
                elif replace:
                    self._db.execute("DELETE FROM ticks WHERE day=?", (day,))
                self._db.executemany(f"INSERT OR {'REPLACE' if replace else 'IGNORE'} INTO ticks VALUES (?,?,?,?,?,?,?,?,?)",
                                     rows)
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def has_ticks_day(self, day: str) -> bool:
        with self.lock:
            return bool(self._db.execute("SELECT 1 FROM ticks WHERE day=? LIMIT 1", (day,)).fetchone())

    def tick_keys(self, ids: list[str]) -> set[tuple[str, str]]:
        if not ids:
            return set()
        with self.lock:
            return {(r[0], r[1]) for r in self._db.execute(
                f"SELECT ticker, day FROM ticks WHERE ticker IN ({','.join('?' * len(ids))})", ids)}

    def ticks_all(self, ids: list[str] | None = None) -> dict[str, list[dict]]:
        cols = ("ticker", "day", "n_new", "ask_med", "ask_p25", "ask_p75", "n_sold", "sold_med", "hours_med")
        with self.lock:
            if ids is None:
                rows = self._db.execute("SELECT * FROM ticks ORDER BY ticker, day").fetchall()
            elif not ids:
                rows = []
            else:
                rows = self._db.execute(f"SELECT * FROM ticks WHERE ticker IN ({','.join('?' * len(ids))}) "
                                        "ORDER BY ticker, day", ids).fetchall()
        out: dict[str, list[dict]] = {}
        for r in rows:
            out.setdefault(r[0], []).append(dict(zip(cols, r)))
        return out
