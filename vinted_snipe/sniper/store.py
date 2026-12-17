"""Lokale Datenbank des Snipers (~/.vinted-snipe/sniper.db): Einstellungen, eigene Suchen, Treffer,
gekaufte Artikel. Bleibt beim Kunden – nichts davon geht an den Server."""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path

DEFAULT_DB = Path(os.path.expanduser("~")) / ".vinted-snipe" / "sniper.db"
HIT_DAYS = 14

DEFAULTS: dict = {
    "domain": "de",
    "rate": 25,                 # Abrufe pro Minute (Vinted bremst ab etwa 35)
    "min_profit": 10.0,         # Mindestgewinn in €
    "min_conf": 0.5,            # Mindest-Sicherheit der Schätzung
    "budget": 0.0,              # höchster Kaufpreis (0 = egal)
    "ship_in": 4.5,             # Versand, den du beim Kauf zahlst
    "offers": True,             # auch Inserate melden, die erst mit einem Angebot Gewinn bringen
    "offer_max": 0.2,           # Angebot höchstens so weit unter dem Preis (0,2 = 20 %)
    "hide_kids": True,
    "hide_accessory": True,
    "hide_fake": False,
    "hide_business": False, "alert_old": False,
    "auto": True,               # Nischen aus dem Datenpaket suchen
    "niche_count": 20,
    "niche_roots": [],          # Bereiche (leer = alle)
    "niche_off": [],            # abgewählte Nischen
    "pruefen": "nach",          # Inseratsseite prüfen: aus | nach (dem Alarm) | vor (dem Alarm)
    "sound": True,
    "alerts": {"telegram": {"on": False, "token": "", "chat": ""},
               "discord": {"on": False, "url": ""},
               "ntfy": {"on": False, "server": "https://ntfy.sh", "topic": ""}},
    "paket": {"source": "", "server": "", "name": "", "password": "", "token": ""},
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS watches (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, spec TEXT, enabled INTEGER DEFAULT 1, created REAL);
CREATE TABLE IF NOT EXISTS hits (
    id INTEGER PRIMARY KEY, found REAL, watch TEXT, watch_name TEXT, title TEXT, brand TEXT, price REAL,
    fee REAL, size TEXT, cond TEXT, url TEXT, photo TEXT, business INTEGER, fav INTEGER, age REAL,
    latency REAL, est TEXT, profit REAL, score REAL, action TEXT, baseline INTEGER DEFAULT 0,
    alerted INTEGER DEFAULT 0, state TEXT DEFAULT 'neu', checked TEXT);
CREATE INDEX IF NOT EXISTS hits_found ON hits(found);
CREATE TABLE IF NOT EXISTS portfolio (
    id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER, title TEXT, url TEXT, photo TEXT, bought REAL,
    buy_price REAL, costs REAL, value REAL, list_price REAL, state TEXT DEFAULT 'gekauft',
    sold_price REAL, sold REAL, note TEXT);
CREATE TABLE IF NOT EXISTS stats_hour (
    hour INTEGER PRIMARY KEY, polls INTEGER DEFAULT 0, fresh INTEGER DEFAULT 0, new_items INTEGER DEFAULT 0,
    hits INTEGER DEFAULT 0, alerts INTEGER DEFAULT 0, errors INTEGER DEFAULT 0, throttled INTEGER DEFAULT 0,
    lat_sum REAL DEFAULT 0, lat_n INTEGER DEFAULT 0, profit REAL DEFAULT 0);
"""


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            out[k] = _merge(base[k], v)
        else:
            out[k] = v
    return out


class SniperStore:
    def __init__(self, path: str | Path = DEFAULT_DB):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(SCHEMA)
        if not self.get("install_id"):
            self.put("install_id", secrets.token_hex(8))

    # ---------- Einstellungen ----------
    def get(self, k: str, default=None):
        with self._lock:
            r = self._db.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
        return json.loads(r[0]) if r else default

    def put(self, k: str, v) -> None:
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (k, json.dumps(v, ensure_ascii=False)))

    def settings(self) -> dict:
        return _merge(DEFAULTS, self.get("settings", {}) or {})

    def save_settings(self, changes: dict) -> dict:
        cur = _merge(DEFAULTS, self.get("settings", {}) or {})
        new = _merge(cur, changes)
        self.put("settings", new)
        return new

    # ---------- eigene Suchen ----------
    def watches(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM watches ORDER BY id").fetchall()
        return [{"id": r["id"], "name": r["name"], "spec": json.loads(r["spec"] or "{}"),
                 "enabled": bool(r["enabled"])} for r in rows]

    def save_watch(self, name: str, spec: dict, wid: int | None = None, enabled: bool = True) -> int:
        with self._lock:
            if wid:
                self._db.execute("UPDATE watches SET name=?, spec=?, enabled=? WHERE id=?",
                                 (name, json.dumps(spec, ensure_ascii=False), int(enabled), wid))
                return wid
            cur = self._db.execute("INSERT INTO watches (name, spec, enabled, created) VALUES (?,?,?,?)",
                                   (name, json.dumps(spec, ensure_ascii=False), int(enabled), time.time()))
            return cur.lastrowid

    def set_watch_enabled(self, wid: int, on: bool) -> None:
        with self._lock:
            self._db.execute("UPDATE watches SET enabled=? WHERE id=?", (int(on), wid))

    def delete_watch(self, wid: int) -> None:
        with self._lock:
            self._db.execute("DELETE FROM watches WHERE id=?", (wid,))

    # ---------- Treffer ----------
    def has_hit(self, item_id: int) -> bool:
        with self._lock:
            return self._db.execute("SELECT 1 FROM hits WHERE id=?", (item_id,)).fetchone() is not None

    def add_hit(self, h: dict) -> bool:
        cols = ("id", "found", "watch", "watch_name", "title", "brand", "price", "fee", "size", "cond", "url",
                "photo", "business", "fav", "age", "latency", "est", "profit", "score", "action", "baseline",
                "alerted", "state", "checked")
        vals = [h.get(c) for c in cols]
        vals[cols.index("est")] = json.dumps(h.get("est") or {}, ensure_ascii=False)
        vals[cols.index("checked")] = json.dumps(h["checked"], ensure_ascii=False) if h.get("checked") else None
        vals[cols.index("state")] = h.get("state") or "neu"
        with self._lock:
            cur = self._db.execute(f"INSERT OR IGNORE INTO hits ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                                   vals)
            return cur.rowcount > 0

    def update_hit(self, item_id: int, **kw) -> None:
        if not kw:
            return
        for k in ("est", "checked"):
            if k in kw and not isinstance(kw[k], str) and kw[k] is not None:
                kw[k] = json.dumps(kw[k], ensure_ascii=False)
        sets = ", ".join(f"{k}=?" for k in kw)
        with self._lock:
            self._db.execute(f"UPDATE hits SET {sets} WHERE id=?", (*kw.values(), item_id))

    def hits(self, since: float = 0.0, limit: int = 200, include_hidden: bool = False) -> list[dict]:
        q = "SELECT * FROM hits WHERE found > ?" + ("" if include_hidden else " AND state != 'ausgeblendet'")
        with self._lock:
            rows = self._db.execute(q + " ORDER BY found DESC LIMIT ?", (since, limit)).fetchall()
        return [self._hit(r) for r in rows]

    def hit(self, item_id: int) -> dict | None:
        with self._lock:
            r = self._db.execute("SELECT * FROM hits WHERE id=?", (item_id,)).fetchone()
        return self._hit(r) if r else None

    @staticmethod
    def _hit(r) -> dict:
        d = dict(r)
        d["est"] = json.loads(d.get("est") or "{}")
        d["checked"] = json.loads(d["checked"]) if d.get("checked") else None
        d["baseline"] = bool(d.get("baseline"))
        d["business"] = bool(d.get("business"))
        return d

    def cleanup(self, now: float | None = None) -> None:
        now = now or time.time()
        with self._lock:
            self._db.execute("DELETE FROM hits WHERE found < ? AND state IN ('neu', 'gesehen', 'ausgeblendet')",
                             (now - HIT_DAYS * 86400,))
            self._db.execute("DELETE FROM stats_hour WHERE hour < ?", (int(now // 3600) - 24 * 30,))

    # ---------- gekaufte Artikel ----------
    def portfolio(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute("SELECT * FROM portfolio ORDER BY bought DESC").fetchall()]

    def add_bought(self, row: dict) -> int:
        cols = ("item_id", "title", "url", "photo", "bought", "buy_price", "costs", "value", "list_price", "state",
                "note")
        with self._lock:
            cur = self._db.execute(f"INSERT INTO portfolio ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                                   [row.get(c) for c in cols])
            return cur.lastrowid

    def update_bought(self, pid: int, **kw) -> None:
        allowed = {"buy_price", "costs", "list_price", "state", "sold_price", "sold", "note", "value"}
        kw = {k: v for k, v in kw.items() if k in allowed}
        if not kw:
            return
        with self._lock:
            self._db.execute(f"UPDATE portfolio SET {', '.join(f'{k}=?' for k in kw)} WHERE id=?", (*kw.values(), pid))

    def delete_bought(self, pid: int) -> None:
        with self._lock:
            self._db.execute("DELETE FROM portfolio WHERE id=?", (pid,))

    # ---------- Statistik ----------
    def count(self, now: float, **inc) -> None:
        hour = int(now // 3600)
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO stats_hour (hour) VALUES (?)", (hour,))
            sets = ", ".join(f"{k} = {k} + ?" for k in inc)
            self._db.execute(f"UPDATE stats_hour SET {sets} WHERE hour=?", (*inc.values(), hour))

    def stats(self, now: float, hours: int = 24) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM stats_hour WHERE hour > ? ORDER BY hour",
                                    (int(now // 3600) - hours,)).fetchall()
        return [dict(r) for r in rows]

    def close(self) -> None:
        with self._lock:
            self._db.close()
