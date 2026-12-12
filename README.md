# Vinted Snipe

Beobachtet Vinted dauerhaft und zeigt dir **gerade hochgeladene Inserate, die deutlich unter dem
üblichen Preis liegen und schon Aufmerksamkeit bekommen** (Likes, Vinted-Flamme, Angebote).
Aus deinen Suchen, Klicks und gemerkten Inseraten lernt der Feed, was dir gefällt.

![Screenshot](docs/screenshot.png)

## Start

Benötigt nur Python 3.10 oder neuer, keine weiteren Pakete.

```bash
python3 -m vinted_snipe
```

Der Browser öffnet sich auf `http://localhost:8000/`. Solange das Programm läuft, prüft es im
Hintergrund alle 2 Minuten auf neue Inserate. Die Daten liegen in `~/.vinted-snipe/data.db`.

## So funktioniert's

1. **Suche** – mehrere Begriffe, Marken und Kategorien auf einmal eingeben (z. B. Marken
   *Nike, Adidas*, Begriff *sneaker*, Kategorie *Herren › Sneaker*). Marken × Begriffe werden zu
   einzelnen Abfragen kombiniert. Du siehst Durchschnitt, Durchschnitt ohne Ausreißer, Median,
   Preisverteilung und die Werte je Abfrage.
2. **Als Feed-Quelle speichern** – ab dann fragt der Feed diese Suche dauerhaft unter
   „Neueste“ ab. Deine letzten Suchen und oft angeklickte Marken beobachtet er automatisch mit.
3. **Feed** – zeigt neue Inserate, sortiert nach einer Bewertung aus
   - **Preisvorteil**: Preis im Vergleich zu *ähnlichen* Inseraten (gleiche Marke, ähnliche
     Titelwörter, bevorzugt gleicher Zustand). Auf jeder Karte steht Ø und Median der
     Vergleichsinserate und wie viele es sind.
   - **Nachfrage**: Likes pro Stunde seit dem Upload, Vinted-Flamme, Angebots-Hinweis.
   - **Passt zu dir**: Marken, Begriffe, Größen und Preisbereich aus deinen Aktionen.
   - **Frische**: je neuer, desto besser.
4. **♡ Merken / ✕ Ausblenden / Anklicken** – jede Aktion verbessert den Feed. Was der Feed
   gelernt hat, siehst du unter „Profil & Quellen“ (und kannst es zurücksetzen).

Filter im Feed: Mindest-Preisvorteil, Upload-Zeitraum (1 Std. bis 3 Tage), Mindest-Likes,
Höchstpreis, Größen, „nur gefragte“, verdächtig billige, gepushte, gewerbliche oder beworbene
Inserate ausblenden. Optional gibt es eine Browser-Benachrichtigung bei neuen Deals.

## Likes, Flamme und Angebote

- **Likes** stehen bei jedem Inserat. Das Tool speichert den Verlauf und rechnet „Likes pro
  Stunde seit Upload“ aus. 5 Likes in 10 Minuten heißt: sehr gefragt.
- **Upload-Zeit**: Vinted zeigt sie in der Trefferliste nicht an. Das Tool nimmt den Zeitpunkt,
  zu dem ein Inserat in „Neueste“ auftaucht, und schätzt ihn zusätzlich über die fortlaufende
  Inserats-ID. Bei vielversprechenden Inseraten wird die Inseratsseite geladen („Hochgeladen vor
  8 Min.“). Gepushte oder neu eingestellte alte Inserate werden erkannt und markiert.
- **Flamme und „hat zuletzt X Angebote bekommen“**: Das Tool liest beides aus, sobald Vinted es
  mitliefert (Flamme in der Trefferliste, Angebots-Hinweis auf der Inseratsseite). Bei anonymen
  Abrufen hat Vinted diese Angaben in unseren Tests nicht ausgeliefert. Unter „Profil & Quellen“
  kannst du optional dein Vinted-Session-Cookie eintragen, dann ruft das Tool Vinted als du ab.
  Das geschieht auf eigenes Risiko; das Cookie bleibt lokal.

## Kommandozeile

Einzelne Suche ohne Oberfläche:

```bash
python3 -m vinted_snipe search nike dunk low --pages 3 --size 42,42.5 --max-price 40
```

Alle Optionen: `python3 -m vinted_snipe search --help`.
Weboberfläche mit eigener Datenbank oder anderem Port:
`python3 -m vinted_snipe web --port 8080 --db ./meine.db`.

## Hinweise

Vinted hat keine offizielle API. Das Tool liest die normalen Webseiten aus; ändert Vinted das
Format, muss `vinted_snipe/scraper.py` angepasst werden. Zwischen zwei Abrufen wartet es
1 Sekunde. Zu viele Abfragen oder ein zu kurzes Intervall können dazu führen, dass Vinted
blockiert (HTTP 403/429). Die Nutzung erfolgt auf eigene Verantwortung im Rahmen der
Nutzungsbedingungen von Vinted.

## Tests

```bash
python3 -m unittest discover -s tests
```
