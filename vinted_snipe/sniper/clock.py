"""Zeitmessung des Snipers: wann Vinted eine Suche erneuert und wie alt ein Inserat ist.

**Erneuerung (PhaseClock).** Vinteds öffentliche Suchseite liefert für jede Suchadresse etwa zwei
Minuten lang dieselben Ergebnisse (Zwischenspeicher), danach neue. Wer zu früh abfragt, bekommt
Altes; wer zu spät abfragt, verliert Zeit. Die Uhr lernt je Suche den Zeitpunkt der Erneuerung
und fragt kurz danach ab:

* Jede Antwort bekommt einen Fingerabdruck (IDs und Preise; Likes liefert Vinted live, die zählen nicht). Ein noch nie gesehener
  Fingerabdruck heißt: erneuert – irgendwo zwischen der letzten und dieser Abfrage.
* Das ergibt ein Zeitfenster für die Erneuerung. Es wird mit dem Fenster aus der letzten Runde
  (eine Periode weiter) geschnitten und durch Abfragen in der Mitte halbiert, bis es nur noch
  wenige Sekunden breit ist. Danach reicht meist eine Abfrage pro Runde, knapp nach dem Fenster.
* Liefert ein anderer Server kurz eine ältere Fassung (kommt vor), wird sie erkannt und ignoriert.

**Alter eines Inserats (IdClock).** Vinted vergibt Inserats-IDs fortlaufend, im Mittel 150–200 pro
Sekunde. Aus der neuesten gesehenen ID und dem Tempo lässt sich schätzen, wann ein Inserat
hochgeladen wurde – und damit, wie schnell der Sniper es gemeldet hat.
"""

from __future__ import annotations

import re
import statistics
import time
from collections import OrderedDict, deque

DEFAULT_PERIOD = 122.0
MIN_PERIOD, MAX_PERIOD = 90.0, 180.0


class PhaseClock:
    AFTER = 0.5          # so viele Sekunden nach dem Ende des Fensters abfragen
    EARLY = 2.5          # Kontrollabfrage so viele Sekunden vor dem Fenster
    NARROW = 3.0         # Fenster so schmal: eingerastet, eine Abfrage pro Runde reicht
    DRIFT = 0.25         # Unsicherheit je Runde (Periode nicht exakt bekannt)
    MAX_WIDTH = 40.0     # breiter wird das Fenster nicht (ruhige Suchen)
    RETRIES = (3.0, 8.0)  # nach dem Fenster nichts Neues: so viele Sekunden später noch einmal
    LEARN = 30.0         # Takt unbekannt: in diesem Abstand abfragen
    CHECK_EVERY = 3      # jede dritte Runde prüfen, ob die Erneuerung früher kommt als gedacht

    def __init__(self, period: float = DEFAULT_PERIOD):
        self.period = period
        self.base: tuple[float, float] | None = None     # Fenster der zuletzt gesehenen Erneuerung
        self.target: tuple[float, float] | None = None   # Fenster der Erneuerung, auf die wir warten
        self.misses = 0                  # Abfragen nach dem Fenster ohne Erneuerung
        self.last_poll: float | None = None
        self._fps: OrderedDict[str, float] = OrderedDict()
        self._mid: float | None = None   # Mitte des letzten schmalen Fensters (für die Periode)
        self._checked = False            # Kontrollabfrage für das aktuelle Fenster schon gemacht
        self._since_check = 0
        self._check_again = False
        self.changes = 0                 # gesehene Erneuerungen
        self.cycles = 0                  # abgeschlossene Runden (gesehen oder aufgegeben)
        self.stale = 0                   # ältere Fassung bekommen
        self.polls = 0
        self.hold_until = 0.0            # nach einer veralteten Antwort kurz warten (nicht sofort wieder)
        self._stale_run = 0

    # ---------- Zustand ----------
    @property
    def locked(self) -> bool:
        return self.base is not None and self.base[1] - self.base[0] <= self.NARROW

    @property
    def width(self) -> float | None:
        return None if self.base is None else round(self.base[1] - self.base[0], 1)

    def change_ratio(self) -> float:
        """Anteil der Runden mit sichtbarer Erneuerung (ruhige Suchen: niedrig)."""
        return self.changes / self.cycles if self.cycles >= 4 else 1.0

    def _ensure_target(self, now: float) -> tuple[float, float]:
        if self.target is None:
            lo, hi = self.base
            k = 1
            while hi + k * self.period + self.DRIFT * k + self.AFTER < now - 1:
                k += 1
            d = self.DRIFT * k
            self.target = (lo + k * self.period - d, hi + k * self.period + d)
            self.misses = 0
            self._checked = False
        return self.target

    # ---------- Planung ----------
    def next_poll(self, now: float) -> float:
        """Zeitpunkt der nächsten sinnvollen Abfrage."""
        if self.last_poll is None:
            return now
        if now < self.hold_until:
            return self.hold_until
        if self.base is None:
            return self.last_poll + self.LEARN
        lo, hi = self._ensure_target(now)
        if self.misses:
            return self.last_poll + self.RETRIES[min(self.misses, len(self.RETRIES)) - 1]
        active = self.change_ratio() >= 0.5
        if (active and not self._checked and hi - lo <= self.NARROW + 1.0
                and (self._check_again or self._since_check >= self.CHECK_EVERY)):
            if self.last_poll < lo - self.EARLY - 1.0 and now < lo - 0.5:
                return lo - self.EARLY        # Kontrolle: noch nicht erneuert?
            self._checked = True              # zu spät für die Kontrolle: diese Runde ohne
        mid = (lo + hi) / 2
        if hi - lo > self.NARROW + 1.0 and active and self.last_poll < mid - 0.2:
            return mid                        # Fenster halbieren
        return hi + self.AFTER

    # ---------- Beobachtung ----------
    def observe(self, t: float, fp: str) -> str:
        """Ergebnis einer Abfrage zum Zeitpunkt t. Antwort: 'neu' (erneuert), 'gleich' oder 'alt'
        (ein anderer Server lieferte eine ältere Fassung)."""
        self.polls += 1
        latest = next(reversed(self._fps)) if self._fps else None
        if fp in self._fps and fp != latest:
            # ein anderer Server liefert noch eine ältere Fassung: kurz warten, nach zwei Versuchen
            # mit der nächsten Runde weitermachen (sonst fragt man denselben Rückstand immer wieder ab)
            self.stale += 1
            self._stale_run += 1
            self.last_poll = t
            self.hold_until = t + self.RETRIES[min(self._stale_run, len(self.RETRIES)) - 1]
            if self._stale_run > len(self.RETRIES) and self.base is not None and self.target is not None:
                lo, hi = self.target
                if t > hi:
                    self.target = (lo + self.period, hi + self.period)
                    self.misses = 0
                    self._checked = False
                    self.cycles += 1
                    self._stale_run = 0
            return "alt"
        self._stale_run = 0
        self.hold_until = 0.0
        new = fp not in self._fps
        if new:
            self._fps[fp] = t
            while len(self._fps) > 8:
                self._fps.popitem(last=False)
        prev, self.last_poll = self.last_poll, t
        if prev is None:
            return "neu"
        if self.base is None:                       # Takt wird noch gelernt
            if new:
                self.changes += 1
                self.cycles += 1
                self._set_base(prev, t)
                return "neu"
            return "gleich"
        lo, hi = self._ensure_target(t)
        if t < lo:
            # Abfrage vor dem Fenster (Kontrolle)
            self._checked = True
            self._since_check = 0
            if new:
                # schon erneuert: das Fenster liegt früher als gedacht – rückwärts neu eingrenzen
                self.changes += 1
                self.cycles += 1
                self._set_base(max(prev, t - 4 * self.NARROW), t, learn=False)
                self._check_again = True
                return "neu"
            self._check_again = False
            return "gleich"
        if new:
            self.changes += 1
            self.cycles += 1
            self._since_check += 1
            a, b = max(prev, lo), min(t, hi)
            if a <= b:
                self._set_base(a, b)
            else:
                self._set_base(prev, t)              # Takt verschoben: neu eingrenzen
            return "neu"
        if t <= hi:
            self.target = (t, hi)                    # Erneuerung kommt erst nach t
            self._checked = True                     # zählt auch als Kontrolle der Untergrenze
            self._since_check = 0
            self._check_again = False
            return "gleich"
        self.misses += 1
        if self.misses > len(self.RETRIES) or self.change_ratio() < 0.5:
            # nichts Neues in dieser Runde (ruhige Suche): mit der nächsten Runde weitermachen
            self.cycles += 1
            w = min(self.MAX_WIDTH, hi - lo + 2 * self.DRIFT)
            c = (lo + hi) / 2 + self.period
            self.target = (c - w / 2, c + w / 2)
            self.misses = 0
            self._checked = False
        return "gleich"

    def _set_base(self, lo: float, hi: float, learn: bool = True) -> None:
        self.base = (lo, hi)
        self.target = None
        self.misses = 0
        if learn and hi - lo <= self.NARROW:
            mid = (lo + hi) / 2
            if self._mid is not None:
                k = round((mid - self._mid) / self.period)
                if 1 <= k <= 12:
                    obs = (mid - self._mid) / k
                    if MIN_PERIOD <= obs <= MAX_PERIOD and abs(obs - self.period) < 15:
                        self.period = 0.85 * self.period + 0.15 * obs
            self._mid = mid

    def status(self) -> dict:
        return {"period": round(self.period, 1), "width": self.width, "locked": self.locked,
                "changes": self.changes, "cycles": self.cycles, "polls": self.polls, "stale": self.stale,
                "ratio": round(self.change_ratio(), 2)}


def page_age(text: str | None) -> tuple[float, float] | None:
    """Alter laut Inseratsseite („vor wenigen Sek.“, „vor 3 Min.“) als Spanne in Sekunden."""
    t = (text or "").lower()
    if "sek" in t or "sec" in t:
        return 0.0, 59.0
    m = re.match(r"\D*(\d+)\s*min", t)
    if m:
        k = int(m.group(1))
        return 60.0 * k, 60.0 * k + 59.0
    return None


# Vorlauf, bis eigene Abgleiche da sind: im Live-Test lag er im Median bei gut 1 Minute (13 Inseratsseiten).
START_OFFSET = 60.0


class IdClock:
    """Schätzt den Zeitpunkt des Hochladens aus der Inserats-ID.

    Die ID vergibt Vinted schon, wenn jemand mit dem Hochladen beginnt; veröffentlicht wird das Inserat
    erst danach (Fotos, Titel, Preis). Diesen Vorlauf lernt die Uhr aus geprüften Inseratsseiten
    („vor 2 Min.“) und zieht ihn ab – das Alter gilt dann ab dem Veröffentlichen."""

    def __init__(self, rate: float = 170.0):
        self.rate = max(20.0, float(rate or 170.0))
        self.id0: int | None = None      # Bezugspunkt: weitester Stand (ID minus Tempo × Zeit)
        self.t0 = 0.0
        self._samples: list[tuple[float, int]] = []
        self.offset = START_OFFSET       # Vorlauf zwischen ID-Vergabe und Veröffentlichung (gelernt)
        self._cal: deque = deque(maxlen=80)

    def load_cal(self, values) -> None:
        """Gespeicherte Abgleiche nach einem Neustart übernehmen."""
        for v in values or []:
            try:
                self._cal.append(float(v))
            except (TypeError, ValueError):
                continue
        self._update_offset()

    def cal_values(self) -> list[float]:
        return [round(v, 1) for v in self._cal]

    def _update_offset(self) -> None:
        if len(self._cal) >= 5:
            self.offset = max(0.0, min(240.0, statistics.median(self._cal)))

    def calibrate(self, item_id: int, page_text: str | None, now: float | None = None) -> None:
        """Abgleich mit der Altersangabe der Inseratsseite (minutengenau)."""
        span = page_age(page_text)
        raw = self.raw_age(item_id, now)
        if span is None or raw is None or raw > 1800:
            return
        lo, hi = span
        self._cal.append(raw - (lo + hi) / 2)
        self._update_offset()

    def see(self, max_id: int, t: float) -> None:
        """Neueste ID einer Antwort. Der Bezugspunkt ist die am weitesten fortgeschrittene Beobachtung."""
        if not max_id:
            return
        if self.id0 is None or max_id - self.rate * (t - self.t0) > self.id0:
            self.id0, self.t0 = max_id, t
        self._samples.append((t, max_id))
        if len(self._samples) > 400:
            self._samples = self._samples[-300:]
        self._fit()

    def _fit(self) -> None:
        """Tempo nachjustieren: Steigung der oberen Hülle über mindestens 10 Minuten."""
        s = self._samples
        if len(s) < 20 or s[-1][0] - s[0][0] < 600:
            return
        # obere Hülle: je Minute die größte ID
        by_min: dict[int, tuple[float, int]] = {}
        for t, i in s:
            m = int(t // 60)
            if m not in by_min or i > by_min[m][1]:
                by_min[m] = (t, i)
        pts = sorted(by_min.values())
        if len(pts) < 8:
            return
        (ta, ia), (tb, ib) = pts[0], pts[-1]
        if tb - ta > 300 and ib > ia:
            r = (ib - ia) / (tb - ta)
            if 20 < r < 2000:
                self.rate = 0.7 * self.rate + 0.3 * r

    def created(self, item_id: int) -> float | None:
        if self.id0 is None:
            return None
        return self.t0 + (item_id - self.id0) / self.rate

    def raw_age(self, item_id: int, now: float | None = None) -> float | None:
        c = self.created(item_id)
        if c is None:
            return None
        return max(0.0, (now or time.time()) - c)

    def age(self, item_id: int, now: float | None = None) -> float | None:
        """Alter seit dem Veröffentlichen (geschätzt)."""
        a = self.raw_age(item_id, now)
        return None if a is None else max(0.0, a - self.offset)
