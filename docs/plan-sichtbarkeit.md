# Plan: Mehr Sichtbarkeit für eigene Inserate („Verkaufs-Assistent“)

Stand: 26.12.2026. Teil 1 beschreibt, wie Vinted Inserate auswählt und sortiert. Teil 2 leitet daraus
ein Werkzeug ab, das auf den Marktdaten dieses Projekts aufbaut.

Belegstufen: **[V]** = steht auf einer Vinted-Seite, **[T]** = Technik-Blog von Vinted,
**[S]** = eigene Schlussfolgerung, nicht belegt.

---

## Teil 1: Wie Vinted Inserate anzeigt

### 1.1 Der Ablauf bei einer Suche oder im Startseiten-Feed

1. **Filtern.** Alles, was nicht zu den Filtern passt, fällt raus: Filter des Käufers (Größe, Marke,
   Farbe, Zustand, Preis) und Filter des Systems (z. B. im Land des Käufers lieferbar). Vinted nennt das
   den wichtigsten Faktor. [V1]
2. **Kandidaten holen.** Suche: Textvergleich plus Vergleich von Suchtext und **Hauptfoto** samt Marke,
   Kategorie und Farbe. [T1] Startseite: Inserate, die zu den bisherigen Klicks, Favoriten und Käufen
   dieses Mitglieds passen. [T2]
3. **Sortieren** nach geschätzter Relevanz für genau dieses Mitglied. [V1]
4. **Bezahlte und neue Inserate** werden zusätzlich hervorgehoben. [V1]

Es gibt also keine Rangliste, die für alle gleich ist. Zwei Käufer sehen bei derselben Suche
Verschiedenes.

### 1.2 Was wie stark zählt

Vinted veröffentlicht die Reihenfolge, aber keine Zahlen. [V1]

| Rang | Faktor | Beeinflussbar durch |
|---|---|---|
| 1 | Filter: Attribute des Inserats, lieferbare Länder | vollständige, richtige Angaben |
| 2 | Hervorgehobene Inhalte: **neue Inserate**, Push, Vitrine | Zeitpunkt des Einstellens, Budget |
| 3 | Attraktivität: Alter, Zahl der Interaktionen (Einblendungen, Klicks, Favoriten), Preis, Zustand | Preis, Hauptfoto |
| 4 | Persönliche Vorgeschichte des Käufers | richtige Marke, Kategorie, Größe |

Weitere genannte Faktoren ohne Rang: Beschreibung passend zur Suche, Häufigkeit des Einstellens,
Verkäufertyp, Sprache und Land beider Seiten, wem der Käufer folgt. [V1] Laut AGB werden außerdem
Mitglieder, die regelmäßig über Vinted handeln und Stornierungen vermeiden, sichtbarer. [V3]

### 1.3 Welche Artikel besonders oft gezeigt werden – und warum

- **Frisch eingestellte:** Das Alter zählt doppelt, als Merkmal der Attraktivität und weil Vinted neue
  Inserate eigens hervorhebt. [V1]
- **Vollständig ausgefüllte:** Ohne Größe oder Farbe fehlt ein Inserat in jeder Suche mit diesem
  Filter. [S, folgt aus Schritt 1]
- **Mit klarem Hauptfoto:** Nur das erste Foto ging beim beschriebenen Aufbau in den Bildvergleich
  ein. [T1] Es entscheidet außerdem über den Klick.
- **Gefragte Marke, Kategorie und Größe:** Es gibt mehr Käufer, zu deren Vorgeschichte sie passen.
  [S, folgt aus T2]
- **Zum Marktpreis oder darunter:** Preis ist ein eigenes Merkmal und führt zu mehr Klicks und
  Favoriten, die wieder ein Merkmal sind. [V1, Rückkopplung: S]
- **Beworbene:** Push (3 oder 7 Tage) steht weiter oben, vor allem bei Mitgliedern mit passenden
  Vorlieben. [V4] Die Vitrine zeigt bis zu 15 Inserate 7 Tage lang, ab 5 eingestellten Artikeln. [V5]

### 1.4 Was nicht belegt ist

Beste Uhrzeit, Wirkung einer Preissenkung auf das Ranking, „alle 24–48 Stunden aktualisieren“, Hashtags
als Ranking-Hilfe, „Shadowban“. Dazu gibt es viele Ratgeber, aber keine Angabe auf den gelesenen
Vinted-Seiten. Das Werkzeug misst solche Punkte, statt sie vorauszusetzen (Schritt 5).

---

## Teil 2: Der Verkaufs-Assistent

### 2.1 Abgrenzung: keine künstlichen Aufrufe und Likes

Das Werkzeug erzeugt keine Aufrufe oder Favoriten, weder über Bots noch über Zweitkonten.

- **Es täuscht Käufer.** Favoriten sind für sie ein Zeichen echter Nachfrage.
- **Vinted verbietet es ausdrücklich.** AGB Abschnitt 6 untersagt externe Software „einschließlich zum
  Zweck der Bewerbung von Artikeln, Hinzufügen von Artikeln zu den Favoriten“. Abschnitt 4 erlaubt nur
  ein Konto. [V3]
- **Der Einsatz steht in keinem Verhältnis.** Bei einer Sperre werden alle Artikel aus dem Katalog
  genommen, und Vinted kann ein neues Konto verhindern. [V3]
- **Es zielt auf den schwächeren Hebel.** Interaktionen stehen auf Rang 3, hinter Filtern und
  Neuheit, und werden je Käufer mit seiner Vorgeschichte verrechnet.
- **Bei gewerblichem Verkauf** kann vorgetäuschte Beliebtheit zusätzlich unlauterer Wettbewerb sein
  (UWG). Das ist keine Rechtsberatung.

Der richtige Kern der Idee bleibt: **Die Zeit direkt nach dem Einstellen ist die wertvollste.** Der
Assistent sorgt dafür, dass das Inserat in diesem Fenster fertig, richtig bepreist und vor echten
Interessenten ist.

Ebenfalls nicht enthalten: Automatik im Vinted-Konto und wiederholtes Löschen und Neueinstellen
(AGB Abschnitt 6). [V3]

### 2.2 Überblick

| Schritt | Baustein | Neue Abrufe bei Vinted |
|---|---|---|
| 1 | Inserat-Check vor dem Einstellen | keine |
| 2 | Preisempfehlung | keine |
| 3 | Startplan für die ersten 48 Stunden | keine |
| 4 | Verlauf und Diagnose eigener Inserate | keine (Zahlen trägt man ein) |
| 5 | Ranking-Messung | optional, etwa 1 Seite je Nische und Messung |
| 6 | Push-Rechner | keine |

### 2.3 Schritt 1 – Inserat-Check vor dem Einstellen

Eingabe: Titel, Beschreibung, Marke, Kategorie, Größe, Farbe, Zustand, Preis, Fotos (nur lokal).
Ausgabe: eine sortierte Liste „das zuerst beheben“. Bewusst kein Punktwert, denn die Gewichte sind
nicht bekannt. Die Reihenfolge folgt Vinteds eigener Rangfolge:

1. **Blocker** (Inserat kann versteckt oder entfernt werden [V6, V7]): Stockfoto oder Wasserzeichen,
   fremder Markenname, „inspiriert von …“, doppelt eingestellt, falsche Kategorie, Werbung für andere
   Plattformen, sehr viele oder unpassende Hashtags.
2. **Filter-Lücken:** Größe, Farbe, Marke, Zustand oder genaueste Unterkategorie fehlen.
3. **Hauptfoto:** Auflösung, Helligkeit, Schärfe, Artikel füllt das Bild, nur ein Artikel zu sehen.
4. **Titel:** Muster `Marke + Modell + Artikelart + Merkmal + Größe`. Fehlende Wörter schlägt das
   Werkzeug aus Titeln vor, die sich in derselben Marke und Kategorie verkauft haben:

   `Nutzen(Wort) = Anteil in verkauften Titeln − Anteil in Titeln, die nach 7 Tagen noch da waren`

   Beispiel „selvedge“ bei Levi's-Jeans: 12 von 200 verkauften = 6 %, 4 von 200 nicht verkauften = 2 %.
   Nutzen = 6 % − 2 % = **+4 Punkte**, also vorschlagen – aber nur, wenn es auf den Artikel zutrifft.

Grundlage im Code: `valuation.title_tokens`, `words.variants`, Tabellen `sales`, `checks`, `history`.
Lücke: Farbe und Zahl der Fotos speichert das Projekt bisher nicht; dafür gibt es nur feste Regeln.

### 2.4 Schritt 2 – Preisempfehlung

`MarketIndex.value()` liefert den geschätzten Verkaufswert, `offer_discount()` den üblichen Nachlass bei
Preisvorschlägen.

Rechenbeispiel (Marktwert als Beispiel, Nachlass aus dem Code):

1. Geschätzt bezahlter Preis vergleichbarer Artikel: 40 €
2. Üblicher Nachlass in dieser Preislage laut `offer_discount()`: rund 12 %
3. Angebotspreis = 40 € ÷ (1 − 0,12) = 45,45 € → **45 €**
4. Probe: 45 € × 0,88 = 39,60 €, das liegt nah am Zielwert von 40 €.

Neu zu bauen ist die Kurve „Preis ÷ Marktwert → Anteil verkauft nach 7 Tagen“ je Hauptbereich. Daraus
entstehen drei Vorschläge: schnell weg, ausgewogen, höchster Erlös. Unter 30 Beobachtungen je Stufe
zeigt das Werkzeug „zu wenig Daten“ statt einer Zahl.

### 2.5 Schritt 3 – Startplan für die ersten 48 Stunden

| Zeitpunkt | Aktion |
|---|---|
| vorher | Check ohne offene Punkte. Kein Nachbessern im Neuheitsfenster. |
| Einstellen | Vorgeschlagene Zeit für Marke und Kategorie. Mehrere Artikel über Tage verteilen statt alle auf einmal, damit immer etwas neu ist. |
| 0–2 Std. | Erreichbar sein, Fragen sofort beantworten. Link in eigenen Kanälen teilen. |
| 24 Std. | Aufrufe und Favoriten eintragen, erste Diagnose. |
| 48 Std. | Entscheiden: lassen, Foto oder Titel ändern, Preis senken, Push prüfen. |

- **Zeitvorschlag:** Anteil der Inserate, die binnen 24 Stunden verkauft wurden, je Wochentag und
  Stunde des Einstellens (aus `sales.hours` und der über die Inserats-ID geschätzten Upload-Zeit).
  Angezeigt wird er nur, wenn der Unterschied größer ist als die statistische Unsicherheit.
- **Follower aufbauen:** Vinted benachrichtigt sie bei jedem neuen Artikel und gibt an, dass sie
  dreimal so wahrscheinlich kaufen. [V5] Das sind echte frühe Aufrufe ohne jede Trickserei.

### 2.6 Schritt 4 – Verlauf und Diagnose

Aufrufe sieht nur der Verkäufer selbst. Der Assistent fragt nach 24 Stunden, 3 und 7 Tagen danach; das
Eintragen dauert Sekunden. **Eigene Inseratsseiten ruft er nicht ab:** Das bräuchte den Login oder
könnte die Aufrufzahl selbst verfälschen.

Verglichen wird mit dem Median der eigenen Inserate im gleichen Alter:

| Aufrufe | Favoriten je Aufruf | Verkauf | Wahrscheinliche Ursache | Vorschlag |
|---|---|---|---|---|
| niedrig | – | nein | wird kaum gezeigt oder angeklickt | Attribute, Kategorie, Hauptfoto, Titel |
| normal | niedrig | nein | Foto zieht, Angebot überzeugt nicht | Preis, Zustand, weitere Fotos, Maße |
| normal | normal | nein | Interesse da, Preis hält auf | Preis senken, Set-Rabatt |
| hoch | hoch | schnell | zu billig | nächstes Mal höher ansetzen |

Rechenbeispiel: 120 Aufrufe, 2 Favoriten.

1. Quote = 2 ÷ 120 = 1,7 %
2. Eigener Median: 100 Aufrufe und 5 %
3. Aufrufe 120 ÷ 100 = 1,2-mal Median → normal
4. Quote 1,7 ÷ 5 = 0,34-mal Median → niedrig
5. Diagnose: zweite Zeile. Zuerst den Preis mit Schritt 2 prüfen.

### 2.7 Schritt 5 – Ranking-Messung (optional)

Frage: Was unterscheidet Inserate auf Seite 1 der Relevanz-Suche von allen anderen?

1. **Grundgesamtheit:** „Kurs auf Abruf“ (`nische.py`) kennt bereits *alle* aktiven Inserate einer
   Nische. Nur so gibt es auch Daten über Inserate, die *nicht* oben stehen.
2. **Messung:** direkt nach einem vollständigen Durchlauf eine Seite derselben Suche mit
   `order=relevance` abrufen. `SearchQuery` unterstützt das schon.
3. **Merkmale je Inserat:** Alter, Favoriten, Preis ÷ Marktwert, Zustand, Privat oder Pro. Beworbene
   Treffer werden ausgeschlossen.
4. **Auswertung:** logistische Regression „auf Seite 1: ja/nein“.
5. **Umfang:** 10 Nischen × 1 Seite × 14 Tage = 140 Abrufe.

Grenzen: Gemessen wird ohne Login, also ohne persönliche Sortierung. Favoriten sind auch eine *Folge*
guter Platzierung; die Messung zeigt Zusammenhänge, keine Ursachen. Vinteds AGB verbieten
Scraping-Programme grundsätzlich, das gilt auch hier (siehe README, „Hinweise“). Bei einer Sperre
pausiert die Messung wie der Scanner; sie umgeht nichts.

### 2.8 Schritt 6 – Push-Rechner

Ein nicht verkaufter Artikel ist nicht verloren. Es zählt deshalb nur der Vorteil gegenüber Abwarten:

`Höchster sinnvoller Push-Preis = (p₁ − p₀) × (M − R)`

- p₀, p₁: Verkaufschance in 7 Tagen ohne und mit Push
- M: Gewinn bei Verkauf jetzt
- R: erwarteter Gewinn, falls der Artikel nach 7 Tagen noch da ist

Rechenbeispiel (Beispielzahlen): Verkauf 40 €, Einkauf 15 €, p₀ = 30 %, p₁ = 45 %, R = 18 €.

1. M = 40 € − 15 € = 25 €
2. Ohne Push: 0,30 × 25 + 0,70 × 18 = 7,50 + 12,60 = 20,10 €
3. Mit Push: 0,45 × 25 + 0,55 × 18 = 11,25 + 9,90 = 21,15 €
4. Vorteil = 21,15 − 20,10 = **1,05 €**
5. Probe mit der Formel: 0,15 × (25 − 18) = 0,15 × 7 = 1,05 € ✓

Kostet der Push mehr als 1,05 €, lohnt er sich hier nicht. p₁ ist anfangs eine Annahme und wird durch
eigene Push-Ergebnisse ersetzt.

### 2.9 Woran man Erfolg erkennt

- **Paarvergleich:** Zwei möglichst gleiche Artikel, per Münzwurf bekommt einer die Änderung.
- **Messgröße:** Aufrufe und Favoriten nach 48 Stunden. Die Verkaufsquote ist zu träge: Um einen Anstieg
  von 30 % auf 45 % sicher zu erkennen (80 % Trennschärfe, 5 % Irrtum), braucht es rund 160 Artikel
  **je Gruppe**.
- **Hauptziel:** kürzere mittlere Zeit bis zum Verkauf bei gleichem Erlös.

### 2.10 Umsetzung

| Phase | Inhalt | Fertig, wenn |
|---|---|---|
| A | Schritte 1 und 2: `vinted_snipe/verkauf.py`, Tab „Verkaufen“ in `markt.html`, `POST /api/v3/verkauf/check` | Check und Preis kommen ohne Abruf bei Vinted; Tests für jede Regel |
| B | Schritte 3 und 4: Tabellen `own_items`, `own_stats` (mit Besitzer je Konto, in `BACKUP_TABLES`), Erinnerungen über `sniper/alerts.py` | Verlauf und Diagnose für eigene Inserate; Kunden sehen nur eigene |
| C | Schritt 6 | Rechnung stimmt mit dem Beispiel oben überein |
| D | Schritt 5, standardmäßig aus | Ergebnis mit Unsicherheit statt nackter Zahl |

Reihenfolge: A zuerst, weil es ohne Vinted-Abrufe auskommt und auf die beiden stärksten beeinflussbaren
Faktoren zielt (Filter und Start). D zuletzt, weil es als Einziges zusätzliche Abrufe braucht.

### 2.11 Offene Punkte

- **Privat oder Pro:** Vinted nennt „für den kommerziellen Weiterverkauf hochgeladen“ als Grund, Inserate
  zu entfernen. [V7] Wer regelmäßig einkauft, um weiterzuverkaufen, sollte ein Pro-Konto prüfen. Eine
  Entfernung kostet mehr Sichtbarkeit, als jede Optimierung bringt.
- **Angebote an Favorisierer und Nachricht bei Preissenkung:** auf den gelesenen Vinted-Seiten nicht
  beschrieben. Vor Phase B in der App prüfen und, falls vorhanden, in den Startplan aufnehmen.

---

## Quellen

Abgerufen am 26.12.2026.

- [V1] [Vinted-Hilfe: Recommended content on Vinted](https://www.vinted.co.uk/help/409-recommended-content-on-vinted)
- [V2] [Vinted: Our platform, Abschnitt 8 „Item ranking“](https://www.vinted.co.uk/our-platform) – bestätigt V1 in Kurzform
- [V3] [Vinted-AGB, gültig ab 05.10.2026](https://www.vinted.de/terms-and-conditions), Abschnitte 4, 6 und 7
- [V4] [Vinted-Hilfe: Was ist ein Push?](https://www.vinted.de/help/340)
- [V5] [Vinted-Hilfe: Showcase (Vitrine)](https://www.vinted.co.uk/help/452)
- [V6] [Vinted-Katalogregeln](https://www.vinted.de/catalog-rules)
- [V7] [Vinted-Hilfe: Angebot wurde versteckt oder gelöscht](https://www.vinted.de/help/62)
- [T1] [Vinted Engineering: Dense Retrieval (November 2025)](https://vinted.engineering/2025/11/18/dense-retrieval/)
- [T2] [Vinted Engineering: Vespa für Empfehlungen (Oktober 2023)](https://vinted.engineering/2023/10/09/adopting-vespa-for-recommendation-retrieval/)
