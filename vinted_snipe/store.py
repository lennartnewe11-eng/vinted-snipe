"""Lokale SQLite-Datenbank: beobachtete Inserate, Like-Verlauf, Nutzeraktionen, Einstellungen."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

from .scraper import Listing

DEFAULT_DB = Path(os.environ.get("VINTED_SNIPE_DB", Path.home() / ".vinted-snipe" / "data.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
    id            INTEGER PRIMARY KEY,
    domain        TEXT NOT NULL,
    title         TEXT NOT NULL,
    brand         TEXT,
    size          TEXT,
    condition     TEXT,
    price         REAL NOT NULL,
    total_price   REAL,
    currency      TEXT,
    url           TEXT,
    image         TEXT,
    business      INTEGER DEFAULT 0,
    promoted      INTEGER DEFAULT 0,
    favs          INTEGER DEFAULT 0,
    first_favs    INTEGER DEFAULT 0,
    first_seen    REAL NOT NULL,
    last_seen     REAL NOT NULL,
    seen_in_new   INTEGER DEFAULT 0,   -- 1 = beim Erscheinen in "Neueste" beobachtet
    hot           INTEGER DEFAULT 0,   -- Vinted-Flamme
    badge         TEXT,
    offers        INTEGER,
    demand_text   TEXT,
    upload_text   TEXT,
    category_path TEXT,
    detail_checked REAL,
    gone          INTEGER DEFAULT 0,
    reserved      INTEGER DEFAULT 0,
    sources       TEXT DEFAULT '[]',
    ref_median    REAL,
    ref_mean      REAL,
    ref_n         INTEGER,
    ref_method    TEXT
);
CREATE INDEX IF NOT EXISTS idx_listings_first_seen ON listings(first_seen);
CREATE INDEX IF NOT EXISTS idx_listings_last_seen ON listings(last_seen);

CREATE TABLE IF NOT EXISTS fav_history (
    listing_id INTEGER NOT NULL,
    ts         REAL NOT NULL,
    favs       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fav_history ON fav_history(listing_id, ts);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL NOT NULL,
    type       TEXT NOT NULL,          -- click | save | hide | search
    listing_id INTEGER,
    payload    TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);

CREATE TABLE IF NOT EXISTS id_clock (
    ts     REAL NOT NULL,
    max_id INTEGER NOT NULL
);

-- Verkaufs-Prognose: Merkmale eines Inserats kurz nach Upload und später das Ergebnis
CREATE TABLE IF NOT EXISTS observations (
    listing_id INTEGER PRIMARY KEY,
    ts         REAL NOT NULL,
    age_min    REAL,
    x          TEXT NOT NULL,
    p          REAL,
    label      INTEGER,          -- 1 = in der ersten Stunde verkauft, 0 = nicht
    labeled_ts REAL
);

-- Reihenfolge der letzten Abfrage je Quelle (zum Erkennen verschwundener = verkaufter Inserate)
CREATE TABLE IF NOT EXISTS snapshots (
    source_key TEXT PRIMARY KEY,
    ts         REAL NOT NULL,
    ids        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS impressions (
    listing_id INTEGER PRIMARY KEY,
    first_ts   REAL NOT NULL,
    last_ts    REAL NOT NULL,
    count      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

LISTING_COLUMNS = (
    "id", "domain", "title", "brand", "size", "condition", "price", "total_price", "currency",
    "url", "image", "business", "promoted", "favs", "first_favs", "first_seen", "last_seen",
    "seen_in_new", "hot", "badge", "offers", "demand_text", "upload_text", "category_path",
    "detail_checked", "gone", "reserved", "sources", "ref_median", "ref_mean", "ref_n", "ref_method",
)

DEFAULT_ID_RATE = 700.0  # neue Inserats-IDs pro Sekunde (grob, wird laufend kalibriert)


class Store:
    def __init__(self, path: Path | str = DEFAULT_DB):
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self.lock = threading.RLock()
        self._migrate()

    def _migrate(self) -> None:
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(listings)")}
        for name, typ in (("gone_at", "REAL"), ("sold_state", "TEXT"), ("pick", "INTEGER DEFAULT 0"),
                          ("ref_ts", "REAL")):
            if name not in cols:
                self._db.execute(f"ALTER TABLE listings ADD COLUMN {name} {typ}")

    # ---------- Inserate ----------
    def upsert_listings(self, listings: list[Listing], domain: str, source_key: str | None,
                        from_new_feed: bool, baseline: bool, now: float | None = None,
                        pick: bool = False) -> list[int]:
        """Speichert Inserate. Gibt IDs zurück, die zum ersten Mal gesehen wurden.

        ``baseline``: Die Quelle wurde schon einmal abgefragt – neue IDs sind also wirklich
        gerade erschienen (und nicht nur beim ersten Abruf entdeckt).
        """
        now = now or time.time()
        new_ids: list[int] = []
        with self.lock:
            self._db.execute("BEGIN")
            try:
                for l in listings:
                    row = self._db.execute("SELECT favs, sources FROM listings WHERE id=?", (l.id,)).fetchone()
                    if row is None:
                        sources = [source_key] if source_key else []
                        self._db.execute(
                            """INSERT INTO listings (id, domain, title, brand, size, condition, price,
                               total_price, currency, url, image, business, promoted, favs, first_favs,
                               first_seen, last_seen, seen_in_new, hot, badge, sources, pick)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (l.id, domain, l.title, l.brand, l.size, l.condition, l.price, l.total_price,
                             l.currency, l.url, l.image, int(l.business_seller), int(l.promoted),
                             l.favourites, l.favourites, now, now, int(from_new_feed and baseline),
                             int(l.hot), l.badge, json.dumps(sources), int(pick)))
                        self._db.execute("INSERT INTO fav_history VALUES (?,?,?)", (l.id, now, l.favourites))
                        new_ids.append(l.id)
                    else:
                        sources = json.loads(row["sources"] or "[]")
                        if source_key and source_key not in sources:
                            sources.append(source_key)
                        self._db.execute(
                            """UPDATE listings SET price=?, total_price=?, title=?, favs=?, last_seen=?,
                               promoted=?, hot=MAX(hot, ?), badge=COALESCE(NULLIF(?, ''), badge),
                               sources=?, gone=0, pick=MAX(pick, ?),
                               gone_at=CASE WHEN sold_state IN ('weg','verkauft','reserviert') THEN NULL ELSE gone_at END,
                               sold_state=CASE WHEN sold_state IN ('weg','verkauft','reserviert') THEN NULL ELSE sold_state END
                               WHERE id=?""",
                            (l.price, l.total_price, l.title, l.favourites, now, int(l.promoted),
                             int(l.hot), l.badge, json.dumps(sources[-20:]), int(pick), l.id))
                        if l.favourites != row["favs"]:
                            self._db.execute("INSERT INTO fav_history VALUES (?,?,?)", (l.id, now, l.favourites))
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return new_ids

    # ---------- Verkauft-Erkennung ----------
    def get_snapshot(self, key: str) -> list[int]:
        with self.lock:
            r = self._db.execute("SELECT ids FROM snapshots WHERE source_key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else []

    def put_snapshot(self, key: str, ids: list[int], now: float | None = None) -> None:
        with self.lock:
            self._db.execute("INSERT OR REPLACE INTO snapshots VALUES (?,?,?)",
                             (key, now or time.time(), json.dumps(ids)))

    def mark_gone(self, ids: list[int], now: float | None = None) -> list[int]:
        """Inserate, die aus der Suche verschwunden sind (meist: verkauft). Gibt markierte IDs zurück."""
        now = now or time.time()
        out = []
        with self.lock:
            for i in ids:
                cur = self._db.execute(
                    "UPDATE listings SET gone_at=?, sold_state='weg' WHERE id=? AND sold_state IS NULL", (now, i))
                if cur.rowcount:
                    out.append(i)
        return out

    def set_sold_state(self, listing_id: int, state: str | None, now: float | None = None) -> None:
        """state: verkauft | reserviert | geloescht | None (doch noch verfügbar)."""
        with self.lock:
            if state is None:
                self._db.execute("UPDATE listings SET sold_state=NULL, gone_at=NULL WHERE id=?", (listing_id,))
            else:
                self._db.execute("UPDATE listings SET sold_state=?, gone_at=COALESCE(gone_at, ?) WHERE id=?",
                                 (state, now or time.time(), listing_id))

    # ---------- Beobachtungen für die Prognose ----------
    def add_observation(self, listing_id: int, x: list[float], p: float, age_min: float,
                        now: float | None = None) -> None:
        with self.lock:
            self._db.execute("INSERT OR IGNORE INTO observations (listing_id, ts, age_min, x, p) VALUES (?,?,?,?,?)",
                             (listing_id, now or time.time(), age_min, json.dumps(x), p))

    def observed_ids(self, ids: list[int]) -> set[int]:
        out: set[int] = set()
        with self.lock:
            for k in range(0, len(ids), 500):
                chunk = ids[k:k + 500]
                out |= {r[0] for r in self._db.execute(
                    f"SELECT listing_id FROM observations WHERE listing_id IN ({','.join('?' * len(chunk))})", chunk)}
        return out

    def open_observations(self) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self._db.execute(
                """SELECT o.*, l.url, l.first_seen, l.gone_at, l.sold_state, l.brand, l.gone
                   FROM observations o JOIN listings l ON l.id = o.listing_id WHERE o.label IS NULL""")]

    def label_observation(self, listing_id: int, label: int, now: float | None = None) -> None:
        with self.lock:
            self._db.execute("UPDATE observations SET label=?, labeled_ts=? WHERE listing_id=?",
                             (label, now or time.time(), listing_id))

    def labeled_brands(self, since: float) -> list[tuple[str, int]]:
        with self.lock:
            return [(r[0] or "", r[1]) for r in self._db.execute(
                """SELECT l.brand, o.label FROM observations o JOIN listings l ON l.id=o.listing_id
                   WHERE o.label IN (0, 1) AND o.ts >= ?""", (since,))]

    def recent_sales(self, since: float) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self._db.execute(
                "SELECT * FROM listings WHERE gone_at >= ? AND sold_state IN ('weg','verkauft','reserviert')",
                (since,))]

    def update_details(self, listing_id: int, **fields) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.lock:
            self._db.execute(f"UPDATE listings SET {cols} WHERE id=?", (*fields.values(), listing_id))
            if fields.get("favs") is not None:
                self._db.execute("INSERT INTO fav_history VALUES (?,?,?)",
                                 (listing_id, time.time(), fields["favs"]))

    def update_refs(self, refs: dict[int, tuple]) -> None:
        now = time.time()
        with self.lock:
            self._db.execute("BEGIN")
            self._db.executemany(
                "UPDATE listings SET ref_median=?, ref_mean=?, ref_n=?, ref_method=?, ref_ts=? WHERE id=?",
                [(*v, now, k) for k, v in refs.items()])
            self._db.execute("COMMIT")

    def ref_targets(self, seen_since: float, stale_before: float, limit: int) -> list[dict]:
        """Inserate, deren Vergleichspreis fehlt oder veraltet ist – die neuesten zuerst."""
        with self.lock:
            return [dict(r) for r in self._db.execute(
                "SELECT * FROM listings WHERE last_seen >= ? AND (ref_ts IS NULL OR ref_ts < ?) "
                "ORDER BY first_seen DESC LIMIT ?", (seen_since, stale_before, limit))]

    def index_pool(self, since: float, limit: int) -> list[dict]:
        """Nur die Spalten, die der Preis-Index braucht (schnell, auch bei sehr vielen Inseraten)."""
        with self.lock:
            return [dict(r) for r in self._db.execute(
                "SELECT id, title, brand, size, condition, price, sources FROM listings "
                "WHERE first_seen >= ? ORDER BY first_seen DESC LIMIT ?", (since, limit))]

    def count_new_since(self, ts: float) -> int:
        with self.lock:
            return self._db.execute("SELECT COUNT(*) FROM listings WHERE first_seen >= ?", (ts,)).fetchone()[0]

    def listings_since(self, since: float, domain: str | None = None) -> list[dict]:
        q = "SELECT * FROM listings WHERE last_seen >= ?"
        args: list = [since]
        if domain:
            q += " AND domain = ?"
            args.append(domain)
        with self.lock:
            return [dict(r) for r in self._db.execute(q, args)]

    def get_listings(self, ids: list[int]) -> dict[int, dict]:
        if not ids:
            return {}
        out = {}
        with self.lock:
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                q = f"SELECT * FROM listings WHERE id IN ({','.join('?' * len(chunk))})"
                out.update({r["id"]: dict(r) for r in self._db.execute(q, chunk)})
        return out

    def fav_history(self, listing_id: int) -> list[tuple[float, int]]:
        with self.lock:
            return [(r["ts"], r["favs"]) for r in self._db.execute(
                "SELECT ts, favs FROM fav_history WHERE listing_id=? ORDER BY ts", (listing_id,))]

    def prune(self, max_age_days: float = 7) -> None:
        """Alte Inserate löschen (gemerkte, angeklickte usw. bleiben). Das Radar sammelt sehr viel –
        ohne Aufräumen würde die Datenbank in Wochen auf Hunderttausende Einträge wachsen."""
        cutoff = time.time() - max_age_days * 86400
        with self.lock:
            self._db.execute("DELETE FROM listings WHERE last_seen < ? AND id NOT IN "
                             "(SELECT listing_id FROM events WHERE listing_id IS NOT NULL) AND id NOT IN "
                             "(SELECT listing_id FROM observations WHERE label IN (0, 1))", (cutoff,))
            self._db.execute("DELETE FROM fav_history WHERE ts < ?", (cutoff,))
            self._db.execute("DELETE FROM id_clock WHERE ts < ?", (time.time() - 2 * 86400,))
            self._db.execute("DELETE FROM observations WHERE ts < ?", (time.time() - 45 * 86400,))
            # ohne Ergebnis (nicht geprüft, gelöscht): nach einem Tag weg
            self._db.execute("DELETE FROM observations WHERE (label IS NULL OR label = -1) AND ts < ?",
                             (time.time() - 86400,))

    def count_flames(self, since: float) -> int:
        """Inserate mit Vinted-Flamme oder Angebots-Hinweis seit ``since``."""
        with self.lock:
            return self._db.execute(
                "SELECT COUNT(*) FROM listings WHERE last_seen >= ? AND "
                "(hot = 1 OR offers > 0 OR demand_text IS NOT NULL)", (since,)).fetchone()[0]

    def count_listings(self) -> int:
        with self.lock:
            return self._db.execute("SELECT COUNT(*) FROM listings").fetchone()[0]

    # ---------- Upload-Zeit über die Inserats-ID schätzen ----------
    def record_id_clock(self, max_id: int, ts: float | None = None) -> None:
        with self.lock:
            self._db.execute("INSERT INTO id_clock VALUES (?,?)", (ts or time.time(), max_id))

    def id_clock(self) -> tuple[float, int, float] | None:
        """(Referenzzeit, Referenz-ID, IDs pro Sekunde) aus den letzten Beobachtungen."""
        with self.lock:
            rows = self._db.execute(
                "SELECT ts, max_id FROM id_clock WHERE ts > ? ORDER BY ts",
                (time.time() - 6 * 3600,)).fetchall()
        if not rows:
            return None
        # obere Hüllkurve: je Zeitpunkt die bis dahin höchste ID
        pts, best = [], 0
        for r in rows:
            best = max(best, r["max_id"])
            pts.append((r["ts"], best))
        t_last, id_last = pts[-1]
        rate = DEFAULT_ID_RATE
        first = next(((t, i) for t, i in pts if t_last - t >= 600), None)
        if first and id_last > first[1]:
            rate = (id_last - first[1]) / (t_last - first[0])
        return t_last, id_last, rate

    # ---------- Nutzeraktionen ----------
    def add_event(self, type_: str, listing_id: int | None = None, payload: dict | None = None) -> None:
        with self.lock:
            self._db.execute("INSERT INTO events (ts, type, listing_id, payload) VALUES (?,?,?,?)",
                             (time.time(), type_, listing_id, json.dumps(payload or {}, ensure_ascii=False)))

    def events(self, since: float = 0, types: tuple[str, ...] | None = None) -> list[dict]:
        q = "SELECT * FROM events WHERE ts >= ?"
        args: list = [since]
        if types:
            q += f" AND type IN ({','.join('?' * len(types))})"
            args += list(types)
        q += " ORDER BY ts"
        with self.lock:
            rows = [dict(r) for r in self._db.execute(q, args)]
        for r in rows:
            r["payload"] = json.loads(r["payload"] or "{}")
        return rows

    def record_impressions(self, ids: list[int], now: float | None = None, min_gap: float = 600) -> None:
        """Merkt, dass Inserate oben im Feed gezeigt wurden (höchstens einmal je 10 Min. gezählt)."""
        now = now or time.time()
        with self.lock:
            for i in ids:
                self._db.execute(
                    "INSERT INTO impressions (listing_id, first_ts, last_ts, count) VALUES (?,?,?,1) "
                    "ON CONFLICT(listing_id) DO UPDATE SET count = count + (CASE WHEN ? - last_ts >= ? THEN 1 ELSE 0 END), "
                    "last_ts = CASE WHEN ? - last_ts >= ? THEN ? ELSE last_ts END",
                    (i, now, now, now, min_gap, now, min_gap, now))

    def impressions(self, ids: list[int]) -> dict[int, int]:
        out: dict[int, int] = {}
        with self.lock:
            for k in range(0, len(ids), 500):
                chunk = ids[k:k + 500]
                for r in self._db.execute(
                        f"SELECT listing_id, count FROM impressions WHERE listing_id IN ({','.join('?' * len(chunk))})", chunk):
                    out[r[0]] = r[1]
        return out

    def clear_events(self) -> None:
        with self.lock:
            self._db.execute("DELETE FROM events")

    # ---------- Einstellungen ----------
    def get_setting(self, key: str, default=None):
        with self.lock:
            row = self._db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set_setting(self, key: str, value) -> None:
        with self.lock:
            self._db.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                             "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                             (key, json.dumps(value, ensure_ascii=False)))
