"""Checker findings for real ONVIF PTZ. Each test FAILS today and shows a problem. No network: MockTransport only."""
import socket
import time

import httpx
import pytest

from vpatrol.contracts import CameraCfg, CheckpointCfg, SiteCfg, TourCfg, load_site
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.ptz.base import PtzError
from vpatrol.ptz.onvif import OnvifPtz, _parse, safe_local_url
from vpatrol.store.db import Store

PW = "Sup3rSecretPw"
CAPS = ('<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body><tt:GetCapabilitiesResponse '
        'xmlns:tt="http://www.onvif.org/ver10/schema"><tt:Capabilities><tt:Media><tt:XAddr>{media}</tt:XAddr>'
        '</tt:Media><tt:PTZ><tt:XAddr>{ptz}</tt:XAddr></tt:PTZ></tt:Capabilities>'
        '</tt:GetCapabilitiesResponse></s:Body></s:Envelope>')
PROFILES = ('<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body><trt:GetProfilesResponse '
            'xmlns:trt="http://www.onvif.org/ver10/media/wsdl" xmlns:tt="http://www.onvif.org/ver10/schema">'
            '<trt:Profiles token="prof_ptz"><tt:PTZConfiguration token="p"/>'
            '</trt:Profiles></trt:GetProfilesResponse></s:Body></s:Envelope>')
OK = '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body><x/></s:Body></s:Envelope>'


@pytest.fixture
def site():
    return load_site("config/site.yaml")


def recording_transport(seen, ptz="{base}/ptz", media="{base}/media"):
    def h(req: httpx.Request) -> httpx.Response:
        seen.append((req.url.scheme, req.url.host, req.content.decode()))
        body = req.content.decode()
        base = f"{req.url.scheme}://{req.url.host}"
        if "GetCapabilities" in body:
            return httpx.Response(200, text=CAPS.format(ptz=ptz.format(base=base), media=media.format(base=base)))
        if "GetProfiles" in body:
            return httpx.Response(200, text=PROFILES)
        return httpx.Response(200, text=OK)
    return httpx.MockTransport(h)


def env(url):
    return {"VP_REAL_PTZ_OK": "yes", "VP_CAM4_ONVIF_URL": url, "VP_CAM4_ONVIF_USER": "admin",
            "VP_CAM4_ONVIF_PASSWORD": PW}


# 1 (high) ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("url", ["http://134744072/onvif", "http://0x08080808/onvif"])
def test_F1_numeric_dotless_ip_forms_of_public_address_are_refused(url, site):
    """'134744072' / '0x08080808' have no dot, so they pass as a 'name without dots', but the OS resolver
    reads them as the public IP 8.8.8.8 (inet_aton forms; resolved locally, no DNS)."""
    host = httpx.URL(url).host
    assert socket.getaddrinfo(host, 80, flags=socket.AI_NUMERICHOST)[0][4][0] == "8.8.8.8"
    assert safe_local_url(url) is not None, "public IP accepted as a local address"


# 2 (high) ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("url", ["http://evil。com/onvif", "http://evil．com/onvif"])
def test_F2_unicode_full_stop_hostname_is_refused(url, site):
    """U+3002 (ideographic full stop) / U+FF0E are not '.', so the dot check passes, but httpx IDNA-normalises
    them to '.', and the request (with the WS-Security digest and user) goes to evil.com."""
    seen = []
    p = OnvifPtz.from_env(site, ["cam4"], env(url), transport=recording_transport(seen))
    if p is not None:
        try:
            p.goto("cam4", "left")
        except PtzError:
            pass
    hosts = {h for _, h, _ in seen}
    assert "evil.com" not in hosts, f"request sent to {hosts}"
    assert safe_local_url(url) is not None


# 3 (medium) -------------------------------------------------------------------------------------------------
def test_F3_xaddr_scheme_downgrade_https_to_http_is_refused(site):
    """Configured https; the camera announces http XAddrs and we follow, sending user + digest in clear."""
    seen = []
    p = OnvifPtz.from_env(site, ["cam4"], env("https://10.1.1.5/onvif/device_service"),
                          transport=recording_transport(seen, ptz="http://10.1.1.5/ptz",
                                                        media="http://10.1.1.5/media"))
    try:
        p.goto("cam4", "left")
    except PtzError:
        pass
    assert [s for s, _, _ in seen] == ["https"] or all(s == "https" for s, _, _ in seen), \
        f"downgraded: {[s for s, _, _ in seen]}"


# 4 (medium) -------------------------------------------------------------------------------------------------
def test_F4_malformed_xaddr_raises_ptz_error_not_valueerror(site):
    """urlsplit raises ValueError on '[' XAddr inside _same_host; goto only handles PtzError, so a ValueError
    escapes (cam.ok is never set)."""
    seen = []
    p = OnvifPtz.from_env(site, ["cam4"], env("http://10.1.1.5/onvif"),
                          transport=recording_transport(seen, ptz="http://[10.1.1.5/ptz"))
    with pytest.raises(PtzError):
        p.goto("cam4", "left")


class _Det:
    def state(self, cam):
        from vpatrol.contracts import CameraState
        return CameraState(camera=cam, online=True, last_frame_at=time.time(), detections=[])

    def frame(self, cam):
        import numpy as np
        return np.zeros((432, 768, 3), np.uint8)


def test_F4b_malformed_xaddr_aborts_whole_round_without_ptz_move_alert(site, tmp_path, monkeypatch):
    """Engine consequence: the round ends with status 'error', no ptz_move alert, later checkpoints unjudged."""
    monkeypatch.setenv("VP_PTZ_SETTLE_S", "1")
    p = OnvifPtz.from_env(site, ["cam4"], env("http://10.1.1.5/onvif"),
                          transport=recording_transport([], ptz="http://[10.1.1.5/ptz"))
    st = Store(str(tmp_path / "t.db"))
    e = PatrolEngine(site, _Det(), st, tmp_path / "snaps", time_scale=0.01, ptz=p)
    tour = TourCfg(id="t", name="t", every_seconds=60, checkpoints=[
        CheckpointCfg(camera="cam4", preset="left", dwell_seconds=1, checks=["camera_online"]),
        CheckpointCfg(camera="cam1", dwell_seconds=1, checks=["camera_online"])])
    try:
        e.run_round(tour)
    except Exception:
        pass
    alerts = st.alerts("open")
    assert any(a.get("check") == "ptz_move" or "ptz_move" in str(a) for a in alerts), \
        "camera could not be moved but no ptz_move alert was raised"


# 5 (medium) -------------------------------------------------------------------------------------------------
def test_F5_entity_declaration_in_utf16_reply_is_refused():
    """The DOCTYPE/ENTITY guard looks for ASCII bytes only; a UTF-16 reply carries an internal ENTITY that expat
    then expands (camera-controlled entity substitution; the 'DOCTYPE/ENTITY refused' promise is bypassed)."""
    x = ('<?xml version="1.0" encoding="utf-16"?><!DOCTYPE a [<!ENTITY x "INJECTED">]><a>&x;</a>').encode("utf-16")
    with pytest.raises(PtzError):
        _parse(x)


# 6 (low) ----------------------------------------------------------------------------------------------------
class _RecPtz:
    def __init__(self):
        self.moves = []

    def controls(self, c):
        return c == "cam4"

    def goto(self, c, p):
        self.moves.append((c, p))

    def status(self):
        return {}


def test_F6_no_preset_checkpoint_on_ptz_camera_judges_unconfirmed_view(site, tmp_path, monkeypatch):
    """A checkpoint without preset on a physically moved camera is judged wherever the last preset left it,
    reported as the camera's whole view and 'passed' with no ptz_move check: a clear for an unconfirmed view."""
    monkeypatch.setenv("VP_PTZ_SETTLE_S", "1")
    st = Store(str(tmp_path / "t.db"))
    p = _RecPtz()
    e = PatrolEngine(site, _Det(), st, tmp_path / "snaps", time_scale=0.01, ptz=p)
    rid = st.start_round("t", "x")
    e.run_checkpoint(rid, 0, CheckpointCfg(camera="cam4", preset="left", dwell_seconds=1, checks=["camera_online"]))
    r = e.run_checkpoint(rid, 1, CheckpointCfg(camera="cam4", dwell_seconds=1, checks=["camera_online"]))
    # camera is still at 'left'; result claims the un-preset view and passes without any view confirmation
    assert not (r.passed and r.preset is None and p.moves == [("cam4", "left")]), \
        "whole-camera checkpoint passed while the camera was physically parked at preset 'left'"


# 7 (low) ----------------------------------------------------------------------------------------------------
def test_F7_two_camera_ids_do_not_share_one_onvif_env_key(site):
    """'cam-4' and 'cam_4' both map to VP_CAM_4_ONVIF_*; one setting silently drives two cameras."""
    base = site.model_dump()
    cams = [c for c in base["cameras"] if c["id"] == "cam4"][0]
    c1, c2 = dict(cams, id="cam-4"), dict(cams, id="cam_4")
    s = SiteCfg.model_validate(dict(base, cameras=[c1, c2], tours=[], references={}))
    p = OnvifPtz.from_env(s, ["cam-4", "cam_4"], {"VP_REAL_PTZ_OK": "yes", "VP_CAM_4_ONVIF_URL": "http://10.1.1.5/x"},
                          transport=recording_transport([]))
    assert not (p and p.controls("cam-4") and p.controls("cam_4")), "both cameras controlled by one setting"


# 8 (low) ----------------------------------------------------------------------------------------------------
def test_F8_numeric_yaml_preset_tokens_accepted():
    """ptz_tokens: { left: 1 } (the README calls them preset *numbers*) makes the whole site.yaml fail to load:
    pydantic v2 does not turn int into str, so the app refuses to start."""
    CameraCfg(id="c", name="c", ptz_presets={"left": [0, 0, 1, 1]}, ptz_tokens={"left": 1})
