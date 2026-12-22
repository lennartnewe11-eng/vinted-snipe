"""„python3 -m vinted_snipe pruefen“: Lässt Vinted diesen Rechner gerade abrufen, und stimmen die Daten?

1. Datenstand: wann zuletzt neue Inserate und Verkäufe kamen, ob der Scanner eine Sperre vermerkt hat.
2. Nachprüfungen je Tag: Lieferte Vinted statt Inseratsseiten etwas anderes (z. B. während einer Sperre),
   stehen dort viele Prüfungen ohne einen einzigen Verkauf und ohne ein gelöschtes Inserat – das kommt bei
   echten Inseratsseiten praktisch nie vor. Mit ``--reparieren`` werden diese Prüfungen entfernt und die
   verschwundenen Inserate später neu geprüft.
3. Je ein einzelner Testabruf von Startseite, Suchseite und Inseratsseite (nicht mit ``--ohne-abruf``).
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from .mstore import market_db_path
from .scraper import (DOMAINS, BlockedError, HTTPStatusError, SearchQuery, VintedClient, VintedError,
                      _TransientError, build_catalog_url, is_challenge, parse_catalog_html, parse_item_html)

# Prüfungen, die auch echt fast nie „verkauft“ oder „gelöscht“ ergeben (frische Inserate)
FRESH_REASONS = ("vorab", "marke")
MIN_CHECKS = 30


def _fmt(ts) -> str:
    return time.strftime("%d.%m. %H:%M", time.localtime(ts)) if ts else "–"


def check_days(db: sqlite3.Connection, now: float, days: int = 14) -> list[dict]:
    """Nachprüfungen je Tag; ``verdaechtig``: viele ohne Verkauf und ohne Löschung."""
    fresh = ",".join("?" * len(FRESH_REASONS))
    rows = db.execute(
        "SELECT date(ts, 'unixepoch', 'localtime') AS d, COUNT(*), SUM(sold = 1), SUM(sold = -1), "
        f"SUM(COALESCE(reason, '') NOT IN ({fresh})), "
        f"SUM(COALESCE(reason, '') NOT IN ({fresh}) AND sold != 0) "
        "FROM checks WHERE ts >= ? AND ts <= ? GROUP BY d ORDER BY d",
        (*FRESH_REASONS, *FRESH_REASONS, now - days * 86400, now)).fetchall()
    out = []
    for d, n, sold, removed, n_old, decided in rows:
        out.append({"day": d, "n": n, "sold": sold or 0, "removed": removed or 0, "n_old": n_old or 0,
                    "suspicious": (n_old or 0) >= MIN_CHECKS and not decided})
    return out


def repair(db: sqlite3.Connection, days: list[str]) -> tuple[int, int]:
    """Prüfungen der verdächtigen Tage entfernen; verschwundene Inserate wieder zur Prüfung vormerken."""
    removed = reset = 0
    for d in days:
        ids = [r[0] for r in db.execute(
            "SELECT item_id FROM checks WHERE date(ts, 'unixepoch', 'localtime') = ? AND sold = 0", (d,))]
        removed += db.execute("DELETE FROM checks WHERE date(ts, 'unixepoch', 'localtime') = ? AND sold = 0",
                              (d,)).rowcount
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            q = ",".join("?" * len(chunk))
            reset += db.execute(f"UPDATE items SET status = 'weg', checked_at = NULL, check_due = NULL "
                                f"WHERE id IN ({q}) AND status = 'aktiv' AND gone_at IS NOT NULL", chunk).rowcount
            db.execute(f"UPDATE items SET checked_at = NULL WHERE id IN ({q}) AND status = 'aktiv'", chunk)
    return removed, reset


def live_test(client: VintedClient, domain: str, item_id: int | None) -> list[tuple[str, str, bool]]:
    """Je ein Abruf ohne Wiederholung: (Seite, Ergebnis, durchgelassen)."""
    host = DOMAINS[domain][0]
    pages = [("Startseite", f"https://{host}/", "home"),
             ("Suchseite", build_catalog_url(SearchQuery(order="newest_first", domain=domain), 1), "catalog")]
    if item_id:
        pages.append(("Inseratsseite", f"https://{host}/items/{item_id}", "item"))
    out = []
    for name, url, kind in pages:
        try:
            html = client._fetch(url, False)
        except BlockedError:
            out.append((name, "Browser-Prüfung von Cloudflare – Vinted blockiert diesen Rechner", False))
            continue
        except HTTPStatusError as e:
            if kind == "item" and e.code in (404, 410):
                out.append((name, "Inserat gelöscht (normal) – die Seite selbst kam durch", True))
            else:
                out.append((name, f"abgelehnt (HTTP {e.code})", False))
            continue
        except (_TransientError, VintedError) as e:
            out.append((name, f"nicht erreichbar ({e})", False))
            continue
        if is_challenge(200, {}, html):
            out.append((name, "Browser-Prüfung statt Seite – Vinted blockiert diesen Rechner", False))
        elif kind == "catalog":
            try:
                n = len(parse_catalog_html(html, domain)[0])
                out.append((name, f"durchgelassen, {n} Inserate", n > 0))
            except VintedError as e:
                out.append((name, f"kam an, aber unbekanntes Format ({e})", False))
        elif kind == "item":
            d = parse_item_html(html)
            out.append((name, "durchgelassen, Inseratsdaten gefunden" if d.is_item
                        else "kam an, aber ohne Inseratsdaten (anderes Seitenformat)", d.is_item))
        else:
            out.append((name, "durchgelassen", True))
    return out


def run(db_path, fix: bool = False, fetch: bool = True, out=print, client: VintedClient | None = None,
        now: float | None = None) -> int:
    now = now or time.time()
    path = market_db_path(db_path)
    if not Path(path).exists():
        out(f"Keine Marktdaten gefunden ({path}).")
        return 1
    db = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    try:
        last_new = db.execute("SELECT MAX(first_seen) FROM items").fetchone()[0]
        last_sale = db.execute("SELECT COALESCE(MAX(found), MAX(ts)) FROM sales").fetchone()[0]
        new_24h = db.execute("SELECT COUNT(*) FROM items WHERE first_seen >= ?", (now - 86400,)).fetchone()[0]
        settings = dict(db.execute("SELECT key, value FROM settings WHERE key IN ('block', 'last_block', 'config')"))
        import json
        block = json.loads(settings.get("block") or "{}") or {}
        cfg = json.loads(settings.get("config") or "{}") or {}
        domain = cfg.get("domain") if cfg.get("domain") in DOMAINS else "de"
        out("Datenstand")
        out(f"  Letztes neues Inserat:  {_fmt(last_new)}  ({new_24h} in den letzten 24 Std.)")
        out(f"  Letzter Verkauf erkannt: {_fmt(last_sale)}")
        if block.get("since"):
            out(f"  ⚠ Sperre vermerkt seit {_fmt(block['since'])}, nächster Versuch {_fmt(block.get('next'))}")
        out("")
        out("Nachprüfungen je Tag (letzte 14 Tage)")
        days = check_days(db, now)
        bad = [d["day"] for d in days if d["suspicious"]]
        for d in days:
            flag = "  ← verdächtig: keine echten Inseratsseiten" if d["suspicious"] else ""
            out(f"  {d['day']}: {d['n']:>6} geprüft · {d['sold']:>5} verkauft · {d['removed']:>5} gelöscht{flag}")
        if not days:
            out("  (keine)")
        if bad:
            out("")
            if fix:
                removed, reset = repair(db, bad)
                out(f"✓ Repariert: {removed} Nachprüfungen ohne echte Inseratsseite entfernt, "
                    f"{reset} verschwundene Inserate werden neu geprüft.")
            else:
                out(f"An {len(bad)} Tag(en) sehen die Nachprüfungen nicht nach echten Inseratsseiten aus. "
                    "Entfernen mit:  python3 -m vinted_snipe pruefen --reparieren")
        # neuestes Inserat für den Testabruf
        row = db.execute("SELECT id FROM items ORDER BY first_seen DESC LIMIT 1").fetchone()
    finally:
        db.close()
    if not fetch:
        return 0
    out("")
    out("Testabruf von diesem Rechner (je eine Anfrage, ohne Login)")
    client = client or VintedClient(delay=1.0)
    res = live_test(client, domain, row[0] if row else None)
    for name, text, ok in res:
        out(f"  {'✓' if ok else '✗'} {name}: {text}")
    if any(not ok and "blockiert" in text for _, text, ok in res):
        out("")
        out("Vinted lässt von diesem Rechner keine automatischen Abrufe durch. Der Scanner pausiert dann von "
            "selbst und versucht es einzeln wieder (nach 15, 30, 60 Min., dann alle 1–2 Std.).")
    elif res and all(ok for _, _, ok in res):
        out("")
        out("Vinted lässt diesen Rechner gerade abrufen.")
    return 0
