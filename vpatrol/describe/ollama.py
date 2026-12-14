"""Describe an alert snapshot with a vision model running on your own machine (Ollama).

The picture goes only to the Ollama service named in VP_OLLAMA_URL. That address is restricted to a local
Docker service name, localhost or host.docker.internal, so a typo or a bad .env cannot send snapshots to
an outside server. Nothing here talks to the internet.
"""
from __future__ import annotations

import base64
import json
import re
import time
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

import httpx

DEFAULT_URL = "http://ollama:11434"
DEFAULT_MODEL = "moondream"
MAX_IMAGE_BYTES = 4_000_000
MAX_TEXT = 400
_HOST = re.compile(r"^([a-z][a-z0-9_-]{0,62}|127\.0\.0\.1|localhost|host\.docker\.internal)$")
MAX_RESPONSE = 1_000_000

PROMPT = (
    "This is a snapshot from a security patrol camera. Alert: {context}\n"
    "In one or two short plain sentences, describe what is visible that matters for this alert "
    "(for example people, vehicles or obstructions, and where). Describe only what you can see. "
    "Do not guess anyone's identity, name, age, ethnicity or intent.")


class DescriberConfigError(ValueError):
    pass


def check_url(url: str) -> str:
    u = urlsplit(url)
    if u.scheme != "http" or u.username or u.password or u.path not in ("", "/") or u.query or u.fragment:
        raise DescriberConfigError("VP_OLLAMA_URL must look like http://ollama:11434")
    try:
        port = u.port
    except ValueError:
        raise DescriberConfigError("VP_OLLAMA_URL has a bad port") from None
    if not u.hostname or not _HOST.match(u.hostname):
        raise DescriberConfigError("VP_OLLAMA_URL must point at a local service (a Docker service name, "
                                   "localhost or host.docker.internal), never an outside server")
    return f"http://{u.hostname}:{port or 11434}"


def clean(text: str) -> str:
    """Plain text only: control characters and invisible/format characters (zero-width, bidi overrides) become
    spaces, because picture text can steer the model and must not be able to reorder or hide what an operator reads."""
    t = " ".join("".join(" " if unicodedata.category(ch) in ("Cc", "Cf", "Cs") else ch for ch in text).split())
    return whole_sentences(t[:MAX_TEXT].rstrip()) if len(t) > MAX_TEXT else t


def whole_sentences(text: str) -> str:
    """If the text was cut off mid-sentence (length limit), keep only the complete sentences."""
    if not text or text[-1] in ".!?":
        return text
    cut = max(text.rfind(". "), text.rfind("! "), text.rfind("? "))
    return text[:cut + 1] if cut >= 20 else text


class OllamaDescriber:
    def __init__(self, url: str = DEFAULT_URL, model: str = DEFAULT_MODEL, timeout_s: float = 120.0):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,80}", model):
            raise DescriberConfigError("VP_OLLAMA_MODEL has odd characters")
        self.url, self.model, self.timeout_s = check_url(url), model, timeout_s

    def describe(self, snapshot: Path, context: str) -> str | None:
        data = snapshot.read_bytes()
        if len(data) > MAX_IMAGE_BYTES:
            raise ValueError("snapshot too large to describe")
        body = {"model": self.model, "prompt": PROMPT.format(context=clean(context)[:200]), "stream": False,
                "images": [base64.b64encode(data).decode()],
                "options": {"temperature": 0, "num_predict": 120}}
        deadline = time.monotonic() + self.timeout_s          # one overall limit, not just per read
        chunks: list[bytes] = []
        size = 0
        with httpx.Client(timeout=self.timeout_s, trust_env=False, follow_redirects=False) as c, \
                c.stream("POST", f"{self.url}/api/generate", json=body) as r:
            r.raise_for_status()
            for chunk in r.iter_bytes():
                size += len(chunk)
                if size > MAX_RESPONSE:
                    raise ValueError("model reply too large")
                if time.monotonic() > deadline:
                    raise TimeoutError("model took too long")
                chunks.append(chunk)
        out = json.loads(b"".join(chunks)).get("response")
        return clean(out) or None if isinstance(out, str) else None
