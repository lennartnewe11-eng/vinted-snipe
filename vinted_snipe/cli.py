"""Kommandozeile: ``python -m vinted_snipe [web|search] ...``"""

from __future__ import annotations

import argparse
import json
import sys
import time

from .analysis import REFERENCES, AnalysisOptions, DisplayFilter, analyze
from .scraper import CONDITIONS, DOMAINS, SearchQuery, VintedClient, VintedError, query_from_vinted_url


def _money(v, cur):
    return "–" if v is None else f"{v:,.2f} {cur}".replace(",", "X").replace(".", ",").replace("X", ".")


def cmd_search(a: argparse.Namespace) -> int:
    if a.url:
        query = query_from_vinted_url(a.url)
    else:
        if not a.query:
            print("Fehler: Suchbegriff oder --url angeben.", file=sys.stderr)
            return 2
        query = SearchQuery(
            text=" ".join(a.query), domain=a.domain, price_from=a.price_from,
            price_to=a.price_to, conditions=a.condition or [], order=a.order,
        )
    try:
        listings, pagination = VintedClient(delay=a.delay).search(query, pages=a.pages)
    except VintedError as e:
        print(f"Fehler: {e}", file=sys.stderr)
        return 1

    result = analyze(listings, AnalysisOptions(
        query_text=query.text,
        match_all_words=not a.all_titles,
        exclude_words=a.exclude.split(",") if a.exclude else [],
        reference=a.reference,
        group_by_condition=a.by_condition,
        min_discount=a.min_discount,
    ))
    shown = DisplayFilter(
        only_deals=not a.all, max_price=a.max_price, hide_promoted=a.no_promoted,
        hide_business=a.no_business, hide_suspicious=a.no_suspicious,
        size_contains=a.size or "", brand_contains=a.brand or "",
    ).apply(result["items"])[: a.limit]

    if a.json:
        result["items"] = shown
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    s, cur = result["stats"], result["currency"]
    print(f"\nSuche: {query.text!r} auf {DOMAINS[query.domain][0]}")
    print(f"Geladen: {result['fetched']} Inserate · ausgewertet: {result['relevant']} "
          f"(aussortiert: {result['filtered_out']})"
          + (f" · insgesamt auf Vinted: {pagination.get('total_entries')}" if pagination.get("total_entries") else ""))
    print(f"  Durchschnitt:               {_money(s['mean'], cur)}")
    print(f"  Durchschnitt ohne Ausreißer: {_money(s['mean_clean'], cur)}  ({s['outliers']} Ausreißer)")
    print(f"  Median:                     {_money(s['median'], cur)}")
    print(f"  Mittlere 50 %:              {_money(s['p25'], cur)} – {_money(s['p75'], cur)}")
    print(f"  Spanne:                     {_money(s['min'], cur)} – {_money(s['max'], cur)}")
    if a.by_condition:
        print("  Nach Zustand (Median):")
        for cond, st in result["stats_by_condition"].items():
            print(f"    {cond:<22} {_money(st['median'], cur):>12}  ({st['count']} Inserate)")
    label = "Treffer" if a.all else f"Deals (≥ {a.min_discount:g} % unter {result['reference_label']})"
    print(f"\n{label}: {len(shown)}\n")
    for d in shown:
        flag = " ⚠ verdächtig billig" if d["suspicious"] else ""
        promo = " [beworben]" if d["promoted"] else ""
        disc = d["discount_pct"] or 0
        print(f"  {_money(d['price'], cur):>11}  {-disc:+5.0f} %  {d['title'][:48]:<48}  "
              f"{d['brand'][:16]:<16} {d['size'][:8]:<8} {d['condition']}{promo}{flag}")
        print(f"               {d['url']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="vinted_snipe", description="Findet besonders günstige Vinted-Inserate.")
    sub = p.add_subparsers(dest="cmd")

    w = sub.add_parser("web", help="Weboberfläche starten (Standard)")
    w.add_argument("--host", default="127.0.0.1")
    w.add_argument("--netz", action="store_true",
                   help="im Heimnetz/Internet erreichbar machen (braucht ein Admin-Konto, siehe „nutzer“)")
    w.add_argument("--port", type=int, default=8000)
    w.add_argument("--no-browser", action="store_true", help="Browser nicht automatisch öffnen")
    w.add_argument("--delay", type=float, default=1.0, help="Pause zwischen Seitenabrufen (Sek.)")
    w.add_argument("--db", help="Pfad zur Datenbank (Standard: ~/.vinted-snipe/data.db)")
    w.add_argument("--dienst", action="store_true", help=argparse.SUPPRESS)   # vom Hintergrunddienst gesetzt
    w.add_argument("--schlaf-erlauben", action="store_true",
                   help="Rechner nicht wach halten, während das Programm läuft")

    d = sub.add_parser("dienst", help="Dauerbetrieb (Mac und Windows): im Hintergrund, auch zugeklappt")
    d.add_argument("aktion", nargs="?", default="status", choices=["start", "stop", "status", "entfernen", "log", "lauf"])
    d.add_argument("--port", type=int, default=8000)
    d.add_argument("--zugeklappt", choices=["ja", "nein"], help="ohne Rückfrage festlegen")
    d.add_argument("--mit-akku", action="store_true", help="zugeklappt auch ohne Netzteil weiterlaufen")
    d.add_argument("--akku-min", type=int, default=30, help="mit Akku nur bis zu diesem Ladestand (Prozent)")
    d.add_argument("--no-browser", action="store_true", help="Oberfläche danach nicht öffnen")
    d.add_argument("--netz", choices=["ja", "nein"], help="Windows: im Netz erreichbar (Server-Betrieb, mit Anmeldung)")
    d.add_argument("--beim-hochfahren", choices=["ja", "nein"], help="Windows: schon beim Hochfahren starten, ohne Anmeldung")

    n = sub.add_parser("nutzer", help="Konten für den Server-Betrieb (Anmeldung mit Passwort)")
    n.add_argument("aktion", choices=["neu", "liste", "loeschen", "passwort", "grenze"])
    n.add_argument("name", nargs="?")
    n.add_argument("--rolle", choices=["admin", "kunde"], default="kunde")
    n.add_argument("--kurse", type=int, help="Kunden: höchstens so viele Kurse auf Abruf (Standard 3)")
    n.add_argument("--db", help="Pfad zur Datenbank (Standard: ~/.vinted-snipe/data.db)")

    pk = sub.add_parser("paket", help="Datenpaket für den Sniper als Datei erstellen (aus den Marktdaten)")
    pk.add_argument("--out", default="vinted-paket.json.gz", help="Zieldatei (Standard: vinted-paket.json.gz)")
    pk.add_argument("--db", help="Pfad zur Datenbank (Standard: ~/.vinted-snipe/data.db)")

    pr = sub.add_parser("pruefen", help="Prüfen: Lässt Vinted diesen Rechner abrufen, stimmen die Daten?")
    pr.add_argument("--reparieren", action="store_true",
                    help="Nachprüfungen ohne echte Inseratsseite (z. B. während einer Sperre) entfernen")
    pr.add_argument("--ohne-abruf", action="store_true", help="keinen Testabruf bei Vinted machen")
    pr.add_argument("--db", help="Pfad zur Datenbank (Standard: ~/.vinted-snipe/data.db)")

    sn = sub.add_parser("sniper", help="Sniper starten: meldet neue Inserate mit Gewinn in Sekunden")
    sn.add_argument("--port", type=int, default=8100)
    sn.add_argument("--host", default="127.0.0.1")
    sn.add_argument("--paket", help="Datenpaket aus einer Datei laden (statt vom Server)")
    sn.add_argument("--server", help="Adresse des Servers mit dem Datenpaket, z. B. https://deine-domain.de")
    sn.add_argument("--db", help="Pfad zur Sniper-Datenbank (Standard: ~/.vinted-snipe/sniper.db)")
    sn.add_argument("--no-browser", action="store_true", help="Oberfläche nicht automatisch öffnen")

    s = sub.add_parser("search", help="Suche in der Kommandozeile")
    s.add_argument("query", nargs="*", help="Suchbegriff, z. B. nike dunk")
    s.add_argument("--url", help="Vinted-Such-URL mit allen Filtern übernehmen")
    s.add_argument("--domain", default="de", choices=sorted(DOMAINS))
    s.add_argument("--pages", type=int, default=3, help="Seiten à 96 Inserate (Standard 3)")
    s.add_argument("--order", default="newest_first", choices=["newest_first", "relevance"])
    s.add_argument("--price-from", type=float, help="Preisspanne der Vergleichsbasis: ab")
    s.add_argument("--price-to", type=float, help="Preisspanne der Vergleichsbasis: bis")
    s.add_argument("--condition", action="append", choices=sorted(CONDITIONS),
                   help="Zustand (mehrfach möglich)")
    s.add_argument("--exclude", help="Wörter ausschließen, kommagetrennt (z. B. kinder,defekt)")
    s.add_argument("--all-titles", action="store_true",
                   help="Auch Inserate werten, deren Titel nicht alle Suchwörter enthält")
    s.add_argument("--reference", default="median", choices=list(REFERENCES))
    s.add_argument("--by-condition", action="store_true", help="Vergleichspreis je Zustand")
    s.add_argument("--min-discount", type=float, default=30.0, help="Deal ab x %% unter Vergleichspreis")
    s.add_argument("--max-price", type=float, help="Nur Treffer bis zu diesem Preis")
    s.add_argument("--size", help="Größen, kommagetrennt (z. B. 42,42.5)")
    s.add_argument("--brand", help="Marke enthält …")
    s.add_argument("--no-promoted", action="store_true", help="Beworbene Inserate ausblenden")
    s.add_argument("--no-business", action="store_true", help="Gewerbliche Verkäufer ausblenden")
    s.add_argument("--no-suspicious", action="store_true", help="Verdächtig billige ausblenden")
    s.add_argument("--all", action="store_true", help="Alle Inserate statt nur Deals zeigen")
    s.add_argument("--limit", type=int, default=30)
    s.add_argument("--delay", type=float, default=1.0)
    s.add_argument("--json", action="store_true", help="Ausgabe als JSON")
    return p


def _console_safe() -> None:
    """Windows: Zeichen wie ✓ oder € dürfen eine alte Eingabeaufforderung nicht zum Absturz bringen."""
    for f in (sys.stdout, sys.stderr):
        try:
            f.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def _ask_password(confirm: bool = True) -> str:
    import getpass
    while True:
        pw = getpass.getpass("Passwort (mind. 8 Zeichen, wird nicht angezeigt): ")
        if len(pw) < 8:
            print("Zu kurz – bitte mindestens 8 Zeichen.")
            continue
        if confirm and getpass.getpass("Passwort wiederholen: ") != pw:
            print("Die beiden Eingaben stimmen nicht überein.")
            continue
        return pw


def cmd_nutzer(a: argparse.Namespace) -> int:
    from .konten import Konten, konten_path
    from .store import DEFAULT_DB
    kt = Konten(konten_path(a.db or DEFAULT_DB))
    try:
        if a.aktion == "liste":
            us = kt.list()
            if not us:
                print("Noch keine Konten. Erstes Admin-Konto anlegen mit:  nutzer neu DEINNAME --rolle admin")
            for u in us:
                extra = f", höchstens {u['max_niches']} Kurse" if u["role"] == "kunde" else ""
                print(f"  {u['name']:<24} {u['role']}{extra}")
            return 0
        if not a.name:
            print("Bitte einen Namen angeben, z. B.:  nutzer neu lennart --rolle admin", file=sys.stderr)
            return 2
        if a.aktion == "neu":
            role = a.rolle if kt.count() else "admin"
            if role != a.rolle:
                print("Das erste Konto wird ein Admin-Konto.")
            u = kt.add(a.name, _ask_password(), role, a.kurse)
            print(f"✓ Konto „{u['name']}“ angelegt ({u['role']}).")
        elif a.aktion == "loeschen":
            kt.delete(a.name)
            print(f"✓ Konto „{a.name}“ gelöscht.")
        elif a.aktion == "passwort":
            kt.set_password(a.name, _ask_password())
            print(f"✓ Neues Passwort für „{a.name}“ gesetzt. Alte Anmeldungen sind abgemeldet.")
        elif a.aktion == "grenze":
            if a.kurse is None:
                print("Bitte mit --kurse ZAHL angeben.", file=sys.stderr)
                return 2
            kt.update(a.name, max_niches=a.kurse)
            print(f"✓ „{a.name}“ kann jetzt höchstens {a.kurse} Kurse verfolgen.")
        return 0
    except ValueError as e:
        print(f"Fehler: {e}", file=sys.stderr)
        return 2
    except (KeyboardInterrupt, EOFError):
        print("\nAbgebrochen.")
        return 1


def cmd_paket(a) -> int:
    """Datenpaket aus den Marktdaten bauen und als Datei speichern (z. B. zum Weitergeben)."""
    from .paket import encode
    from .server import App
    kw = {"db_path": a.db} if a.db else {}
    t0 = time.time()
    print("Erstelle das Datenpaket aus den Marktdaten …")
    app = App(start_feed=False, **kw)
    pkg = app.build_paket()
    body, etag = encode(pkg)
    with open(a.out, "wb") as f:
        f.write(body)
    st = pkg["stats"]
    print(f"✓ {a.out}: {len(body) // 1024} KB · {st['tickers']} Werte · {st['comps']} Vergleichsartikel · "
          f"{st['niches']} Nischen · {round(time.time() - t0)} s")
    return 0


def main(argv: list[str] | None = None) -> int:
    _console_safe()
    args = build_parser().parse_args(argv)
    if args.cmd == "dienst":
        from . import dienst
        if args.zugeklappt is not None:
            args.zugeklappt = args.zugeklappt == "ja"
        for k in ("netz", "beim_hochfahren"):
            if getattr(args, k) is not None:
                setattr(args, k, getattr(args, k) == "ja")
        return dienst.main(args)
    if args.cmd == "nutzer":
        return cmd_nutzer(args)
    if args.cmd == "paket":
        return cmd_paket(args)
    if args.cmd == "pruefen":
        from . import pruefen
        from .store import DEFAULT_DB
        return pruefen.run(args.db or DEFAULT_DB, fix=args.reparieren, fetch=not args.ohne_abruf)
    if args.cmd == "sniper":
        from .sniper.web import serve as sniper_serve
        return sniper_serve(host=args.host, port=args.port, db_path=args.db, paket_file=args.paket,
                            server=args.server, open_browser=not args.no_browser)
    if args.cmd == "search":
        try:
            return cmd_search(args)
        except ValueError as e:
            print(f"Fehler: {e}", file=sys.stderr)
            return 2
    from .server import serve
    if args.cmd == "web":
        kw = {"db_path": args.db} if args.db else {}
        host = "0.0.0.0" if args.netz else args.host
        serve(host, args.port, open_browser=not args.no_browser, delay=args.delay,
              service=args.dienst, keep_awake=not args.schlaf_erlauben, **kw)
    else:
        serve()
    return 0
