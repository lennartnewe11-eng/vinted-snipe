"""Datenpaket laden: vom Server (mit Kundenkonto) oder aus einer Datei. Die letzte Fassung wird lokal
gespeichert, damit der Sniper auch ohne Verbindung zum Server sofort startet."""

from __future__ import annotations

import http.cookies
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from ..paket import decode

TIMEOUT = 60
REFRESH = 3 * 3600          # so oft beim Server nach einer neuen Fassung fragen


class PaketError(RuntimeError):
    pass


class PaketQuelle:
    def __init__(self, store, cache_path: Path, urlopen=None):
        self.store = store
        self.cache_path = Path(cache_path)
        self.urlopen = urlopen or urllib.request.urlopen
        self.etag = ""
        self.checked = 0.0
        self.error = ""

    # ---------- lokal ----------
    def cached(self) -> dict | None:
        try:
            pkg = decode(self.cache_path.read_bytes())
        except (OSError, ValueError):
            return None
        self.etag = self.store.get("paket_etag", "") or ""
        return pkg

    def _keep(self, body: bytes, etag: str = "") -> dict:
        pkg = decode(body)                       # prüft das Format, bevor etwas überschrieben wird
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cache_path.with_suffix(".tmp")
        tmp.write_bytes(body)
        tmp.replace(self.cache_path)
        self.etag = etag
        self.store.put("paket_etag", etag)
        return pkg

    def from_bytes(self, body: bytes) -> dict:
        try:
            return self._keep(body, "")
        except (ValueError, UnicodeDecodeError, OSError) as e:
            raise PaketError(f"Das ist kein gültiges Datenpaket: {e}") from e

    def from_file(self, path: str) -> dict:
        try:
            body = Path(path).expanduser().read_bytes()
        except OSError as e:
            raise PaketError(f"Datei nicht lesbar: {e}") from e
        return self.from_bytes(body)

    # ---------- Server ----------
    def due(self, now: float | None = None) -> bool:
        cfg = self.store.settings()["paket"]
        return cfg.get("source") == "server" and bool(cfg.get("server")) and \
            (now or time.time()) - self.checked > REFRESH

    def from_server(self, force: bool = False) -> dict | None:
        """Neue Fassung vom Server, oder None, wenn sie sich nicht geändert hat."""
        cfg = self.store.settings()["paket"]
        base = (cfg.get("server") or "").strip().rstrip("/")
        if not base:
            raise PaketError("Bitte die Adresse des Servers eintragen.")
        if not base.startswith(("http://", "https://")):
            base = "https://" + base
        self.checked = time.time()
        token = cfg.get("token") or ""
        for attempt in range(2):
            try:
                body, etag = self._download(base, token, "" if force else self.etag)
                self.error = ""
                if body is None:
                    return None
                return self._keep(body, etag)
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 0 and cfg.get("name"):
                    token = self._login(base, cfg.get("name") or "", cfg.get("password") or "")
                    self.store.save_settings({"paket": {"token": token}})
                    continue
                self.error = self._why(e)
                raise PaketError(self.error) from e
            except (urllib.error.URLError, OSError, ValueError) as e:
                self.error = f"Server nicht erreichbar: {getattr(e, 'reason', e)}"
                raise PaketError(self.error) from e
        raise PaketError("Anmeldung am Server fehlgeschlagen.")

    def _download(self, base: str, token: str, etag: str) -> tuple[bytes | None, str]:
        req = urllib.request.Request(f"{base}/api/v4/paket", headers={"Accept-Encoding": "gzip"})
        if token:
            req.add_header("Cookie", f"vs_session={token}")
        if etag:
            req.add_header("If-None-Match", f'"{etag}"')
        try:
            with self.urlopen(req, timeout=TIMEOUT) as r:
                body = r.read()
                return body, (r.headers.get("ETag") or "").strip('" ')
        except urllib.error.HTTPError as e:
            if e.code == 304:
                return None, etag
            if e.code == 503:
                msg = ""
                try:
                    msg = json.loads(e.read().decode() or "{}").get("error") or ""
                except Exception:
                    pass
                raise PaketError(msg or "Der Server erstellt das Datenpaket gerade – bitte gleich noch einmal.") from e
            raise

    def _login(self, base: str, name: str, password: str) -> str:
        data = json.dumps({"name": name, "password": password}).encode()
        req = urllib.request.Request(f"{base}/api/v3/login", data=data, method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with self.urlopen(req, timeout=TIMEOUT) as r:
                cookies = r.headers.get_all("Set-Cookie") or []
        except urllib.error.HTTPError as e:
            raise PaketError(self._why(e)) from e
        except (urllib.error.URLError, OSError) as e:
            raise PaketError(f"Server nicht erreichbar: {getattr(e, 'reason', e)}") from e
        for c in cookies:
            jar = http.cookies.SimpleCookie()
            try:
                jar.load(c)
            except http.cookies.CookieError:
                continue
            if "vs_session" in jar and jar["vs_session"].value:
                return jar["vs_session"].value
        raise PaketError("Der Server hat keine Anmeldung zurückgegeben.")

    def login(self, server: str, name: str, password: str) -> None:
        """Zugangsdaten prüfen und speichern (Passwort nur lokal, für die automatische Neuanmeldung)."""
        base = server.strip().rstrip("/")
        if base and not base.startswith(("http://", "https://")):
            base = "https://" + base
        token = self._login(base, name, password) if name else ""
        self.store.save_settings({"paket": {"source": "server", "server": base, "name": name,
                                            "password": password, "token": token}})

    @staticmethod
    def _why(e: urllib.error.HTTPError) -> str:
        detail = ""
        try:
            detail = json.loads(e.read().decode() or "{}").get("error") or ""
        except Exception:
            pass
        if e.code == 401:
            return detail or "Anmeldung abgelehnt: Name oder Passwort prüfen."
        if e.code == 403:
            return detail or "Dieses Konto darf das Datenpaket nicht laden."
        if e.code == 404:
            return "Auf diesem Server gibt es kein Datenpaket (Server-Version zu alt?)."
        return detail or f"Server-Fehler (HTTP {e.code})"
