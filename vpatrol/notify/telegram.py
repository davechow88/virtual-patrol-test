"""Telegram channel (Bot API). Token and chat ids come from the environment only."""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path

import httpx

log = logging.getLogger("notify")
API = "https://api.telegram.org"
TEXT_MAX = 4000     # Telegram rejects messages over 4096
# httpx logs every request URL at INFO, and Telegram's URL contains the bot token
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
CAPTION_MAX = 1000  # Telegram allows 1024


def parse_chats(raw: str) -> list[str]:
    out = []
    for part in re.split(r"[,\s]+", raw.strip()):
        if not part:
            continue
        if re.fullmatch(r"-?\d{1,20}", part):
            if part not in out:  # a person listed twice must not get every alert twice
                out.append(part)
        else:
            log.warning("ignoring invalid Telegram chat id %r (expected a number such as 123456789)", part[:12])
    return out


class TelegramChannel:
    name = "telegram"

    def __init__(self, token: str, chats: list[str], client: httpx.Client | None = None):
        self._token = token
        self.chats = chats
        self.recipients = len(chats)
        self._http = client or httpx.Client(timeout=15)

    @classmethod
    def from_env(cls) -> TelegramChannel | None:
        token = os.environ.get("VP_TELEGRAM_TOKEN", "").strip()
        chats = parse_chats(os.environ.get("VP_TELEGRAM_CHATS", ""))
        if not token or not chats:
            return None
        return cls(token, chats)

    def _redact(self, s: str) -> str:
        return s.replace(self._token, "***")

    def _post(self, method: str, chat: str, data: dict[str, str], photo: Path | None) -> str | None:
        """Returns an error text or None. Never raises, and never puts the token in the text."""
        try:
            url = f"{API}/bot{self._token}/{method}"
            if photo is not None:
                with photo.open("rb") as f:
                    r = self._http.post(url, data={"chat_id": chat, **data},
                                        files={"photo": (photo.name, f, "image/jpeg")})
            else:
                r = self._http.post(url, data={"chat_id": chat, **data})
            if r.status_code == 200:
                return None
            try:
                why = str(r.json().get("description", ""))
            except Exception:
                why = ""
            return self._redact(f"Telegram refused ({r.status_code}): {why}")[:200]
        except Exception as e:
            return self._redact(f"{type(e).__name__}: {e}")[:200]  # redact first, then cut

    def send(self, text: str, photo: Path | None = None) -> tuple[int, str | None]:
        reached, errors = 0, []
        text = text[:TEXT_MAX]
        for chat in self.chats:
            err = None
            if photo is not None:
                err = self._post("sendPhoto", chat, {"caption": text[:CAPTION_MAX]}, photo)
                if err is not None and self._post("sendMessage", chat, {"text": text}, None) is None:
                    err = None  # photo failed but the text alert got through
            else:
                err = self._post("sendMessage", chat, {"text": text}, None)
            if err is None:
                reached += 1
            else:
                errors.append(err)
        return reached, (errors[0] if errors else None)
