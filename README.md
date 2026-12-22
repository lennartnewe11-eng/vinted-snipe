# Vinted Snipe

**Version 3: Markt-Scanner mit Börse.** Durchsucht ganz Vinted ohne gespeicherte Suchen nach den
Inseraten mit dem **meisten Gewinn beim Weiterverkauf** – egal welche Kategorie oder welches Produkt.
Alles, was er dabei sieht, wird gespeichert und ausgewertet: Verkaufspreise, Verkaufsquoten und
Verkaufsdauer je Marke und Kategorie. Mit jedem erkannten Verkauf werden die Schätzungen genauer.
Daraus berechnet die **Börse** Tageskurse für Produkte und Marken und Indizes für Kategorien. Auf
dem Mac und unter Windows läuft der Scanner auf Wunsch **dauerhaft im Hintergrund**, auch zugeklappt.

**Sniper für Kunden:** Aus den Marktdaten entsteht ein Datenpaket mit Preiswissen. Der Sniper läuft
beim Kunden, fragt dessen Suchen im Takt von Vinted ab und meldet Inserate mit Gewinn sofort aufs
Handy (Abschnitt „Sniper“).

## Start

Benötigt nur Python 3.10 oder neuer, keine weiteren Pakete.

```bash
python3 -m vinted_snipe
```

Unter Windows heißt der Befehl `py -m vinted_snipe` (Anleitung unten: „Windows-Laptop“).

Der Browser öffnet sich auf `http://localhost:8000/` mit dem Markt-Scanner. Die Daten liegen in
`~/.vinted-snipe/` (`market.db` für den Markt, `data.db` für das alte Radar).

## Sniper (für Kunden)

Der Sniper meldet neue Vinted-Inserate, an denen man nach Weiterverkauf **sicher etwas verdient** –
in Sekunden aufs Handy, mit Höchstpreis, Angebot und Wiederverkaufspreis. Er läuft auf dem Rechner
des Kunden: Die Abfragen bei Vinted laufen über dessen Internetverbindung (ohne Vinted-Login), die
Treffer, Käufe und Einstellungen bleiben **nur auf diesem Rechner**. Vom Server kommt nur das
**Datenpaket** mit dem Preiswissen aus dem Markt-Scanner.

### Start

```bash
python3 -m vinted_snipe sniper
```

Unter Windows `py -m vinted_snipe sniper`. Die Oberfläche öffnet sich unter
`http://127.0.0.1:8100/` und ist nur auf diesem Rechner erreichbar. Daten: `~/.vinted-snipe/sniper.db`.

**Datenpaket laden** (Tab „Einstellungen“):
- vom Server: Adresse des Servers, Name und Passwort des Kunden-Kontos eintragen, „Anmelden und
  laden“. Danach holt der Sniper alle 3 Stunden die neue Fassung (nur wenn sie sich geändert hat).
- aus einer Datei: Der Betreiber erstellt sie mit `python3 -m vinted_snipe paket --out paket.json.gz`.
- oder beim Start: `python3 -m vinted_snipe sniper --paket paket.json.gz`.

Der Server (Markt-Scanner) liefert das Paket unter `/api/v4/paket` nur an angemeldete Konten
(Admin legt Kunden-Konten an, siehe „Zentraler Server“). Es wird alle 3 Stunden neu gebaut.

### Was er besser macht als andere Snipe-Bots

| Typische Schwäche anderer Bots | Sniper |
|---|---|
| Melden alles unter einem Preis, den der Nutzer schätzt | Rechnet mit **Verkaufspreisen** aus dem Markt: Wiederverkaufswert, Gewinn nach Käuferschutz, Versand, Verpackung und üblichem Preisnachlass |
| Kein Gedanke an Angebote | Meldet auch Inserate, die erst **mit Angebot** Gewinn bringen, mit dem höchsten sinnvollen Angebot |
| Nutzer muss Suchen selbst finden | **Nischen aus den Daten:** wo zuletzt die meisten Inserate mit Gewinn auftauchten; je Kunde leicht gestreut, damit nicht alle Kunden um dieselben Inserate kämpfen |
| Marke nur über Vinteds Markenfeld | erkennt die Marke auch **im Titel** (Inserate ohne Markenangabe übersehen andere) |
| Gemeinsamer Discord-Feed: alle sehen denselben Deal | eigener Rechner, eigene Treffer |
| Viele Fehlalarme | Sicherheit je Schätzung; Warnungen bei Kinderartikeln, Zubehör, Fälschungs- und Betrugsrisiko; auf Wunsch Prüfung der Inseratsseite **vor** dem Alarm |
| Kein Überblick, ob es sich lohnt | **Gekauft**-Liste mit Einsatz, Wiederverkaufspreis, realisiertem Gewinn und Tagen bis zum Verkauf |

### Wie er sucht

- **Im Takt von Vinted:** Vinteds öffentliche Suchseite zeigt neue Inserate nur etwa **alle
  2 Minuten** (Zwischenspeicher je Suchadresse). Der Sniper lernt für jede Suche, wann sie erneuert
  wird, und fragt wenige Sekunden danach ab – meist eine Abfrage pro Erneuerung. Öfter abzufragen
  bringt nichts Neues. Gemessen: nach 3–4 Runden (6–8 Minuten) ist der Takt auf wenige Sekunden genau.
- **Gelernter Takt bleibt:** Nach einem Neustart (bis 6 Stunden später) muss der Takt nicht neu
  gelernt werden.
- **Alter ab Veröffentlichung:** Das Alter eines Inserats schätzt der Sniper aus der Inserats-ID.
  Die vergibt Vinted schon beim Beginn des Hochladens; den Vorlauf bis zur Veröffentlichung lernt der
  Sniper aus geprüften Inseratsseiten („vor 2 Min.“) und zieht ihn ab. Bis 5 Seiten geprüft sind,
  gilt der gemessene Startwert von 60 s; das Gelernte bleibt über Neustarts erhalten.
- **Ausgangslage:** Was beim Start schon in einer Suche steht, wird bewertet und angezeigt („vom
  Start“), aber nicht gemeldet.
- **Ältere, hochgeschobene Inserate** (laut ID älter als 1 Stunde) erscheinen in der Liste, lösen
  aber keinen Alarm aus – sie sind nicht neu im Rennen. Abschaltbar.
- **Tempo:** Standard 25 Abrufe pro Minute (einstellbar 15–50). Reicht es nicht für alle Suchen,
  kommen die weniger ergiebigen nur jede 2., 4. oder 8. Runde dran. Bremst Vinted (HTTP 403/429),
  pausiert der Sniper 1–10 Minuten und fährt eine Stunde lang mit 70 % weiter.
- **Läuft auch der Markt-Scanner auf demselben Rechner**, teilen sich beide Vinteds Tempo; der
  Sniper warnt beim Start.

### Alarme

- **Telegram:** Bot bei @BotFather anlegen, Token eintragen, dem Bot „/start“ schreiben,
  „Chat-ID finden“, speichern, „Test“. Alarm mit Foto und Knopf „Auf Vinted öffnen“.
- **Discord:** Webhook-URL eines Kanals eintragen.
- **ntfy:** App installieren, ein schwer zu erratendes Thema abonnieren und eintragen.
- **Browser:** Benachrichtigung und Ton, solange die Seite offen ist.

Jeder Alarm nennt Preis, Kosten mit Käuferschutz und Versand, Wiederverkaufswert, Sicherheit,
„Kaufen bis X €“ bzw. „Angebot X € machen“, den empfohlenen Preis zum Wiedereinstellen und Warnungen.

### Kein automatisches Kaufen

Der Sniper kauft nicht selbst und schickt keine Angebote. Dafür bräuchte er Vinteds interne
Schnittstelle mit dem Login des Kunden – das verbieten Vinteds AGB, und das Konto des Kunden könnte
gesperrt werden. Stattdessen: schnellster Alarm, Direktlink, fertiger Höchstpreis und Angebot.

### Grenzen

- **Tempo der öffentlichen Seite:** Neue Inserate erscheinen dort erst nach der nächsten
  Erneuerung (bis zu 2 Minuten). Bots, die Vinteds interne Schnittstelle nutzen, können schneller
  sein – mit dem Risiko einer Sperre. Der Vorteil des Snipers liegt in der Bewertung, nicht in
  Millisekunden.
- **Die Bewertung ist nur so gut wie das Datenpaket.** Mit wenigen Tagen Marktdaten sind manche
  Werte grob (z. B. wenn Kindergrößen oder Zubehör in einen Wert mischen). Je länger der
  Markt-Scanner läuft, desto genauer.
- **Vor dem Kauf selbst prüfen:** Fotos, Größe, Zustand, Echtheit.

## Dauerbetrieb auf dem Mac (auch zugeklappt)

Damit der Scanner ohne offenes Terminal-Fenster weiterläuft – nach dem Schließen des Fensters, nach
einem Neustart und auf Wunsch auch mit zugeklapptem MacBook –, richtest du ihn einmal als
Hintergrunddienst ein. Im Terminal, im Programmordner (dort, wo der Ordner `vinted_snipe` liegt):

```bash
python3 -m vinted_snipe dienst start
```

* Das Programm wird nach `~/.vinted-snipe/programm` kopiert und als LaunchAgent gestartet. macOS
  erlaubt Hintergrundprogrammen ohne Nachfrage keinen Zugriff auf „Dokumente“ oder „Downloads“,
  deshalb die Kopie. macOS startet den Dienst nach einem Absturz selbst neu und nach einem Neustart,
  sobald du angemeldet bist. Eventuell meldet macOS „Hintergrundobjekt hinzugefügt“: Das ist dieser
  Dienst, bitte erlaubt lassen.
* Die Oberfläche bleibt unter `http://localhost:8000/`. Das Terminal-Fenster kannst du schließen.
* **Zugeklappt:** Beim Zuklappen schläft ein MacBook sofort ein, `caffeinate` hilft dagegen nicht.
  `dienst start` fragt deshalb, ob der Scanner den Ruhezustand ausschalten darf
  (`pmset -a disablesleep`). Dafür ist einmal dein Mac-Passwort nötig: Es wird eine Freigabe in
  `/etc/sudoers.d/vinted-snipe` angelegt, die genau zwei Befehle ohne Passwort erlaubt,
  `pmset -a disablesleep 1` und `pmset -a disablesleep 0`, sonst nichts.
* Der Ruhezustand ist nur aus, solange der Scanner läuft **und** der Mac am Netzteil hängt. Ziehst du
  bei zugeklapptem Mac das Netzteil, schläft er sofort ein. Mit `--mit-akku` läuft er auch mit Akku
  weiter, bis noch 30 % übrig sind (andere Grenze: `--akku-min 40`). Beim Beenden des Scanners
  schläft der Mac wieder wie gewohnt.
* Zugeklappt schaltet der Scanner den Bildschirm aus. Ein zugeklappter, wacher Mac wird trotzdem
  warm: nicht in eine Tasche oder unter eine Decke legen.
* Ohne Dienst hält das Programm den Mac wach, solange es im Terminal läuft (`--schlaf-erlauben`
  schaltet das ab). Den Stand zeigt Einstellungen → Dauerbetrieb (Mac).

| Befehl | Was er tut |
|---|---|
| `python3 -m vinted_snipe dienst start` | einrichten und starten, auch nach einem Update |
| `python3 -m vinted_snipe dienst status` | läuft er? Ruhezustand, Strom, letzte Protokollzeilen |
| `python3 -m vinted_snipe dienst stop` | beenden, der Mac schläft wieder normal |
| `python3 -m vinted_snipe dienst entfernen` | wie `stop`, dazu Programmkopie und Freigabe löschen (die Daten bleiben) |
| `python3 -m vinted_snipe dienst log` | Protokoll anzeigen |

**Update:** Neue ZIP wie gewohnt herunterladen und entpacken, dann im neuen Ordner `dienst start`
ausführen. Der laufende Dienst wird angehalten (dabei gesichert) und mit der neuen Version neu
gestartet. Startest du die neue Version stattdessen im Terminal, während der Dienst läuft, öffnet
sich nur die Oberfläche des Dienstes, mit einem Hinweis auf die andere Programmversion.

## Windows-Laptop (auch als Dauerbetrieb)

Ein alter Windows-Laptop eignet sich gut als Rechner, der den Scanner rund um die Uhr laufen lässt. Er
nutzt deinen normalen Internetanschluss, den Vinted weniger bremst als Server in Rechenzentren.

**1. Python installieren (einmalig)**

1. Auf **python.org → Downloads** den Installer für Windows laden (Python 3.10 oder neuer). Nicht die
   Version aus dem Microsoft Store nehmen: Die kann die Aufgabenplanung nicht zuverlässig starten.
2. Im Installer ganz unten den Haken bei **„Add python.exe to PATH“** setzen, dann „Install Now“.
3. Prüfen: Eingabeaufforderung öffnen (Windows-Taste, `cmd` tippen, Enter) und eingeben:

```bash
py --version
```

**2. Programm holen und starten**

1. ZIP von GitHub laden („<> Code“ → „Download ZIP“), mit Rechtsklick → „Alle extrahieren“ entpacken.
2. In der Eingabeaufforderung `cd /d ` tippen (mit Leerzeichen), den **inneren** Ordner (in dem
   `vinted_snipe` liegt) ins Fenster ziehen, Enter. Dann:

```bash
py -m vinted_snipe
```

**3. Dauerbetrieb einrichten**

Im selben Ordner:

```bash
py -m vinted_snipe dienst start
```

* Das Programm wird nach `C:\Users\<Name>\.vinted-snipe\programm` kopiert. Windows startet es über die
  **Aufgabenplanung** (Aufgabe „Vinted Snipe“) bei jeder Anmeldung, ohne Fenster (`pythonw.exe`), auch
  mit Akku und ohne Zeitlimit. Klappt das nicht, legt das Programm stattdessen eine Datei in den
  Autostart-Ordner (dann blitzt bei der Anmeldung kurz ein Fenster auf).
* Ein kleiner **Aufpasser** startet den Scanner nach einem Absturz neu: nach 30 Sekunden, bei
  wiederholten Abstürzen später (bis 10 Minuten).
* **Wach bleiben:** Solange der Scanner läuft, schläft der Laptop nicht ein, der Bildschirm darf
  trotzdem ausgehen. Ist der Akku fast leer (Standard 30 %), darf er wieder schlafen.
* **Zugeklappt:** `dienst start` fragt, ob der Scanner beim Zuklappen weiterlaufen soll. Dann stellt er
  in den Energieoptionen „Beim Zuklappen: Nichts unternehmen“ ein, nur am Netzteil (mit `--mit-akku`
  auch mit Akku) und nur, solange er läuft. Beim Beenden stellt er den alten Wert wieder her. Lässt
  Windows das nicht zu, von Hand: Systemsteuerung → Energieoptionen → „Auswählen, was beim Zuklappen
  passieren soll“ → Netzbetrieb: „Nichts unternehmen“.
* **Beenden:** `dienst stop` legt die Datei `dienst.stop` an. Der Scanner sichert wie bei Strg + C und
  beendet sich, der Autostart wird entfernt.
* **Neustart durch Windows-Updates:** Danach läuft der Scanner erst weiter, wenn du dich anmeldest.
  Wer das nicht will, kann in Windows die automatische Anmeldung einrichten.

| Befehl | Was er tut |
|---|---|
| `py -m vinted_snipe dienst start` | einrichten und starten, auch nach einem Update (fragt auch nach dem Server-Betrieb) |
| `py -m vinted_snipe dienst status` | läuft er? Autostart, Zuklappen, Strom, letzte Protokollzeilen |
| `py -m vinted_snipe dienst stop` | beenden, Autostart entfernen, Zuklappen wie vorher |
| `py -m vinted_snipe dienst entfernen` | wie `stop`, dazu die Programmkopie löschen (die Daten bleiben) |
| `py -m vinted_snipe dienst log` | Protokoll anzeigen |

**Daten vom Mac mitnehmen:** Auf dem Mac den Dienst beenden (`python3 -m vinted_snipe dienst stop`),
dann den Ordner `~/.vinted-snipe` (im Finder: Cmd + Shift + . zeigt versteckte Ordner) auf einen
USB-Stick kopieren und auf dem Laptop nach `C:\Users\<Name>\.vinted-snipe` legen, bevor du dort
`dienst start` ausführst. Den Unterordner `programm` brauchst du nicht. Läuft der Scanner danach auf dem
Laptop, auf dem Mac nicht mehr starten: Zwei Scanner am selben Anschluss teilen sich Vinteds Tempo.

## Synology-NAS (empfohlen für den Dauerbetrieb)

Eine Synology mit Intel- oder AMD-Prozessor (z. B. DS225+, DS224+, DS923+) eignet sich am besten: Sie
läuft ohnehin rund um die Uhr, braucht wenig Strom und startet nach einem Stromausfall von selbst. Das
Programm läuft dort als Container mit dem offiziellen Python-Image; gebaut wird nichts.

**1. Container Manager installieren:** DSM → Paket-Zentrum → „Container Manager“ → Installieren. Dabei
entsteht der freigegebene Ordner `docker`.

**2. Ordner anlegen** (DSM → File Station → `docker`):

```
docker/vinted-snipe/
├── docker-compose.yml   ← aus dem Programmordner, Unterordner „synology“
├── app/                 ← der entpackte Programmordner (darin liegt „vinted_snipe“)
└── data/                ← leer, oder deine market.db vom Mac/PC
```

* ZIP von GitHub am Rechner entpacken. Den **inneren** Ordner (in dem `vinted_snipe` liegt) in `app`
  umbenennen und per File Station nach `docker/vinted-snipe/` hochladen (Hochladen → Ordner).
* `app/synology/docker-compose.yml` nach `docker/vinted-snipe/` kopieren.
* **Bisherige Daten mitnehmen:** `market.db` (vom Mac aus `~/.vinted-snipe`, vom PC aus
  `C:\Users\<Name>\.vinted-snipe`) in `data` hochladen. Vorher den Scanner dort beenden.

**3. Projekt anlegen:** Container Manager → Projekt → Erstellen. Projektname `vinted-snipe`, Pfad
`docker/vinted-snipe`, Quelle „Vorhandene docker-compose.yml verwenden“ → Weiter → Fertig. Der
Container startet; das Image (rund 50 MB) wird beim ersten Mal geladen.

**4. Einrichten:** Container Manager → Container → `vinted-snipe` → Details → **Protokoll**. Dort steht
ein **Einrichtungscode** (8 Zeichen). Im Browser `http://<Adresse der NAS>:8000` öffnen (die Adresse
ist dieselbe wie für DSM, nur mit `:8000`), Code eingeben und dein Admin-Konto anlegen. Ohne den Code
kommt niemand hinein; er gilt nur einmal. Weitere Konten legst du danach unter Einstellungen → Nutzer an.

**Im Betrieb:**

* **Update:** Neue ZIP entpacken, den Inhalt von `app` ersetzen, im Container Manager das Projekt
  stoppen und wieder starten (oder Container → Neu starten). Die Daten in `data` bleiben.
* **Beenden:** Projekt → Stoppen. Der Scanner sichert dabei noch (bis zu 2 Minuten).
* **Sicherungen** landen in `data/backups`. Mit Hyper Backup kannst du `docker/vinted-snipe/data`
  zusätzlich auf eine USB-Platte oder in die Cloud sichern.
* **Von unterwegs:** Tailscale gibt es im Paket-Zentrum. Danach erreichst du die NAS auch unterwegs
  unter `http://<NAS-Name>:8000`. Für Kunden später ein Cloudflare Tunnel (siehe unten).
* **Nur ein Scanner pro Anschluss:** Läuft er auf der NAS, auf Mac und PC den Dienst beenden
  (`dienst stop`, unter Windows besser `dienst entfernen`). Sonst teilen sie sich Vinteds Tempo.
* **Festplatten:** Der Scanner schreibt laufend, die Platten gehen deshalb nicht in den Ruhezustand.
* **Arbeitsspeicher:** einige hundert MB (die Bewertung allein rund 150 MB); die 2 GB einer DS225+ reichen neben DSM.

## Zentraler Server auf einem alten Windows-PC

Der alte PC sammelt rund um die Uhr die Marktdaten. Du und später Kunden öffnen Deals, Markt und Börse
von anderen Geräten aus, **mit Name und Passwort**. Die anderen Geräte fragen Vinted dabei nie selbst
ab: Sie lesen nur, was der Server gesammelt hat.

**Einrichten** (Python und Programm wie oben unter „Windows-Laptop“, Schritte 1 und 2):

```bash
py -m vinted_snipe dienst start
```

`dienst start` fragt jetzt zusätzlich:

1. **„Im Netz erreichbar?“** → `j`. Gibt es noch kein Konto, legst du direkt dein **Admin-Konto** an
   (Name und Passwort, mind. 8 Zeichen). Dazu kommt eine Firewall-Regel „Vinted Snipe“ für den Port,
   nur für private Netzwerke. Ist die Eingabeaufforderung nicht „als Administrator“ geöffnet, zeigt das
   Programm den Befehl dafür an; alternativ beim ersten Start in der Windows-Sicherheitsabfrage
   „Zugriff zulassen“ wählen.
2. **„Schon beim Hochfahren starten, ohne Anmeldung?“** → `j`, wenn der PC nach einem Stromausfall oder
   Windows-Update von selbst weiterlaufen soll. Windows fragt dann selbst nach deinem Windows-Passwort
   (bei einem Microsoft-Konto das Kontopasswort, nicht die PIN) und speichert es in der Aufgabenplanung.
   Klappt das nicht (meist fehlende Administratorrechte), läuft der Scanner wie bisher ab der Anmeldung.

Am Ende steht die Adresse im Heimnetz, z. B. `http://192.168.178.20:8000`. Die öffnest du auf Handy oder
Laptop im selben WLAN und meldest dich an.

**Damit der PC dauerhaft läuft:**

* **WLAN/LAN als „Privates Netzwerk“** einstellen (Einstellungen → Netzwerk und Internet → Eigenschaften).
  In „öffentlichen“ Netzwerken greift die Firewall-Regel nicht.
* **Energieoptionen:** Bildschirm aus ja, Energiesparmodus „Nie“ (der Scanner hält den PC zwar wach,
  aber nur solange er läuft).
* **Im BIOS/UEFI** „Restore on AC Power Loss“ bzw. „Power On after Power Failure“ einschalten, falls es
  das gibt: Dann fährt der PC nach einem Stromausfall von selbst hoch.
* **Feste Adresse im Router** (z. B. FRITZ!Box: „Diesem Netzwerkgerät immer die gleiche IPv4-Adresse
  zuweisen“), damit sich die Adresse nicht ändert.
* Status jederzeit: `py -m vinted_snipe dienst status` (zeigt Adresse im Netz und Zahl der Konten).

**Konten** (Admin: alles; Kunde: Deals, Markt, Börse und eigene Kurse auf Abruf):

| Befehl | Was er tut |
|---|---|
| `py -m vinted_snipe nutzer neu NAME --rolle admin` | Admin-Konto anlegen (fragt nach dem Passwort) |
| `py -m vinted_snipe nutzer neu NAME --kurse 5` | Kunden-Konto, höchstens 5 Kurse auf Abruf (Standard 3) |
| `py -m vinted_snipe nutzer liste` | alle Konten |
| `py -m vinted_snipe nutzer passwort NAME` | neues Passwort setzen (meldet überall ab) |
| `py -m vinted_snipe nutzer grenze NAME --kurse 10` | Grenze für Kurse ändern |
| `py -m vinted_snipe nutzer loeschen NAME` | Konto löschen |

Dasselbe geht in der Oberfläche unter **Einstellungen → Nutzer**. Jeder kann dort sein eigenes Passwort
ändern.

* **Kunden sehen nicht:** Einstellungen, Bereiche, Sicherungen, Exporte, Radar, Rechner-Details und die
  Kurse anderer Kunden.
* **Geteilte Kurse:** Legen zwei Kunden dieselbe Nische an (z. B. Edwin › Jeans › 505), fragt der Server
  sie nur einmal bei Vinted ab. Hört einer auf, verfolgt der Server sie für den anderen weiter; verfolgt
  sie niemand mehr, wird sie gelöscht.
* **Schutz:** Passwörter werden nur als Hash gespeichert (PBKDF2), Anmeldungen gelten 30 Tage. Nach 5
  falschen Passwörtern ist die Adresse 1 Minute gesperrt, danach länger. Im Netz ohne Konto zeigt das
  Programm nur die Einrichtung: Das erste Admin-Konto legt man mit einem Einrichtungscode aus dem Protokoll an.
* Die Konten liegen in `konten.db` neben den übrigen Daten (`C:\Users\<Name>\.vinted-snipe`).

**Von unterwegs erreichen** – den Router dafür **nicht** einfach öffnen (Portfreigabe): Die Verbindung
wäre unverschlüsselt, das Passwort ginge im Klartext übers Internet.

* **Für dich: Tailscale** (kostenlos für private Nutzung). Auf dem PC und deinem Handy/Laptop
  installieren und mit demselben Konto anmelden. Dann erreichst du den PC über seinen Namen, z. B.
  `http://alter-pc:8000`, verschlüsselt und nur von deinen Geräten aus. Klappt das nicht, im PC das
  Tailscale-Netzwerk auf „Privat“ stellen oder die Firewall-Regel mit `profile=any` anlegen.
* **Für Kunden: Cloudflare Tunnel** mit eigener Domain. Er verbindet `https://deine-domain.de` mit
  `http://localhost:8000` auf dem PC, ohne Portfreigabe und mit HTTPS. `cloudflared` wird als
  Windows-Dienst eingerichtet (`cloudflared.exe service install <TOKEN>` in einer Eingabeaufforderung
  als Administrator) und aktualisiert sich unter Windows nicht selbst. Das Programm erkennt HTTPS
  hinter dem Tunnel und setzt das Anmelde-Cookie dann nur für verschlüsselte Verbindungen.

**Bevor zahlende Kunden dazukommen:** Vinteds Nutzungsbedingungen verbieten automatisierte Abrufe, und
weiterverkaufte Marktdaten berühren Datenbankrecht und Datenschutz. Das vorher von einer Anwältin oder
einem Anwalt für IT-Recht prüfen lassen.

## Markt-Scanner (Startseite)

**Deals.** Inserate, die gerade zu haben sind, sortiert nach dem besten Deal. Jede Karte zeigt:

* **Foto** des Inserats (fehlt es, holt der Scanner es bei der Nachprüfung von der Inseratsseite).
* **Gewinn und Rendite:** Wiederverkaufswert minus Kaufpreis, Käuferschutz (0,70 € + 5 %) und
  Versand. Beim Weiterverkauf auf Vinted zahlt der nächste Käufer Gebühr und Versand.
* **Womit verglichen wurde:** z. B. „Verglichen mit 18 ähnlichen Inseraten, davon 6 schon weg ·
  Median 78 €“ und darunter drei der Vergleichsinserate mit Preis (grün „verkauft“, grau „weg“).
  So siehst du sofort, ob der Vergleich passt. Bei verkauften steht der geschätzt bezahlte Preis
  („~“, siehe Preisvorschläge).
* **Wie verglichen wird:** gleiche Marke und Kategorie, dazu möglichst dieselben aussagekräftigen
  Wörter im Titel. Seltene Wörter („dualshock“, „playstation4“, „ansley“) zählen viel, häufige
  („schuhe“, „jacke“) wenig. Aus den bis zu 40 ähnlichsten wird der Preis geschätzt: bestätigte
  Verkäufe zählen doppelt, schnell verschwundene Inserate (meist verkauft) 1,5-fach, anderer Zustand
  weniger, mehrfach eingestellte Inserate nur einmal, Ausreißer gar nicht. Als Wiederverkaufswert
  gilt das 40-%-Quantil, also bewusst vorsichtig. Konsole, Controller und Hülle derselben Marke
  bewerten sich so nicht mehr gegenseitig.
* **Andere Sprachen:** Vinted ist europaweit. „Maglione“, „pull“, „trui“ und „Pullover“ zählen als
  dasselbe Wort, ebenso Tasche/sac/borsa/tas, Stiefel/bottes/stivali, Jacke/veste/giacca und rund
  30 weitere Warenarten.
* **Wenn es in Marke + Kategorie zu wenig ähnliche gibt**, sucht das Tool weiter: zuerst dieselbe
  Marke im ganzen Hauptbereich (eine Carhartt-Jacke unter „Jacken“ wird dann z. B. mit Carhartt-Jacken
  aus ganz „Herren › Kleidung“ verglichen; die Karte zeigt „… ähnliche Inserate in Herren ›
  Kleidung“). Bei **kleinen Marken** (unter 10 Inseraten in der Kategorie) und Artikeln **ohne Marke**
  dann mit anderen kleinen Marken und markenlosen Artikeln derselben Kategorie. Solche Deals tragen
  den Hinweis „mit anderen Marken verglichen“ und zählen mit etwas weniger Sicherheit. „Klein“ heißt
  dabei nur: wenige Inserate in genau dieser Kategorie – das kann auch C&A bei Mänteln sein. Die
  Titel solcher Inserate sind oft allgemein („Veste cuir“, „Robe noire“), schau dir hier die Fotos
  und die Vergleichsinserate auf der Karte besonders genau an. Große Marken werden nie mit
  fremden kleinen Marken bewertet – eine Zara-Jacke ist kein Maßstab für eine No-Name-Jacke.
* Gibt es keine ähnlichen Inserate, schätzt das Tool nur **grob** nach Marke und Kategorie. Solche
  Deals sind standardmäßig ausgeblendet (Filter „Nur mit ähnlichen Inseraten verglichen“).
* **Verkaufschance** (Anteil, der binnen einer Woche verkauft wird) und **Sicherheit** (wie viele
  und wie einheitliche Vergleichsdaten es gibt).
* Warnungen: **Fälschungsrisiko** (oft gefälschte Marke, auffällig billig), **defekt/Fake** im
  Titel, **Zubehör?** (Hülle, Armband, Kabel … würden sonst wie das Gerät bewertet). Verdächtige
  sind standardmäßig ausgeblendet.

„Bester Deal“ = Gewinn × Sicherheit × Verkaufschance × Plausibilität. Die **Verkaufschance** kommt
aus Nachprüfungen und daraus, wie viele der ähnlichen Inserate schon weg sind (Nachfrage). Die
**Plausibilität** sinkt, je weiter der Preis unter dem Median der Vergleiche liegt: echte
Schnäppchen liegen meist 20–50 % darunter, bei 80 % darunter stimmt fast immer etwas nicht (anderes
Produkt, Zubehör, Fake, Tippfehler). Doppelt eingestellte Inserate erscheinen nur einmal. Die obersten Deals werden vor dem Anzeigen
auf Vinted nachgeprüft (✓ geprüft). Filter: Zeitraum, Gewinn ab, Kaufpreis bis, Rendite ab,
Sicherheit, Bereich.

**Gewinn ab: automatisch** (Standard): ab 10 € Gewinn – oder schon ab 5 €, wenn das mindestens 30 %
auf den Kaufpreis sind. In günstigen Bereichen (Kleidung, Taschen, Home; die Hälfte der Teile kostet
dort unter 25 €) bleiben selten 10 € übrig; ein Pullover für 12 €, der sich für 25 € verkauft, ist
trotzdem ein guter Deal. Feste Schwellen (3, 5, 10, 20, 50 €) lassen sich weiter wählen.

**Neue Deals oben, live.** Ganz oben steht **„Neu reingekommen“**: die Deals, die der Scanner in
den letzten 15 Minuten gefunden hat, die neuesten zuerst. Es sind bis zu 12; was nicht mehr
hineinpasst, steht darunter bei „Alle Deals“. Daneben steht, wie viele es in den 15 Minuten waren,
z. B. „30 in den letzten 15 Min. (≈ 2 pro Minute)“. So siehst du, wie stark deine Filter das Tempo
bremsen: Mit „Sicherheit: alle“ oder „Gewinn ab 5 €“ kommen deutlich mehr dazu, aber auch mehr
unsichere. Solange die Seite sichtbar ist, lädt sie alle
30 Sekunden nach, ohne dass du etwas tun musst. Neue Karten kommen mit blauem Rahmen dazu, die
übrigen bleiben stehen. Bist du gerade weiter unten, meldet ein Hinweis „＋ 3 neue Deals ↑“. Im
Hintergrund lädt die Seite alle 5 Minuten und zeigt die Zahl neuer Deals im Tab-Titel, z. B.
„(3) Vinted Snipe · Markt“.

**↻ Neue Deals suchen** fragt sofort die 10 Bereiche ab, in denen gerade am meisten Gewinn zu
erwarten ist und in denen Vinted seit der letzten Abfrage Neues hat, vor allem anderen, aber im
normalen Tempo. Ist oben ein **Bereich** gewählt (z. B. „Herren › Kleidung“), sucht der Knopf nur
dort, und solange die Seite offen ist, fragt der Scanner die Bereiche darin zuerst ab. Das übrige
Tempo geht wie sonst an alle anderen. Ein Balken zeigt den Fortschritt, danach steht da z. B. „✓ 10 Bereiche abgefragt ·
740 neue Inserate · 3 neue Deals“. Vinted erneuert die Ergebnisse eines Bereichs nur etwa alle
2 Minuten, ein zweiter Klick direkt danach bringt deshalb wenig.

**Schwerpunkt neue Inserate.** Solange die Deals-Seite sichtbar offen ist, gibt der Scanner mehr
Anfragen für neue Inserate aus: Nachprüfungen und gezielte Börsen-Abfragen bekommen die Hälfte,
tiefe Abrufe ein Drittel ihres üblichen Anteils. In einer 20-minütigen Messung im Wechsel kamen so
gut 60 % mehr neue Inserate pro Minute herein (rund 900 statt 560), dafür gab es gut ein Drittel
weniger Nachprüfungen. Ist die Seite zu oder im Hintergrund, läuft nach gut einer Minute alles
wieder normal. Abschalten unter Einstellungen → „Schwerpunkt bei offener
Deals-Seite“.

**Markt.** Was die gesammelten Daten zeigen: die zuletzt erkannten Verkäufe mit Link zum Inserat,
wie gut Verkäufe erfasst werden, neue Inserate und erkannte Verkäufe pro Stunde,
**Treffsicherheit der Schätzung** (jeder erkannte Verkauf wird geschätzt, ohne ihn selbst zu kennen,
und mit dem echten Preis verglichen), Marken mit den meisten Verkäufen (Verkaufspreis, Angebotspreis, wie viel davon tatsächlich
bezahlt wird, wie viele am ersten Tag weggehen, Verkaufsquote), Bereiche und was aus den besten
Deals wurde.

**Börse.** Tageskurse für Produkte und Marken, Indizes für Kategorien (siehe [Börse](#börse)).

**Bereiche.** Der Scanner teilt Vinted in rund 140 Bereiche (z. B. „Herren › Schuhe › Sneaker“,
„Elektronik › Videospiele & Konsolen“, „Sport › Fahrradfahren“). Belebte Bereiche teilt er von selbst
in ihre Unterkategorien, dazu kommen gezielte Abfragen für die Börse (siehe „Wie er sucht“).
Kinderkleidung, Unterwäsche und Ähnliches bleiben außen vor. Einzelne Bereiche kannst du auslassen.

**Einstellungen.** Mindestpreis (Standard 10 €), Höchstpreis als Budget pro Kauf (filtert schon bei
Vinted), Versandkosten, Tempo, Anteil für Nachprüfungen, Preisvorschläge, Speicherdauer, gezielte
Abfragen für die Börse, Stand des Dauerbetriebs.

**Ohne Login.** Der Markt-Scanner ruft Vinted immer ohne Login ab, auch wenn im alten Radar ein
Vinted-Cookie gespeichert ist. Vinteds AGB verbieten automatisierte Abrufe (Bots, Scraping, Data
Mining); als Folge nennt Vinted unter anderem die Sperrung des Kontos. Ohne Login hängen die
Abrufe nicht an deinem Konto. Bremsen oder sperren kann Vinted dann aber weiterhin deine
Internetverbindung.

### Wie er sucht

* Auf vinted.de erscheinen über 450 neue Inserate pro Minute (gemessen), Vinted liefert pro
  Abfrage nur alle ~2 Minuten Neues und bremst ab etwa 35 Anfragen pro Minute. Alles zu sehen ist
  deshalb unmöglich.
* Der Scanner lernt je Bereich, wie viel Gewinn ein Abruf bringt, und fragt ergiebige Bereiche öfter
  ab (mit einer Seite mehr, wenn dort alles neu ist). Neue Bereiche bekommen erst einmal eine Chance,
  und jeder soll mindestens stündlich drankommen, damit die Marktdaten vollständig bleiben. Je
  länger ein Bereich überfällig ist, desto dringender wird er – sonst kämen ruhige Bereiche (Sport,
  Home, Hobby) kaum dran, sammelten keine Vergleiche und fänden deshalb auch keine Deals.
* Bremst Vinted, pausiert der Scanner und senkt das Tempo von selbst.
* **Feiner werden:** Vinted nennt in der Liste nicht die Kategorie eines Inserats, sie kommt vom
  abgefragten Bereich. Belebte Bereiche teilt der Scanner deshalb von selbst in ihre
  Unterkategorien, z. B. „Videospiele & Konsolen“ in Konsolen, Spiele, Zubehör usw. Das passiert bei
  Elektronik, Sammler- und Designerartikeln, Home, Sport, Medien und Spielzeug ab 6 neuen Inseraten
  pro Minute, bei Mode ab 15 (bis zu drei Ebenen tief). So wissen Marktdaten und Börse genauer, was
  ein Inserat ist. Bewertet wird weiter mit allen Daten des ursprünglichen Bereichs, damit genug
  Vergleiche da sind. Die Aufteilung bleibt nach einem Neustart erhalten.
* **Gezielte Abfragen:** Für die 25 umsatzstärksten Börsen-Produkte und deine Merkliste sucht der
  Scanner zusätzlich gezielt nach Marke und Modell in ihrer Kategorie (z. B. „Nintendo Switch OLED“
  in Konsolen). Die Marke fragt er per Markenfilter ab, sobald er ihre Vinted-Kennung von einer
  Inseratsseite kennt, sonst als Suchwort. Das bringt mehr Daten und mehr erkannte Verkäufe je Wert.
  Standard: 12 % der Anfragen, einstellbar unter Einstellungen → Börse: gezielte Abfragen.

### Wie er den Markt lernt

* Jedes gesehene Inserat wird gespeichert (Marke, Kategorie, Zustand, Größe, Preis).
* **Verkäufe erkennen:** Verschwindet ein Inserat aus der „Neueste“-Liste, obwohl es noch darin
  stehen müsste, wird seine Seite geprüft: verkauft (mit Preis), gelöscht, reserviert oder „Kauf
  läuft“ (nicht mehr kaufbar, aber noch nicht als verkauft markiert – wird nach 3 Std. erneut
  geprüft). Wieder aufgetauchte Inserate gelten als noch zu haben.
* **Tiefe Abrufe:** Seite 1 zeigt nur die neuesten ~96 Inserate eines Bereichs, in belebten Bereichen
  nur wenige Minuten lang. Deshalb ruft der Scanner regelmäßig die Seiten 1–3 ab (rund 290 Inserate)
  und vergleicht sie mit dem letzten tiefen Abruf. So fallen auch Verkäufe auf, die erst nach
  Stunden passieren. Dafür gehen standardmäßig 15 % des Tempos drauf, für Nachprüfungen 30 %.
* **Zufallsstichprobe:** Zusätzlich wird eine Stichprobe nach 6 Std., 1, 3 und 7 Tagen nachgeprüft,
  Deals nach 45 Minuten. Nur die Stichprobe zählt für Verkaufsquoten – verschwundene Inserate und
  Deals verkaufen sich überdurchschnittlich oft und würden die Quote verfälschen. Jede Prüfung wird
  mit ihrem Anlass gespeichert.
* **Wie gut das klappt**, zeigt der Markt-Tab unter „Wie gut Verkäufe erfasst werden“: wie lange ein
  Inserat im Blick bleibt, wie viele Verschwundene tatsächlich verkauft waren, wie viele noch nicht
  geprüft sind, und eine Schätzung der Verkäufe inklusive der noch nicht geprüften. Alle Verkäufe
  zu sehen ist unmöglich: Vinted zeigt pro Abfrage höchstens 960 Inserate, Inseratsseiten kosten je
  eine Anfrage, und das Tempo ist begrenzt.
* **Angebot vs. Verkauf:** Solange es wenige Verkäufe gibt, schätzt das Tool aus Angebotspreisen und
  rechnet sie mit dem gelernten Verhältnis Verkaufspreis : Angebotspreis herunter (anfangs 85 %).
  Gelernt wird das Verhältnis, indem jeder Verkauf mit den Angebotspreisen ähnlicher Inserate
  verglichen wird – aber nur Verkäufe, die **mindestens 2 Stunden** online waren. Was in Minuten
  weggeht, war meist zu billig eingestellt (im Test im Mittel 36 % unter den Vergleichen). Daraus
  gelernt, hielt das Tool jedes Angebot für überteuert und fand in günstigen Bereichen praktisch nie
  einen Deal. Bis es 40 solcher Verkäufe gibt, zählt der Startwert 85 % mit.
* **Preisvorschläge:** Nach dem Verkauf zeigt die Inseratsseite den zuletzt angezeigten Preis, nicht
  den bezahlten. Viele Artikel gehen aber über Preisvorschläge darunter weg (Vinted erlaubt bis
  40 % weniger). Laut einer Auswertung von 198.697 Vinted-Einzelverkäufen ([Bleam, 21.8.–20.10.2026](https://bleam.app/en/blog/vinted/etude-negociation-vinted-2026))
  gehen 3 von 4 mit Rabatt weg:

  | Preis | mit Rabatt | üblicher Rabatt | Abschlag über alle Verkäufe |
  |---|---|---|---|
  | unter 10 € | 54 % | 22 % | 12 % |
  | 10–20 € | 75 % | 20 % | 15 % |
  | 20–35 € | 79 % | 18 % | 14 % |
  | 35–60 € | 83 % | 14 % | 12 % |
  | ab 60 € | 84 % | 14 % | 11 % |

  Der Abschlag über alle Verkäufe ist Anteil × üblicher Rabatt (die Studie nennt den Rabatt für
  die rabattierten Verkäufe). Diesen Abschlag zieht das Tool von jedem erkannten Verkauf ab,
  zwischen den Preisstufen gleitend, bevor Verkäufe in die Bewertung, die Markt-Tabellen und den
  Export („geschaetzt_bezahlt“) eingehen. Gespeichert bleibt der angezeigte Preis, so lässt sich
  die Einstellung jederzeit ändern (Einstellungen → Preisvorschläge: laut Studie, fester Wert oder
  gar nicht). Die Daten stammen von Verkäufern, die Bleam nutzen (Wiederverkäufer mit
  automatischen Angeboten). Private Verkäufer geben vielleicht weniger nach, für deinen eigenen
  Weiterverkauf passt der Wert aber gut.
* Inserate werden nach der Speicherdauer gelöscht (Standard 3 Tage). Gemessen: rund 500 neue
  Inserate pro Minute, also gut 700.000 am Tag. Bilder werden 12 Stunden lang gespeichert, danach
  nur noch bei möglichen Deals; die Begründung nur bei möglichen Deals. Gemessen: knapp 400 Byte pro Inserat, also etwa 300 MB pro Tag und knapp 1 GB bei
  3 Tagen. Wer weniger Platz hat, stellt unter Einstellungen 1–2 Tage ein. Verkäufe,
  Prüfergebnisse, Tageszahlen und alle Inserate mit bekanntem Ausgang (verkauft, verschwunden,
  gelöscht, nachgeprüft – Tabelle „history“) bleiben dauerhaft.

### Börse

Die Börse macht aus den gesammelten Daten Kurse, wie bei Aktien, nur für Produkte auf Vinted.

* **Werte:**
  * **Produkte** erkennt das Tool selbst aus den Titeln: Wörter, die fast nur bei einer Marke in
    einer Kategorie vorkommen („Dunk“ bei Nike-Sneakern, „501“ bei Levi's, „Airwrap“ bei Dyson),
    dazu häufige Zusätze („Dunk Low“, „Air Force 1“). Produkte mit sehr breiter Preisspanne (z. B.
    Spiele und Konsolen gemischt) werden verworfen.
  * **Marken** je Kategorie („Nike · Sneaker“), Damen und Herren zusammen.
  * **Eigene Werte** legst du mit „+ Eigener Wert“ an: Marke, Wörter, die im Titel vorkommen müssen,
    ausgeschlossene Wörter, Kategorien und Preisspanne.
  * Mit ★ kommt ein Wert auf die **Merkliste**; Merkliste-Werte fragt der Scanner gezielt ab.
* **Kurs** = geschätzter Verkaufspreis eines typischen Artikels in sehr gutem Zustand:
  * Je Wert und Tag werden die neuen Angebote und die erkannten Verkäufe (nach Abzug der üblichen
    Preisvorschläge) zusammengefasst und **dauerhaft** gespeichert, auch wenn die Inserate selbst
    nach der Speicherdauer gelöscht werden.
  * Preise anderer Zustände werden umgerechnet (die Faktoren lernt das Tool aus den Daten),
    Ausreißer fallen weg. Angebotspreise zählen mit dem gemessenen Verhältnis von Verkaufs- zu
    Angebotspreis, ein Verkauf so viel wie drei Angebote.
  * Der Kurs wird wie bei einem Kalman-Filter geglättet: Tage mit wenigen Daten verschieben ihn kaum.
    Das Band um den Kurs zeigt die Unsicherheit (95 %).
  * **Nur neue Inserate zählen als Angebot:** beim ersten Sehen höchstens 6 Stunden alt (geschätzt
    aus der Inserats-ID). Alte Ladenhüter, die der Scanner z. B. beim Start sieht, sind oft zu teuer
    und würden den Kurs nach oben ziehen.
* **Indizes** wie ein Aktienindex: Start = 100, danach der nach Umsatz gewichtete Durchschnitt der
  Kursänderungen aller Marken-Werte, für den ganzen Markt („Vinted gesamt“), die Hauptbereiche
  (Damen, Herren, Elektronik …), Kategorien und Marken. Eine andere Mischung (heute mehr teure,
  morgen mehr billige Inserate) verfälscht ihn so nicht.
* **Tabelle:** Kurs mit Band, Veränderung über 1, 7 und 30 Tage, Angebote pro Tag, Verkäufe der
  letzten 7 Tage, typische Zeit bis zum Verkauf und Verlauf. Sortierbar nach Umsatz, Gewinnern,
  Verlierern, Verkäufen und schnellstem Verkauf.
* **Klick auf einen Wert:** Kursverlauf mit Band, erkannten Verkäufen als Punkte und den Angeboten
  pro Tag darunter (auch als Tabelle). Dazu aktuelle Angebote 15–60 % unter Kurs (noch billiger ist
  fast immer ein anderes Produkt oder ein Fake), die letzten Verkäufe mit Link und die Kriterien
  des Werts.
* **Neu berechnet** wird alle 30 Minuten, nach neuen Werten gesucht alle 6 Stunden. Werte, deren
  Preis unter dem 1,5-Fachen des Mindestpreises liegt, legt die Börse nicht an: Billigere Inserate
  lädt der Scanner gar nicht, der Kurs wäre verzerrt.
* **Geduld:** Am ersten Tag gibt es nur Tageswerte. Veränderungen über 7 und 30 Tage erscheinen,
  sobald die Daten so weit zurückreichen. Je länger der Scanner läuft, desto ruhiger und genauer
  werden die Kurse.

### Kurs auf Abruf (Börse)

Der Tab, der sich in der Börse zuerst öffnet. Du filterst wie bei Vinted, zum Beispiel
**Edwin › Herren › Kleidung › Jeans › 505**, und bekommst dafür einen Kurs aus Verkaufspreisen und die
letzten Verkäufe mit Link.

* **Anlegen:** Marke (Vorschläge aus den gesammelten Daten), eine oder mehrere Kategorien (Suche über
  alle Vinted-Kategorien, Unterkategorien zählen mit), optional ein Modell und Wörter, die nicht
  vorkommen dürfen (z. B. „kinder, damen“). Was schon in der Datenbank liegt, wird sofort übernommen.
* **Vollständige Verfolgung:** Der Scanner ruft regelmäßig *alle* aktiven Inserate der Nische ab, über
  Vinteds Markenfilter, die Kategorie und das Modell als Suchwort. Über 960 Treffer (Vinteds Grenze je
  Suche) wird in Preisbänder zerlegt. Die Bänder werden gespeichert, der nächste Durchlauf braucht
  dann weniger Anfragen.
* **Modell nur im Titel:** Vinteds Textsuche findet „505“ auch in Beschreibungen. Mitglied ist deshalb
  nur, wessen Titel alle Modellwörter als ganze Wörter enthält.
* **Verkäufe:** Fehlt ein Inserat im nächsten vollständigen Durchlauf, wird seine Seite vor allen
  anderen Nachprüfungen geprüft: verkauft (mit Preis), gelöscht oder doch noch da. In belebten Nischen
  (ab 6 Uploads am Tag) wird dazwischen stündlich, ab 48 am Tag halbstündlich die neueste Seite
  abgefragt. So fallen auch Inserate auf, die zwischen zwei Durchläufen eingestellt und verkauft werden.
* **Kurs:** nur aus Verkaufspreisen, geschätzt bezahlt (also nach dem üblichen Preisvorschlag) und auf
  „sehr gut“ umgerechnet, geglättet wie die anderen Kurse. Ab 5 Verkäufen in 60 Tagen, vorher steht
  „Noch kein Kurs“ mit der Spanne der aktuellen Angebotspreise.
* **Detailansicht:** Kursverlauf mit Verkäufen pro Tag, Verkaufspreis (Median 30 Tage), aktive
  Angebote, Uploads pro Tag, Zeit bis zum Verkauf, Inserate unter Kurs, die letzten Verkäufe mit Link
  und was die Nische an Anfragen kostet.
* **Tempo:** Nischen bekommen bis zu 20 % der Anfragen (Einstellungen → Kurs auf Abruf), der erste
  Durchlauf einer neuen Nische bis zur Hälfte. Ein Durchlauf kostet je 96 Inserate eine Anfrage und
  kommt alle 2 bis 12 Stunden, große Nischen seltener.

Gemessen im Test gegen vinted.de:

| Nische | Inserate | erster Durchlauf | Anfragen am Tag (geschätzt) |
|---|---|---|---|
| Edwin › Jeans › 505 | 21 | 3 Anfragen, Sekunden | etwa 12 |
| Edwin › Jeans | rund 7.100 | 86 Anfragen, etwa 10 Min. | etwa 180 |
| Levi's › Jeans › 501 | über 10.000 | über 140 Anfragen | einige Hundert |

Bei normalem Tempo stehen für Nischen etwa 8.600 Anfragen am Tag bereit. Das reicht für viele kleine
Nischen (Modelle) oder eine Handvoll großer.

Grenzen:

* **Kein Blick zurück:** Vinted zeigt keine alten Verkäufe. Der Verlauf beginnt mit dem Anlegen, dazu
  kommt, was der Scanner vorher schon gesammelt hat.
* **Preisvorschläge sind unsichtbar:** Vinted zeigt nur den zuletzt angezeigten Preis. Deshalb wird der
  übliche Preisvorschlag abgezogen (Einstellungen → Preisvorschläge).
* **Wenige Verkäufe:** Kleine Nischen haben wenige Verkäufe. Der Kurs ist dann eher ein Monats- als
  ein Tageskurs.
* **Modellerkennung über den Titel:** Wer „Edwin Jeans“ ohne Modellnummer einstellt, fehlt in
  „Edwin › Jeans › 505“.

### Markenpanel (Börse)

Das Markenpanel ist der zweite Tab der Börse. Es nimmt von jeder Panel-Marke
eine **gleich große, zufällige Stichprobe**. So entstehen Kurse, die nicht davon abhängen, wo der
Scanner gerade sucht.

* **Welche Marken:** die 150 häufigsten der letzten 7 Tage (ohne Sammelbegriffe wie „Diverse“), dazu
  deine eigenen. Die Auswahl wird alle 6 Stunden neu bestimmt. Eine Marke bleibt drin, solange sie
  unter den 225 häufigsten ist, damit ihre Kursreihe nicht abreißt.
* **Uploads:** Der Scanner ruft regelmäßig die neuesten Inserate genau dieser Marke ab (Vinteds
  Markenfilter, alle Preise, auch unter dem Mindestpreis). Bei normalem Tempo kommt jede Marke etwa
  alle 30 Minuten dran, dafür gehen 15 % der Anfragen drauf. Daraus misst er, wie viele neue
  Inserate pro Tag kommen, und die Angebotspreise.
* **Verkäufe:** Von den frischen Inseraten jeder Marke wird gleich viele zufällig ausgewählt und
  genau einmal geprüft, zufällig nach 6 Stunden, 1, 3 oder 7 Tagen. Daraus ergibt sich, welcher
  Anteil nach dieser Zeit verkauft ist (mit 95-%-Spanne), und die Verkaufspreise. Die Hälfte aller
  Nachprüfungen geht an diese Stichprobe.
* **Kurs:** typischer Verkaufspreis eines Inserats der Marke in sehr gutem Zustand, berechnet wie bei
  den anderen Werten.
* **Datenlage:** „gut“ ab 300 Angebotspreisen, 150 Prüfungen und 40 Verkäufen in 7 Tagen,
  „ausreichend“ ab 100 / 50 / 12, sonst „knapp“.
* **Einstellungen → Markenpanel:** ein/aus, 50 bis 250 Marken, 10 bis 25 % der Anfragen und eigene
  Marken (durch Komma getrennt).

**Was mit einem Rechner möglich ist** (normales Tempo, 30 Anfragen pro Minute, etwa 43.000 am Tag):

| | 150 Marken |
|---|---|
| Abrufe je Marke | etwa alle 30 Min. |
| geprüfte Inserate je Marke | etwa 40 am Tag, 300 pro Woche |
| davon verkauft (geschätzt) | etwa 100 pro Woche |
| Ergebnis | Wochenkurse für die Panel-Marken; Tageskurse nur für die größten 20–50 |

Grenzen:

* **Nicht alle Marken:** Es gibt über 18.000 Marken. Die häufigsten 150 decken etwa 45 % aller Inserate
  mit Marke ab. Für seltene Marken reicht die Stichprobe nicht.
* **Engpass Nachprüfungen:** Jedes geprüfte Inserat kostet eine Anfrage. Mehr Marken heißt weniger
  Daten je Marke. Mehr wäre nur mit mehr Anfragen möglich, also einem zweiten Rechner an einem
  anderen Internetanschluss und einer Zusammenführung der Daten (gibt es noch nicht).
* **Marke, nicht Modell:** Der Markenkurs mischt alles, was die Marke verkauft. Für einzelne Modelle
  gibt es weiter die Werte unter „Produkte“.
* **Zeit:** Die Verkaufsquote nach 7 Tagen gibt es erst nach einer Woche Laufzeit, Wochenkurse nach
  etwa 2 Wochen.

### Daten sichern und exportieren

* **Automatische Sicherung** alle 6 Stunden, beim Start und beim Beenden (Strg + C oder Terminal
  schließen) in den Ordner `backups` neben der Datenbank (`~/.vinted-snipe/backups`). Gesichert
  werden die dauerhaften Daten – Verkäufe, Prüfergebnisse, Verlauf, Tageszahlen, Einstellungen –
  als eigene kleine SQLite-Datei (`vinted-markt-JJJJ-MM-TT_HH-MM.db`). Die letzten 14 bleiben.
* Unter **Einstellungen → Sicherung** lassen sich Ordner (z. B. in iCloud Drive oder Dropbox),
  Abstand und Anzahl ändern. „Komplett sichern“ kopiert zusätzlich alle gespeicherten Inserate
  (groß, mehrere hundert MB).
* **Export als CSV** (Markt-Tab oder Einstellungen): alle Verkäufe (angezeigter und geschätzt
  bezahlter Preis) und der Verlauf, jede Zeile mit Link zum Inserat auf Vinted. Öffnet sich in Excel
  und Numbers.
* Die Daten liegen nicht im Programmordner. Beim Update (ZIP ersetzen) bleiben sie erhalten.

### Wenn Vinted den Scanner blockiert

Statt der Seite schickt Vinted dann eine Browser-Prüfung von Cloudflare („Please wait – Enable
JavaScript and cookies to continue“). Das ist keine kurze Bremse: Erneutes Abfragen hält die Sperre
eher aufrecht. Der Scanner

* erkennt die Prüfung, hält **alle** Abrufe an und zeigt oben rot „Vinted blockiert seit …“,
* versucht es nur mit **einem einzelnen Abruf** wieder – nach 15, 30 und 60 Minuten, danach alle
  1–2 Stunden – und merkt sich das auch über Neustarts,
* meldet auf dem Mac in der Mitteilungszentrale, wenn auch der erste Versuch scheitert und wenn es
  wieder geht,
* läuft danach 6 Stunden mit halbem Tempo an,
* speichert eine Inseratsseite ohne Inseratsdaten nie als „noch zu haben“ (sonst stimmen
  Verkaufsquoten und Börse nicht).

`python3 -m vinted_snipe pruefen` zeigt den Datenstand, die Nachprüfungen je Tag und macht je einen
Testabruf von Start-, Such- und Inseratsseite. Findet er Tage mit vielen Nachprüfungen, aber keinem
einzigen Verkauf und keinem gelöschten Inserat (so sieht es aus, wenn statt Inseratsseiten etwas
anderes kam), entfernt `python3 -m vinted_snipe pruefen --reparieren` diese Prüfungen; die
verschwundenen Inserate werden später neu geprüft.

**Wichtig:** Die Schätzungen sind am Anfang grob. Lass den Scanner möglichst lange laufen – nach
ein paar Tagen gibt es Verkaufsquoten, nach ein bis zwei Wochen genug Verkäufe für viele Marken.
Prüf vor dem Kauf trotzdem Fotos, Größe und Echtheit.

## Version 2: Radar (alt)

Das Radar mit eigenen Suchen liegt weiter unter `http://localhost:8000/radar`, die klassische
Oberfläche unter `/klassisch`. Es läuft immer nur ein Scanner gleichzeitig; umschalten kannst du
unter Einstellungen → Scanner. Der Stand von Version 2 ist der Commit `2240815`.

### Radar

Das Radar ist der Feed in Version 2. Ziel: schneller und treffsicherer sein als Vinteds eigene
Suche.

- **Neue Inserate nach Sekunden statt Minuten.** Gemessen: Vinted erneuert die Ergebnisse jeder
  Suche nur etwa alle 2 Minuten, jede Suche zu ihrem eigenen Zeitpunkt. Das Radar lernt diesen Takt
  pro Quelle und fragt genau um die erwartete Erneuerung herum ab: einmal kurz davor, einmal
  Sekunden danach (höchstens dreimal), dazwischen gar nicht. Ruhige Suchen, bei denen nichts Neues
  kam, verbrauchen so kein Tempo für die anderen. In der Simulation mit 22 eigenen Suchen findet das
  Radar ein neues Inserat im Median 4 Sekunden, nachdem Vinted es zeigt (vorher 61 Sekunden).
  Bis zu drei Abfragen laufen parallel, die Seiten werden komprimiert geladen (4,5× weniger Daten).
- **Scannt durchgehend.** Deine Suchen (gespeicherte Quellen und deine letzten 12 Suchen) werden
  laufend erneut geprüft, jede in ihrem Vinted-Takt. In den Pausen dazwischen scannt das Radar
  **passende Suchen als Lückenfüller**, die andere Inserate finden als deine eigenen:
  - *andere Sprache*: „Ralph Lauren pullover“ → „Ralph Lauren pull“, „… maglione“, „… sweater“
    (vinted.de zeigt Inserate aus ganz Europa; die häufigsten Wörter werden zuerst genommen),
  - *ähnliche Marke*: zu „Carhartt jacke“ z. B. „Dickies jacke“, „Stüssy jacke“ (nur bei allgemeinen
    Begriffen, nicht bei Modellnamen wie „dunk“),
  - *breiter*: „Carhartt jacke“ → alle neuen Carhartt-Inserate,
  - *dein Geschmack*: Marken, die du anklickst, merkst oder die Vinted dir empfiehlt.

  Jede passende Suche bekommt eine Quote „gute Inserate pro Abruf“ (Deal, schnell verkauft, von dir
  angeklickt oder gemerkt; gezählt wird nur, wer ein Inserat zuerst gefunden hat). Ergiebige werden
  öfter gescannt, schwache seltener, neue bekommen erst einmal eine Chance. Unter **„Scannt
  laufend … · Details“** siehst du alle Suchen mit ihrem Ertrag, kannst eine passende Suche mit
  📌 als eigene übernehmen oder mit ✕ abwählen und das Tempo einstellen (sparsam 20, normal 30, zügig 40,
  schnell 60 Anfragen pro Minute). Deine eigenen Suchen haben immer Vorrang: Erst wird das Tempo
  für ihre Abrufe in der nächsten Minute reserviert, Lückenfüller bekommen nur den Rest, und
  selbst angelegte Suchen kommen vor automatischen. In „⚙ Meine Suchen“ steht bei jeder Suche,
  wann sie zuletzt und wie oft sie geprüft wird. Reicht das Tempo für alle Suchen nicht, steht dort
  ein Hinweis. Vorrang gilt auch im Feed: Was nur ein Lückenfüller gefunden hat, rutscht etwas nach unten, außer es passt zu dir.
  Auch beim Abgleich zählen Übersetzungen: Eine Suche „pullover“ nimmt „Pull Ralph Lauren“ mit.
- **⚙ Meine Suchen** (oben links im Radar): Hier legst du die regelmäßigen Suchen selbst fest:
  Marken, Begriffe, **Kategorien** (Suchfeld über alle Vinted-Kategorien, dazu „nur Damen“/„nur
  Herren“), Wörter ausschließen und Preisbereich. Mit einer Kategorie sucht schon Vinted nur dort.
  Automatisch beobachtete Suchen (Suchverlauf, oft angeklickte Marken, zu Gemerktem) kannst du mit
  „Übernehmen & anpassen“ zur eigenen Suche machen oder mit ✕ abwählen. Dort stehen auch die
  Einstellungen: Kinderartikel ausblenden, automatische Quellen, passende Suchen, Tempo.
- **Kinderartikel ausblenden** (Standard: an): Kindergrößen (62–176 cm wie „128“, „164“, Alter wie
  „8 Jahre“, „14 ans“, „12 mesi“), Wörter wie „Kinder“, „enfant“, „bambino“, „ragazza“, „junior“
  im Titel und Kinder-Kategorien.
- **Keine Schein-Angebote:** Gewinnspiele („jeu concours“, „Gewinnspiel“), Tausch- und Suchanzeigen
  und Platzhalterpreise unter 2 € werden immer ausgeblendet.
- **Live ohne Warten.** Die Seite fragt alle 3 Sekunden beim Programm nach. Neues erscheint von
  selbst (Karte mit „NEU“); bist du weiter unten, erscheint oben „▲ 3 neue Gelegenheiten“.
  **↻ Aktualisieren** (oder Taste **R**) sortiert sofort neu und schaut bei Vinted nach.
- **Chance auf schnellen Verkauf.** Jede Karte zeigt, wie wahrscheinlich das Inserat innerhalb
  einer Stunde nach dem Upload verkauft ist. Die Prognose startet mit Erfahrungswerten
  (Preisvorteil, Likes pro Stunde, Flamme, Marke, Preis) und **lernt laufend dazu**: Das Radar merkt
  sich frische Inserate, prüft eine Stunde später, ob sie verkauft sind, und passt das Modell an.
  Wie gut es schon ist, steht unten auf der Seite.
- **Verkauft erkennen.** Verschwindet ein Inserat aus der „Neueste“-Liste, obwohl es noch darin
  stehen müsste, ist es meist verkauft. Stichproben auf der Inseratsseite bestätigen das. Die Leiste
  **„Verpasst – gerade verkauft“** zeigt, was dir in den letzten 45 Minuten entgangen ist und nach
  wie vielen Minuten.
- **Echter Preisvorteil.** Gezählt wird vor allem der Abstand zum Median *ähnlicher* Inserate.
  Der Median der ganzen Suche (eine Mütze neben lauter Jacken wirkt immer billig) zählt nur schwach
  und ist auf der Karte grau.
- **Vinteds Empfehlungen (mit Login).** Mit eingetragenem Vinted-Cookie lädt das Radar alle
  2 Minuten deine persönlichen Vorschläge von der Vinted-Startseite. Sie erscheinen als
  „Vinted empfiehlt“ und schärfen dein Geschmacksprofil.
- **Bewertung** = Chance auf schnellen Verkauf (50 %) + Preisvorteil (32 %) + Frische (18 %),
  gemischt mit „passt zu dir“ (15–30 %, je mehr das Radar über dich weiß). Inserate mit Flamme unter
  2 Stunden stehen immer oben.
- **Filter:** Zeitraum (30 Min. bis 12 Std.), Sortierung (beste Gelegenheit, schnellster Verkauf,
  neueste, Rabatt, Preis), nur Gelegenheiten, nur Flamme, gesehene ausblenden, Höchstpreis, Größen.

Quellen legst du unter *Suche → Als Feed-Quelle speichern* an oder direkt auf der leeren
Startseite (Marken und Begriffe, durch Komma getrennt).

## Klassische Ansicht (`/klassisch`)

1. **Suche** – mehrere Begriffe, Marken und Kategorien auf einmal eingeben (z. B. Marken
   *Nike, Adidas*, Begriff *sneaker*, Kategorie *Herren › Sneaker*). Marken × Begriffe werden zu
   einzelnen Abfragen kombiniert. Marken werden über Vinteds exakten Markenfilter gesucht, nicht
   nur als Suchwort. Du siehst Durchschnitt, Durchschnitt ohne Ausreißer, Median,
   Preisverteilung und die Werte je Abfrage.
2. **Als Feed-Quelle speichern** – ab dann fragt der Feed diese Suche dauerhaft unter
   „Neueste“ ab. Deine letzten Suchen und oft angeklickte Marken beobachtet er automatisch mit.
3. **Feed** – zeigt neue Inserate, sortiert nach einer Bewertung aus
   - **Preisvorteil**: Preis im Vergleich zu *ähnlichen* Inseraten (gleiche Marke, ähnliche
     Titelwörter, bevorzugt gleicher Zustand). Auf jeder Karte steht Ø und Median der
     Vergleichsinserate und wie viele es sind.
   - **Nachfrage**: Likes pro Stunde seit dem Upload, Vinted-Flamme, Angebots-Hinweis.
   - **Passt zu dir**: Marken, Begriffe, Größen und Preisbereich aus deinen Aktionen.
   - **Frische**: je neuer, desto besser (zählt fast so stark wie der Preisvorteil).

   Ganz oben steht immer ein eigener Block **„🔥 Gefragt & unter 2 Std. online“**: Inserate mit
   Vinted-Flamme, die seit weniger als 2 Stunden online sind, die neuesten zuerst. Das gilt im
   Feed und bei den Suchergebnissen, egal welche Sortierung gewählt ist.
4. **♡ Merken / ✕ Ausblenden / Anklicken** – jede Aktion verbessert den Feed. Was der Feed
   gelernt hat, siehst du unter „Profil & Quellen“ (und kannst es zurücksetzen).
   - Inserate, die einem **gemerkten** ähneln (Marke, Titelwörter, Größe, Preis), rutschen nach
     oben („ähnlich wie dein gemerktes …“); solche wie **ausgeblendete** nach unten.
   - Je mehr Aktionen, desto stärker zählt „passt zu dir“ (12 % bis 30 % der Bewertung).
   - Zu gemerkten Inseraten beobachtet der Feed automatisch passende Suchen
     (z. B. gemerktes Ralph-Lauren-Polohemd → *Ralph Lauren* + *polo*).
   - Fast gleiche Inserate stehen nicht direkt hintereinander.
   - Was dir schon mehrmals oben gezeigt wurde und du nie angeklickt hast, rutscht langsam nach
     unten; mit „Schon gesehene ausblenden“ verschwindet es ganz. Reservierte Inserate fallen weg.
5. **↻ Aktualisieren** – startet sofort eine Runde bei Vinted (auch wenn der Feed pausiert ist).

Bei der Suche gibt es das Häkchen „🔥 Nur Inserate mit Flamme“ und bei den Ergebnissen den Filter
„Online seit höchstens“. Filter im Feed: Abstand zum Median ähnlicher Inserate (mindestens und höchstens, z. B.
30–70 % darunter), „🔥 Nur mit Vinted-Flamme“, Upload-Zeitraum (1 Std. bis 3 Tage), Mindest-Likes,
Höchstpreis, Größen, „nur gefragte“, verdächtig billige, gepushte, gewerbliche oder beworbene
Inserate ausblenden. Optional gibt es eine Browser-Benachrichtigung bei neuen Deals.

## Nur die neuesten N Inserate

Unter „Umfang“ lässt sich statt „alle“ auch **„Neueste 100 … 5.000“** wählen. Ausgewertet werden
dann genau die zuletzt hochgeladenen Inserate je Abfrage – Durchschnitt und Median beschreiben das
aktuelle Angebot. „Neu“ richtet sich nach der Upload-Zeit; alte, hochgeschobene Inserate zählen
nicht dazu. Über 960 hinaus teilt das Tool die Suche bei Bedarf in Preisbänder und führt sie
wieder nach Upload-Zeit zusammen.

## Gründlichkeit: möglichst nah an alle Inserate

Vinted liefert pro Suche höchstens **960 Inserate** (10 Seiten à 96), egal wie viele es gibt.
Damit Durchschnitt und Median trotzdem für *alle* Inserate stimmen, teilt das Tool große Suchen
automatisch in Preisbänder auf (z. B. 0–12 €, 12–20 €, …) und, wo nötig, zusätzlich nach Zustand,
bis jedes Teil unter der Grenze liegt. Aus jedem Teil werden Inserate geladen, und die Statistik
wird nach der Größe jedes Teils hochgerechnet. Die Kachel „Abdeckung“ zeigt, wie viel davon
wirklich geladen wurde.

| Gründlichkeit | Seitenabrufe je Abfrage | Dauer ca. |
|---|---|---|
| Schnell | 2 | 3 s |
| Gründlich (Standard) | 30 | 45 s |
| Sehr gründlich | 100 | 2–3 Min. |
| Maximal | 400 | 7–10 Min. |

Kleine Suchen (unter einigen tausend Inseraten) werden ab „Gründlich“ oft komplett geladen.
Breite Suchen wie *ralph lauren* haben über 50.000 Inserate; sie komplett zu laden würde eine
Stunde und mehr dauern und Vinted riskieren lassen, dass es blockiert. Die hochgerechneten Werte
bilden aber auch dann die ganze Menge ab. Eine laufende Suche lässt sich abbrechen; das
Zwischenergebnis bleibt erhalten.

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
  kannst du optional dein Vinted-Session-Cookie eintragen und den Login einschalten (standardmäßig
  aus), dann ruft das alte Radar Vinted als du ab. **Risiko:** Vinteds AGB verbieten automatisierte
  Abrufe; mit Login hängen sie an deinem Konto, und Vinted kann es sperren. Der Markt-Scanner
  verwendet den Login nie. Das Cookie bleibt lokal.
  Vinted erneuert das Login im Browser regelmäßig; ein kopiertes Cookie läuft irgendwann ab. Lehnt
  Vinted es ab oder liefert damit keine Trefferliste mehr, scannt das Tool automatisch **ohne
  Login weiter** und zeigt oben „Login abgelaufen“. Dann einfach ein neues Cookie eintragen.

## Kommandozeile

Einzelne Suche ohne Oberfläche:

```bash
python3 -m vinted_snipe search nike dunk low --pages 3 --size 42,42.5 --max-price 40
```

Alle Optionen: `python3 -m vinted_snipe search --help`.
Datenpaket für den Sniper als Datei: `python3 -m vinted_snipe paket --out paket.json.gz`.
Prüfen, ob Vinted diesen Rechner abrufen lässt (und Daten aus einer Sperrzeit reparieren):
`python3 -m vinted_snipe pruefen` bzw. `python3 -m vinted_snipe pruefen --reparieren`.
Sniper starten: `python3 -m vinted_snipe sniper` (Optionen: `--paket`, `--server`, `--port`, `--db`).
Im Heimnetz erreichbar (nur mit Admin-Konto, siehe „Zentraler Server“): `python3 -m vinted_snipe web --netz`.
Weboberfläche mit eigener Datenbank oder anderem Port:
`python3 -m vinted_snipe web --port 8080 --db ./meine.db`.

## Hinweise

- **Viele Daten, trotzdem schnell:** Vergleichspreise werden nur für neue und gerade aktive Inserate
  berechnet (400 pro Durchgang, neueste zuerst), nicht jedes Mal für alle. Inserate, die du nicht
  gemerkt oder angeklickt hast, werden nach 7 Tagen gelöscht.
- **Sparsam abfragen:** Pro Suche und Vinted-Erneuerung meist nur 2 Abrufe (kurz vor der
  erwarteten Erneuerung und 8 s danach), Inseratsseiten nur, wenn im Tempo Luft ist.
- **Wenn Vinted bremst** (HTTP 403/429), pausiert das Radar komplett (1 Minute, bei Wiederholung
  länger, bis 10 Minuten; eine Wartezeit-Angabe von Vinted wird beachtet) und **senkt das Tempo**
  um 40 %. Danach steigt es langsam wieder (+2 Anfragen/Min. pro Minute), eine Stunde lang aber
  höchstens bis 85 % des Tempos, bei dem Vinted gebremst hat. Im Test lag die Grenze bei etwa
  35 Anfragen pro Minute; Standard ist deshalb 30.
  So pendelt es sich knapp unter dem ein, was Vinted gerade duldet.
- **Suche hat Vorrang:** Während eine Suche im Tab „Suche“ läuft, pausieren die Lückenfüller.


Vinted hat keine offizielle API. Das Tool liest die normalen Webseiten aus; ändert Vinted das
Format, muss `vinted_snipe/scraper.py` angepasst werden. Es startet höchstens eine Abfrage pro
Sekunde, höchstens drei gleichzeitig. Zu viele Abfragen oder ein zu kurzes Intervall können dazu führen, dass Vinted
blockiert (HTTP 403/429). Vinteds AGB (Fassung ab 5.10.2026) verbieten externe Software-Tools wie
Bots und Scraping-Programme sowie Data Mining ohne Erlaubnis von Vinted; mögliche Folgen reichen bis
zur Sperrung des Kontos. Deshalb ruft der Markt-Scanner nie mit Login ab, und das alte Radar nur,
wenn du den Login ausdrücklich einschaltest. Die Nutzung erfolgt auf eigene Verantwortung.

## Tests

```bash
python3 -m unittest discover -s tests
```
