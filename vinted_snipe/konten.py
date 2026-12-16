"""Nutzerkonten für den Server-Betrieb: Anmeldung mit Passwort, Rollen „admin“ und „kunde“.

Gespeichert in ``konten.db`` neben den übrigen Daten. Passwörter werden nie im Klartext abgelegt
(PBKDF2-SHA256 mit Salz), Sitzungen nur als Hash ihres Schlüssels. Gibt es noch kein Konto, läuft
das Programm wie bisher ohne Anmeldung – aber nur auf diesem Rechner (siehe ``server.serve``).
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path

ROLES = ("admin", "kunde")
ITERATIONS = 200_000
SESSION_DAYS = 30
MIN_PASSWORD = 8
NAME_RE = re.compile(r"^[A-Za-z0-9._@-]{2,40}$")
DEFAULT_MAX_NICHES = 3
# Schutz gegen Durchprobieren: nach 5 Fehlversuchen von einer Adresse 1 Minute Sperre, danach länger
FAIL_LIMIT = 5
LOCK_SECONDS = 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    name        TEXT PRIMARY KEY COLLATE NOCASE,
    pw_hash     TEXT NOT NULL,
    salt        TEXT NOT NULL,
    role        TEXT NOT NULL,
    created     REAL,
    last_login  REAL,
    max_niches  INTEGER
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash  TEXT PRIMARY KEY,
    name        TEXT NOT NULL COLLATE NOCASE,
    created     REAL,
    last_seen   REAL,
    expires     REAL
);
"""


def konten_path(main_db) -> Path:
    p = Path(main_db)
    return p.with_name("konten.db") if str(main_db) != ":memory:" else Path(":memory:")


def _hash(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), ITERATIONS).hex()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class Konten:
    def __init__(self, path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=10)
        self._db.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self._fails: dict[str, list[float]] = {}     # Adresse → Zeitpunkte der Fehlversuche
        self._seen_write: dict[str, float] = {}

    # ---------- Konten ----------
    def count(self, role: str | None = None) -> int:
        with self.lock:
            if role:
                return self._db.execute("SELECT COUNT(*) FROM users WHERE role=?", (role,)).fetchone()[0]
            return self._db.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    def get(self, name: str) -> dict | None:
        with self.lock:
            r = self._db.execute("SELECT * FROM users WHERE name=?", (name,)).fetchone()
        return self._public(r) if r else None

    @staticmethod
    def _public(r) -> dict:
        role = r["role"]
        mx = r["max_niches"]
        return {"name": r["name"], "role": role, "created": r["created"], "last_login": r["last_login"],
                "max_niches": None if role == "admin" else (DEFAULT_MAX_NICHES if mx is None else mx)}

    def list(self) -> list[dict]:
        with self.lock:
            rows = self._db.execute("SELECT * FROM users ORDER BY role, name").fetchall()
        return [self._public(r) for r in rows]

    def add(self, name: str, password: str, role: str = "kunde", max_niches: int | None = None) -> dict:
        name = (name or "").strip()
        if not NAME_RE.match(name):
            raise ValueError("Name: 2–40 Zeichen, nur Buchstaben, Ziffern und . _ @ -")
        if role not in ROLES:
            raise ValueError("Rolle muss „admin“ oder „kunde“ sein")
        self._check_pw(password)
        if max_niches is not None:
            max_niches = max(0, min(int(max_niches), 500))
        salt = secrets.token_hex(16)
        with self.lock:
            if self._db.execute("SELECT 1 FROM users WHERE name=?", (name,)).fetchone():
                raise ValueError(f"Es gibt schon ein Konto „{name}“")
            self._db.execute("INSERT INTO users VALUES (?,?,?,?,?,?,?)",
                             (name, _hash(password, salt), salt, role, time.time(), None, max_niches))
        return self.get(name)

    def update(self, name: str, role: str | None = None, max_niches: int | None = None) -> dict:
        u = self.get(name)
        if not u:
            raise ValueError("Konto nicht gefunden")
        if role is not None:
            if role not in ROLES:
                raise ValueError("Rolle muss „admin“ oder „kunde“ sein")
            if u["role"] == "admin" and role != "admin" and self.count("admin") <= 1:
                raise ValueError("Das letzte Admin-Konto kann nicht herabgestuft werden")
            with self.lock:
                self._db.execute("UPDATE users SET role=? WHERE name=?", (role, name))
        if max_niches is not None:
            with self.lock:
                self._db.execute("UPDATE users SET max_niches=? WHERE name=?",
                                 (max(0, min(int(max_niches), 500)), name))
        return self.get(name)

    def delete(self, name: str) -> None:
        u = self.get(name)
        if not u:
            raise ValueError("Konto nicht gefunden")
        if u["role"] == "admin" and self.count("admin") <= 1:
            raise ValueError("Das letzte Admin-Konto kann nicht gelöscht werden")
        with self.lock:
            self._db.execute("DELETE FROM users WHERE name=?", (name,))
            self._db.execute("DELETE FROM sessions WHERE name=?", (name,))

    @staticmethod
    def _check_pw(password: str) -> None:
        if not isinstance(password, str) or len(password) < MIN_PASSWORD:
            raise ValueError(f"Passwort: mindestens {MIN_PASSWORD} Zeichen")
        if len(password) > 200:
            raise ValueError("Passwort zu lang")

    def set_password(self, name: str, password: str) -> None:
        if not self.get(name):
            raise ValueError("Konto nicht gefunden")
        self._check_pw(password)
        salt = secrets.token_hex(16)
        with self.lock:
            self._db.execute("UPDATE users SET pw_hash=?, salt=? WHERE name=?", (_hash(password, salt), salt, name))
            self._db.execute("DELETE FROM sessions WHERE name=?", (name,))   # überall abmelden

    def verify(self, name: str, password: str) -> dict | None:
        with self.lock:
            r = self._db.execute("SELECT * FROM users WHERE name=?", ((name or "").strip(),)).fetchone()
        if not r:
            _hash(password or "", "00" * 16)          # gleiche Rechenzeit, ob es den Namen gibt oder nicht
            return None
        if not hmac.compare_digest(_hash(password or "", r["salt"]), r["pw_hash"]):
            return None
        return self._public(r)

    # ---------- Anmeldung ----------
    def locked_for(self, addr: str, now: float | None = None) -> int:
        """Sekunden, die diese Adresse noch gesperrt ist (0 = frei)."""
        now = now or time.time()
        fails = [t for t in self._fails.get(addr, []) if now - t < 3600]
        self._fails[addr] = fails
        if len(fails) < FAIL_LIMIT:
            return 0
        # jede weitere Fünferserie verdoppelt die Sperre, höchstens 1 Stunde
        wait = min(3600, LOCK_SECONDS * 2 ** (len(fails) // FAIL_LIMIT - 1))
        return max(0, round(fails[-1] + wait - now))

    def login(self, name: str, password: str, addr: str = "") -> tuple[str, dict]:
        """Prüft Name und Passwort. Gibt (Sitzungsschlüssel, Konto) zurück oder wirft ValueError."""
        now = time.time()
        wait = self.locked_for(addr, now)
        if wait:
            raise PermissionError(f"Zu viele Fehlversuche – bitte in {wait} Sekunden erneut versuchen.")
        u = self.verify(name, password)
        if not u:
            self._fails.setdefault(addr, []).append(now)
            raise ValueError("Name oder Passwort falsch.")
        self._fails.pop(addr, None)
        token = secrets.token_urlsafe(32)
        with self.lock:
            self._db.execute("INSERT INTO sessions VALUES (?,?,?,?,?)",
                             (_token_hash(token), u["name"], now, now, now + SESSION_DAYS * 86400))
            self._db.execute("UPDATE users SET last_login=? WHERE name=?", (now, u["name"]))
            self._db.execute("DELETE FROM sessions WHERE expires < ?", (now,))
        return token, u

    def session(self, token: str | None) -> dict | None:
        """Konto zu einem Sitzungsschlüssel (oder None)."""
        if not token:
            return None
        th = _token_hash(token)
        now = time.time()
        with self.lock:
            r = self._db.execute("SELECT name, expires FROM sessions WHERE token_hash=?", (th,)).fetchone()
        if not r or r["expires"] < now:
            return None
        u = self.get(r["name"])
        if not u:
            return None
        if now - self._seen_write.get(th, 0) > 600:          # nicht bei jeder Anfrage schreiben
            self._seen_write[th] = now
            with self.lock:
                self._db.execute("UPDATE sessions SET last_seen=? WHERE token_hash=?", (now, th))
        return u

    def logout(self, token: str | None) -> None:
        if token:
            with self.lock:
                self._db.execute("DELETE FROM sessions WHERE token_hash=?", (_token_hash(token),))
