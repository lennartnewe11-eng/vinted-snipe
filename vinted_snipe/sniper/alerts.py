"""Alarme aufs Handy: Telegram, Discord, ntfy. Laufen im Hintergrund, damit das Suchen nicht wartet."""

from __future__ import annotations

import html
import json
import queue
import threading
import time
import urllib.error
import urllib.request

CHANNELS = ("telegram", "discord", "ntfy")
TIMEOUT = 10


def _eur(x) -> str:
    if x is None:
        return "–"
    return f"{x:,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".").replace(",00 €", " €")


def summary(hit: dict) -> dict:
    """Die Zeilen eines Alarms, für alle Kanäle gleich."""
    if hit.get("notice"):                                 # Hinweis des Snipers selbst (z. B. Sperre)
        return {"head": hit.get("head") or "Vinted Sniper", "title": "", "lines": [hit["notice"]],
                "url": hit.get("url") or "", "photo": "", "action": "hinweis"}
    e = hit.get("est") or {}
    price = hit.get("price")
    if e.get("action") == "angebot":
        head = f"💬 Angebot {_eur(e.get('offer'))} → +{_eur(e.get('offer_profit'))} Gewinn"
        cut = round(100 * (1 - e["offer"] / price)) if e.get("offer") and price else 0
        todo = f"Angebot machen: {_eur(e.get('offer'))} (Preis {_eur(price)}, −{cut} %) – weniger ist mehr Gewinn"
    else:
        head = f"🔥 +{_eur(e.get('profit'))} Gewinn"
        todo = f"Kaufen bis {_eur(e.get('max_buy'))}"
    lines = [
        f"Preis {_eur(price)} · mit Käuferschutz und Versand {_eur(e.get('buy_total'))}",
        f"Wiederverkauf ~{_eur(e.get('value'))} ({e.get('name') or ''}) · Sicherheit {round(100 * (e.get('conf') or 0))} %",
        todo,
    ]
    if e.get("sell_days"):
        lines.append(f"Verkauft sich meist in {str(e['sell_days']).replace('.', ',')} Tagen · Einstellen für {_eur(e.get('list_price'))}")
    extra = [x for x in (hit.get("size"), hit.get("cond")) if x]
    if extra:
        lines.append(" · ".join(extra))
    if hit.get("age") is not None:
        lines.append(f"Hochgeladen vor ~{_dur(hit['age'])}")
    for f in e.get("flags") or []:
        lines.append(f"⚠ {f}")
    return {"head": head, "title": hit.get("title") or "", "lines": lines, "url": hit.get("url") or "",
            "photo": hit.get("photo") or "", "action": e.get("action")}


def _dur(sec: float) -> str:
    sec = max(0, int(sec))
    if sec < 90:
        return f"{sec} s"
    if sec < 5400:
        return f"{round(sec / 60)} Min."
    return f"{round(sec / 3600, 1)} Std.".replace(".", ",")


class Notifier:
    """Verschickt Alarme an die eingeschalteten Kanäle. ``get_cfg`` liefert die aktuellen Einstellungen
    (``{"telegram": {"on", "token", "chat"}, "discord": {"on", "url"}, "ntfy": {"on", "server", "topic"}}``)."""

    def __init__(self, get_cfg, urlopen=None):
        self.get_cfg = get_cfg
        self.urlopen = urlopen or urllib.request.urlopen
        self._q: queue.Queue = queue.Queue(maxsize=500)
        self.sent = {c: 0 for c in CHANNELS}
        self.errors: dict[str, str] = {}
        self.last_sent: dict[str, float] = {}
        self._thread: threading.Thread | None = None

    # ---------- Warteschlange ----------
    def send(self, hit: dict) -> None:
        if not self.enabled():
            return
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, daemon=True, name="alarme")
            self._thread.start()
        try:
            self._q.put_nowait(hit)
        except queue.Full:
            pass

    def enabled(self) -> list[str]:
        cfg = self.get_cfg() or {}
        return [c for c in CHANNELS if (cfg.get(c) or {}).get("on") and self._configured(c, cfg[c])]

    @staticmethod
    def _configured(ch: str, c: dict) -> bool:
        return bool(c.get("token") and c.get("chat")) if ch == "telegram" else \
            bool(c.get("url")) if ch == "discord" else bool(c.get("topic"))

    def _run(self) -> None:
        while True:
            hit = self._q.get()
            self.deliver(hit)

    def deliver(self, hit: dict, channels: list[str] | None = None) -> dict[str, str | None]:
        cfg = self.get_cfg() or {}
        res: dict[str, str | None] = {}
        for ch in channels or self.enabled():
            try:
                getattr(self, f"_{ch}")(cfg.get(ch) or {}, summary(hit))
                self.sent[ch] += 1
                self.last_sent[ch] = time.time()
                self.errors.pop(ch, None)
                res[ch] = None
            except Exception as e:           # ein Kanal darf die anderen nicht aufhalten
                self.errors[ch] = _why(e)
                res[ch] = self.errors[ch]
        return res

    def test(self, channel: str) -> None:
        """Testnachricht; Fehler als ValueError mit verständlichem Text."""
        if channel not in CHANNELS:
            raise ValueError("Unbekannter Kanal")
        cfg = (self.get_cfg() or {}).get(channel) or {}
        if not self._configured(channel, cfg):
            raise ValueError("Bitte zuerst die Angaben für diesen Kanal eintragen und speichern.")
        hit = {"title": "Testalarm von Vinted Sniper", "price": 20.0, "url": "https://www.vinted.de/",
               "photo": "", "size": "M", "cond": "Sehr gut", "age": 12,
               "est": {"action": "kaufen", "profit": 14.5, "value": 42.0, "buy_total": 26.4, "conf": 0.8,
                       "max_buy": 27.0, "name": "Beispiel", "sell_days": 2.5, "list_price": 49, "flags": []}}
        err = self.deliver(hit, [channel]).get(channel)
        if err:
            raise ValueError(err)

    # ---------- Kanäle ----------
    def _post(self, url: str, data: dict, headers: dict | None = None) -> dict:
        body = json.dumps(data, ensure_ascii=False).encode()
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json", **(headers or {})})
        with self.urlopen(req, timeout=TIMEOUT) as r:
            raw = r.read()
        try:
            return json.loads(raw.decode() or "{}")
        except (ValueError, UnicodeDecodeError):
            return {}

    def _telegram(self, c: dict, m: dict) -> None:
        esc = html.escape
        cap = f"<b>{esc(m['head'])}</b>\n{esc(m['title'])}\n\n" + "\n".join(esc(x) for x in m["lines"])
        markup = {"inline_keyboard": [[{"text": "Auf Vinted öffnen", "url": m["url"]}]]} if m["url"] else None
        base = f"https://api.telegram.org/bot{c['token'].strip()}"
        data = {"chat_id": str(c["chat"]).strip(), "parse_mode": "HTML"}
        if markup:
            data["reply_markup"] = markup
        if m["photo"]:
            try:
                self._post(f"{base}/sendPhoto", {**data, "photo": m["photo"], "caption": cap[:1024]})
                return
            except urllib.error.HTTPError as e:
                if e.code in (401, 403, 404):
                    raise
                # Foto nicht ladbar: als Text schicken
        self._post(f"{base}/sendMessage", {**data, "text": cap[:4000], "disable_web_page_preview": False})

    def _discord(self, c: dict, m: dict) -> None:
        emb = {"title": m["title"][:240] or m["head"], "description": f"**{m['head']}**\n" + "\n".join(m["lines"]),
               "color": 0x2E9E5B if m["action"] != "angebot" else 0x3B7BD6}
        if m["url"]:
            emb["url"] = m["url"]
        if m["photo"]:
            emb["image"] = {"url": m["photo"]}
        self._post(c["url"].strip(), {"username": "Vinted Sniper", "embeds": [emb]})

    def _ntfy(self, c: dict, m: dict) -> None:
        server = (c.get("server") or "https://ntfy.sh").strip().rstrip("/")
        data = {"topic": c["topic"].strip(), "title": f"{m['head']} · {m['title']}"[:250],
                "message": "\n".join(m["lines"]), "tags": ["moneybag"], "priority": 4}
        if m["url"]:
            data["click"] = m["url"]
            data["actions"] = [{"action": "view", "label": "Öffnen", "url": m["url"]}]
        if m["photo"]:
            data["attach"] = m["photo"]
        self._post(server, data)

    # ---------- Telegram einrichten ----------
    def telegram_chat(self, token: str) -> dict:
        """Chat-ID aus der letzten Nachricht an den Bot (vorher dem Bot „/start“ schreiben)."""
        if not token.strip():
            raise ValueError("Bitte zuerst den Bot-Token eintragen.")
        req = urllib.request.Request(f"https://api.telegram.org/bot{token.strip()}/getUpdates")
        try:
            with self.urlopen(req, timeout=TIMEOUT) as r:
                data = json.loads(r.read().decode() or "{}")
        except Exception as e:
            raise ValueError(_why(e)) from e
        for upd in reversed(data.get("result") or []):
            msg = upd.get("message") or upd.get("channel_post") or {}
            chat = msg.get("chat") or {}
            if chat.get("id") is not None:
                name = chat.get("title") or " ".join(x for x in (chat.get("first_name"), chat.get("last_name")) if x)
                return {"chat": str(chat["id"]), "name": name or chat.get("username") or ""}
        raise ValueError("Keine Nachricht gefunden: Schreib deinem Bot in Telegram „/start“ und versuch es dann erneut.")

    def status(self) -> dict:
        return {"sent": dict(self.sent), "errors": dict(self.errors), "on": self.enabled(),
                "last": {k: round(v) for k, v in self.last_sent.items()}}


def _why(e: Exception) -> str:
    if isinstance(e, urllib.error.HTTPError):
        detail = ""
        try:
            detail = json.loads(e.read().decode() or "{}").get("description") or ""
        except Exception:
            pass
        if e.code in (401, 404):
            return f"Abgelehnt (HTTP {e.code}): Token, Webhook oder Thema prüfen. {detail}".strip()
        if e.code == 400 and "chat not found" in detail.lower():
            return "Chat nicht gefunden: Chat-ID prüfen und dem Bot zuerst „/start“ schreiben."
        return f"HTTP {e.code} {detail}".strip()
    if isinstance(e, urllib.error.URLError):
        return f"Nicht erreichbar: {e.reason}"
    return f"{type(e).__name__}: {e}"
