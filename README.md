# Vinted Snipe

Findet Vinted-Inserate, die zu einem besonders günstigen Preis eingestellt wurden.
Das Tool lädt die aktuellen Inserate zu einer Suche, berechnet **Durchschnittspreis,
Durchschnitt ohne Ausreißer und Median** und markiert alles, was deutlich darunter liegt.

![Screenshot](docs/screenshot.png)

## Start

Benötigt nur Python 3.10 oder neuer, keine weiteren Pakete.

```bash
python3 -m vinted_snipe
```

Der Browser öffnet sich auf `http://localhost:8000/`. Andere Portnummer:
`python3 -m vinted_snipe web --port 8080`.

## Funktionen

**Suche**
- Suchbegriff, Länderseite (DE, AT, FR, IT, ES, NL, BE, LU, PT, PL, CZ, UK)
- 1–10 Seiten à 96 Inserate, sortiert nach „Neueste zuerst“ oder Relevanz
- Zustand: Neu mit/ohne Etikett, Sehr gut, Gut, Zufriedenstellend
- Wörter ausschließen (z. B. `kinder, defekt, karton`)
- „Titel/Marke muss alle Suchwörter enthalten“ sortiert unpassende Treffer aus der Statistik aus
- **Vinted-URL einfügen:** Filtere direkt auf Vinted (Kategorie, Marke, Größe, Farbe …), kopiere die
  Adresse und füge sie ein. Alle Filter werden übernommen.

**Preisanalyse**
- Durchschnitt, Durchschnitt ohne Ausreißer (IQR-Methode), Median, typische Spanne, Min./Max.
- Preisverteilung als Diagramm mit Vergleichspreis und Deal-Grenze
- Preise nach Zustand; optional wird der Vergleichspreis je Zustand berechnet
  (ein neues Teil wird dann mit anderen neuen Teilen verglichen)

**Treffer filtern** (wirkt sofort, ohne neu zu laden)
- Mindestens x % unter Vergleichspreis, Maximalpreis
- Größen (z. B. `42, 42,5, M`), Marke
- Beworbene Inserate, gewerbliche Verkäufer oder „verdächtig billige“ Inserate ausblenden
- Sortierung nach Preisvorteil, Preis, Neuheit oder Favoriten
- **Automatisch neu laden** alle 2/5/10 Minuten. Neue Inserate werden mit „NEU“ markiert, bei neuen
  Deals gibt es eine Browser-Benachrichtigung, wenn der Tab im Hintergrund ist.

„Verdächtig billig“ heißt: mehr als 80 % unter dem Vergleichspreis. Solche Inserate sind oft Fakes,
defekt, Kindergrößen oder nur der Karton und sollten genau geprüft werden.

## Kommandozeile

```bash
python3 -m vinted_snipe search nike dunk low --pages 3 --size 42,42.5 --max-price 40
```

```bash
python3 -m vinted_snipe search --url "https://www.vinted.de/catalog?search_text=levis%20501&brand_ids[]=10" --all
```

Alle Optionen: `python3 -m vinted_snipe search --help`. Mit `--json` gibt es die Rohdaten aus.

## Wie es funktioniert

Vinted hat keine offizielle API. Das Tool ruft die normale Katalogseite ab und liest die darin
eingebetteten Inseratsdaten aus. Wenn Vinted das Seitenformat ändert, muss
`vinted_snipe/scraper.py` angepasst werden.

Der Durchschnitt bezieht sich auf die geladenen Inserate (1–10 Seiten), nicht auf alle Inserate bei
Vinted. Mehr Seiten ergeben einen genaueren Wert. Ein Preisfilter („Preis ab/bis“ unter
„Erweitert“) verändert die Vergleichsbasis. Um nur günstige Treffer zu sehen, nutze den
Maximalpreis bei den Trefferfiltern.

Zwischen zwei Seitenabrufen wartet das Tool 1 Sekunde, Ergebnisse werden 2 Minuten zwischengespeichert.
Bitte nicht übertreiben: zu viele Anfragen führen dazu, dass Vinted blockiert (HTTP 403/429).
Die Nutzung erfolgt auf eigene Verantwortung im Rahmen der Nutzungsbedingungen von Vinted.

## Tests

```bash
python3 -m unittest discover -s tests
```
