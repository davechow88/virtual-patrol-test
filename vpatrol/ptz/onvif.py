"""ONVIF PTZ: move a real camera to a saved preset (GotoPreset). Nothing else.

Deliberately small and read-mostly: it never creates, changes or deletes presets, never does continuous
movement, never changes camera settings. Safeguards:
- off unless VP_REAL_PTZ_OK=yes, and only for a camera the bridge really connected (REAL) that also has its
  own VP_<CAM>_ONVIF_URL;
- the camera address must be a local network address (private/loopback IP, a name without dots, or *.local);
  the services the camera announces must be on the same host, so a camera cannot redirect us elsewhere;
- no redirects, no proxy settings, short timeouts, response size cap, XML with DOCTYPE/ENTITY refused;
- the password is only in the Authorization-like SOAP header of the request; errors report the kind of
  failure only (never a URL, user, password or camera text).
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import logging
import os
import re
import secrets
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx

from vpatrol.contracts import SiteCfg
from vpatrol.ptz.base import PtzError

log = logging.getLogger("ptz")
TIMEOUT_S = 8.0
MAX_RESPONSE = 1_000_000
REAL_GRACE_S = 180.0     # a camera missing from the bridge's list for less than this still counts as real
MIN_GAP_S = 2.0          # at most one move per camera every 2 s
_TOKEN = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_NUMBERISH = re.compile(r"(0[xX][0-9a-fA-F]*|[0-9]+)(\.(0[xX][0-9a-fA-F]*|[0-9]+))*\.?")


def _env_key(camera_id: str, suffix: str) -> str:
    return f"VP_{re.sub('[^A-Z0-9]', '_', camera_id.upper())}_ONVIF_{suffix}"


def safe_local_url(url: str) -> str | None:
    """Return a reason the address is refused, or None if it is acceptable."""
    if not url or any(c.isspace() or c in "\"'`$\\" for c in url):
        return "address has spaces or special characters"
    try:
        u = urlsplit(url)
        host = u.hostname or ""
        _ = u.port
    except ValueError:
        return "address is not valid"
    if u.scheme not in ("http", "https"):
        return "address must start with http:// or https://"
    if u.username or u.password:
        return "put the user and password in their own settings, not in the address"
    if not host:
        return "address has no host"
    if not host.isascii():
        return "address must use plain letters and digits"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if _NUMBERISH.fullmatch(host):    # 134744072 or 0x08080808: the system reads these as IP addresses
            return "write the camera's IP address in the usual a.b.c.d form"
        if "." in host and not host.endswith(".local"):
            return "address must be on your local network"
        return None
    if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return "address must be on your local network"
    if not (ip.is_private or ip.is_loopback):
        return "address must be on your local network"
    return None


class _Cam:
    def __init__(self, url: str, user: str, password: str, profile: str | None):
        self.url, self.user, self.password, self.profile = url, user, password, profile
        self.ptz_url: str | None = None
        self.profile_token: str | None = None
        self.lock = threading.Lock()
        self.last_move = 0.0
        self.ok: bool | None = None


def _wsse(user: str, password: str) -> str:
    nonce = secrets.token_bytes(16)
    created = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + password.encode()).digest()).decode()
    esc = (user.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
    sec = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
    return (f'<s:Header><Security xmlns="{sec}" '
            's:mustUnderstand="1"><UsernameToken>'
            f"<Username>{esc}</Username>"
            '<Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">'
            f"{digest}</Password>"
            '<Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary">'
            f"{base64.b64encode(nonce).decode()}</Nonce>"
            '<Created xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">'
            f"{created}</Created></UsernameToken></Security></s:Header>")


def _envelope(user: str, password: str, body: str) -> bytes:
    return ('<?xml version="1.0" encoding="utf-8"?>'
            '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">'
            f"{_wsse(user, password)}<s:Body>{body}</s:Body></s:Envelope>").encode()


def _parse(raw: bytes) -> ET.Element:
    upper = raw.upper()
    if b"\x00" in raw or b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:   # NUL = UTF-16/32, which hides the text
        raise PtzError("camera sent an unsafe reply")
    decl = re.match(rb"\s*<\?xml[^>]*?encoding\s*=\s*[\"']([^\"']+)", raw, re.I)
    if decl and decl.group(1).lower() not in (b"utf-8", b"utf8", b"us-ascii", b"ascii", b"iso-8859-1"):
        raise PtzError("camera sent an unsafe reply")
    try:
        return ET.fromstring(raw)
    except ET.ParseError:
        raise PtzError("camera sent an unreadable reply") from None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


class OnvifPtz:
    def __init__(self, cams: dict[str, _Cam], tokens: dict[str, dict[str, str]],
                 transport: httpx.BaseTransport | None = None,
                 real_now: Callable[[], set[str]] | None = None):
        self.cams, self.tokens = cams, tokens
        self._transport = transport
        self.real_now = real_now   # who is REAL right now: a camera switched back to simulated is never moved
        self._last_real = {c: time.monotonic() for c in cams}

    # ---- setup -------------------------------------------------------------------------------------------
    @classmethod
    def from_env(cls, site: SiteCfg, real_ids: list[str], env: dict[str, str] | None = None,
                 transport: httpx.BaseTransport | None = None,
                 real_now: Callable[[], set[str]] | None = None) -> OnvifPtz | None:
        e = os.environ if env is None else env
        if e.get("VP_REAL_PTZ_OK", "").strip().lower() != "yes":
            if any(e.get(_env_key(c.id, "URL"), "").strip() for c in site.cameras):
                log.warning("ONVIF address set but VP_REAL_PTZ_OK is not 'yes': no real camera will be moved")
            return None
        cams: dict[str, _Cam] = {}
        tokens: dict[str, dict[str, str]] = {}
        keys = [_env_key(c.id, "URL") for c in site.cameras]
        for c in site.cameras:
            url = e.get(_env_key(c.id, "URL"), "").strip()
            if not url:
                continue
            if keys.count(_env_key(c.id, "URL")) > 1:
                log.warning("%s: camera ids share the same ONVIF setting names; refused", c.id)
                continue
            if c.id not in real_ids:
                log.warning("%s: ONVIF address ignored because the camera is not a REAL camera", c.id)
                continue
            if not c.ptz_tokens:
                log.warning("%s: ONVIF address ignored because the camera has no ptz_tokens in site.yaml", c.id)
                continue
            why = safe_local_url(url)
            if why:
                log.warning("%s: ONVIF address refused: %s", c.id, why)
                continue
            user = e.get(_env_key(c.id, "USER"), "")
            pw = e.get(_env_key(c.id, "PASSWORD"), "")
            prof = e.get(_env_key(c.id, "PROFILE"), "").strip() or None
            if prof and not _TOKEN.fullmatch(prof):
                log.warning("%s: ONVIF profile name refused", c.id)
                continue
            cams[c.id] = _Cam(url, user, pw, prof)
            tokens[c.id] = dict(c.ptz_tokens)
        return cls(cams, tokens, transport, real_now) if cams else None

    def controls(self, camera_id: str) -> bool:
        if camera_id not in self.cams:
            return False
        if self.real_now is None or camera_id in self.real_now():
            self._last_real[camera_id] = time.monotonic()
            return True
        # not listed right now: the bridge may just be restarting (it empties its list first) or the file could not
        # be read. A camera that was real a moment ago is still the same physical camera: keep controlling it
        return time.monotonic() - self._last_real[camera_id] < REAL_GRACE_S

    def camera_ids(self) -> set[str]:
        return set(self.cams)

    def status(self) -> dict[str, object]:
        return {"enabled": True,
                "cameras": [{"camera": k, "last_move_ok": c.ok} for k, c in self.cams.items()]}

    # ---- SOAP --------------------------------------------------------------------------------------------
    def _call(self, cam: _Cam, url: str, body: str) -> ET.Element:
        data = _envelope(cam.user, cam.password, body)
        try:
            with httpx.Client(timeout=TIMEOUT_S, trust_env=False, follow_redirects=False,
                              transport=self._transport) as cl:
                with cl.stream("POST", url, content=data,
                               headers={"Content-Type": "application/soap+xml; charset=utf-8"}) as r:
                    chunks, size = [], 0
                    deadline = time.monotonic() + TIMEOUT_S * 2
                    for chunk in r.iter_bytes():
                        size += len(chunk)
                        if size > MAX_RESPONSE or time.monotonic() > deadline:
                            raise PtzError("camera reply too large or too slow")
                        chunks.append(chunk)
                    status = r.status_code
        except PtzError:
            raise
        except Exception as e:  # never include the text: it can hold the address
            raise PtzError(f"could not reach the camera ({type(e).__name__})") from None
        raw = b"".join(chunks)
        if status in (401, 403):
            raise PtzError("camera refused the login")
        root = _parse(raw) if raw else None
        if status >= 300 or root is None:
            if root is not None and any(_local(el.tag) == "Fault" for el in root.iter()):
                raise PtzError("camera refused the request")
            raise PtzError(f"camera answered HTTP {status}")
        if any(_local(el.tag) == "Fault" for el in root.iter()):
            raise PtzError("camera refused the request")
        return root

    def _same_host(self, cam: _Cam, url: str) -> str:
        try:
            a, b = urlsplit(cam.url), urlsplit(url)
            same = ((a.hostname or "").lower() == (b.hostname or "").lower() and a.scheme == b.scheme
                    and bool(b.hostname) and not (b.username or b.password) and b.port in (b.port, None))
        except ValueError:
            same = False
        if not same or any(c.isspace() or c in "\"'`\\" for c in url):
            raise PtzError("camera pointed to another address; refused")
        return url

    def _discover(self, cam: _Cam) -> None:
        root = self._call(cam, cam.url, '<GetCapabilities xmlns="http://www.onvif.org/ver10/device/wsdl">'
                                        "<Category>All</Category></GetCapabilities>")
        ptz = media = None
        for el in root.iter():
            if _local(el.tag) in ("PTZ", "Media"):
                for ch in el:
                    if _local(ch.tag) == "XAddr" and ch.text:
                        if _local(el.tag) == "PTZ":
                            ptz = ch.text.strip()
                        else:
                            media = ch.text.strip()
        if not ptz or not media:
            raise PtzError("camera does not offer PTZ")
        ptz, media = self._same_host(cam, ptz), self._same_host(cam, media)
        token = cam.profile
        if token is None:
            prof = self._call(cam, media, '<GetProfiles xmlns="http://www.onvif.org/ver10/media/wsdl"/>')
            for el in prof.iter():
                if _local(el.tag) == "Profiles" and any(_local(c.tag) == "PTZConfiguration" for c in el):
                    t = el.attrib.get("token", "")
                    if _TOKEN.fullmatch(t):
                        token = t
                        break
        if not token:
            raise PtzError("camera has no PTZ profile")
        cam.ptz_url, cam.profile_token = ptz, token

    # ---- public ------------------------------------------------------------------------------------------
    def goto(self, camera_id: str, preset: str) -> None:
        cam = self.cams.get(camera_id)
        tok = self.tokens.get(camera_id, {}).get(preset)
        if cam is None or not self.controls(camera_id):
            raise PtzError("this camera is not a real camera right now")
        if tok is None or not _TOKEN.fullmatch(tok):
            raise PtzError("no ONVIF preset is configured for this view")
        with cam.lock:
            wait = cam.last_move + MIN_GAP_S - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            try:
                if cam.ptz_url is None:
                    self._discover(cam)
                self._call(cam, cam.ptz_url or "", '<GotoPreset xmlns="http://www.onvif.org/ver20/ptz/wsdl">'
                           f"<ProfileToken>{cam.profile_token}</ProfileToken><PresetToken>{tok}</PresetToken>"
                           "</GotoPreset>")
                cam.ok = True
            except Exception as err:
                cam.ok = False
                cam.ptz_url = None   # re-discover next time (camera may have rebooted or changed address)
                if isinstance(err, PtzError):
                    raise
                raise PtzError(f"unexpected camera reply ({type(err).__name__})") from None
            finally:
                cam.last_move = time.monotonic()
