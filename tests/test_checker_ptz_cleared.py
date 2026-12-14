"""Checker: attacks / edge cases tried against real ONVIF PTZ that ARE handled (these pass). No external network."""
import http.server
import json
import threading
import time

import httpx
import pytest

from vpatrol.contracts import CameraCfg, CheckpointCfg, load_site
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.ptz.base import NullPtz, PtzError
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


def transport(seen, ptz="{base}/ptz", media="{base}/media", goto_reply=OK, status=200):
    def h(req):
        body = req.content.decode()
        seen.append((str(req.url), body))
        base = f"{req.url.scheme}://{req.url.host}"
        if "GetCapabilities" in body:
            return httpx.Response(200, text=CAPS.format(ptz=ptz.format(base=base), media=media.format(base=base)))
        if "GetProfiles" in body:
            return httpx.Response(200, text=PROFILES)
        return httpx.Response(status, text=goto_reply)
    return httpx.MockTransport(h)


def env(url="http://10.1.1.5/onvif", **kw):
    e = {"VP_REAL_PTZ_OK": "yes", "VP_CAM4_ONVIF_URL": url, "VP_CAM4_ONVIF_USER": "admin",
         "VP_CAM4_ONVIF_PASSWORD": PW}
    e.update(kw)
    return e


@pytest.mark.parametrize("url", [
    "http://[::ffff:8.8.8.8]/", "http://[64:ff9b::808:808]/", "http://10.0.0.1.evil.com/", "http://localhost.evil.com/",
    "http://cam.local.evil.com/", "http://ptz.local./", "http://0177.0.0.1/", "http://100.64.0.1/",
    "http://[fe80::1%25eth0]/", "http://[::]/", "http://0.0.0.0/", "http://10.0.0.1@evil.com/",
    "http://10.0.0.1\\@8.8.8.8/", "http://10.0.0.1/\nx", "javascript://10.0.0.1/", "http://10.0.0.1:99999/"])
def test_refused_addresses(url):
    assert safe_local_url(url) is not None


@pytest.mark.parametrize("url", ["http://[::1]:8080/", "http://[fd00::5]/onvif", "http://CAM-4/onvif"])
def test_accepted_local_addresses(url):
    assert safe_local_url(url) is None


@pytest.mark.parametrize("xaddr", ["http://10.1.1.5@8.8.8.8/ptz", "http://10.1.1.5\\@8.8.8.8/ptz",
                                   "http://10.1.1.5./ptz", "http://evil#@10.1.1.5/ptz", "ftp://10.1.1.5/ptz",
                                   "http://8.8.8.8/ptz", "http://10.1.1.6/ptz"])
def test_xaddr_to_another_host_is_refused_and_goto_never_sent(xaddr, site):
    seen = []
    p = OnvifPtz.from_env(site, ["cam4"], env(), transport=transport(seen, ptz=xaddr))
    with pytest.raises(PtzError):
        p.goto("cam4", "left")
    assert not any("GotoPreset" in b for _, b in seen)
    assert all("10.1.1.5/" in u for u, _ in seen)


def test_xaddr_host_case_insensitive_same_host_is_followed(site):
    seen = []
    p = OnvifPtz.from_env(site, ["cam4"], env("http://cam-4/onvif"),
                          transport=transport(seen, ptz="http://CAM-4/ptz", media="http://Cam-4/media"))
    p.goto("cam4", "left")
    assert any("GotoPreset" in b for _, b in seen)


def test_only_gotopreset_and_read_only_calls_are_ever_sent(site):
    seen = []
    p = OnvifPtz.from_env(site, ["cam4"], env(), transport=transport(seen))
    for pre in ("left", "centre", "right"):
        p.cams["cam4"].last_move = 0
        p.goto("cam4", pre)
    ops = [b.split("<s:Body>")[1].split()[0].lstrip("<") for _, b in seen]
    assert set(ops) <= {"GetCapabilities", "GetProfiles", "GotoPreset"}
    for bad in ("SetPreset", "RemovePreset", "ContinuousMove", "AbsoluteMove", "RelativeMove", "Set"):
        assert not any(f"<{bad}" in b for _, b in seen)


def test_user_name_is_xml_escaped_and_password_never_sent(site):
    seen = []
    p = OnvifPtz.from_env(site, ["cam4"], env(VP_CAM4_ONVIF_USER="a</Username><Password>x</Password><Username>"),
                          transport=transport(seen))
    p.goto("cam4", "left")
    for _, b in seen:
        assert PW not in b and b.count("<Username>") == 1 and "&lt;/Username&gt;" in b


@pytest.mark.parametrize("prof", ["a</ProfileToken><x>", "p r", "x" * 65, "a&b"])
def test_profile_injection_refused(prof, site):
    assert OnvifPtz.from_env(site, ["cam4"], env(VP_CAM4_ONVIF_PROFILE=prof), transport=transport([])) is None


@pytest.mark.parametrize("tok", ["1</PresetToken><x>", "1 2", "", "a&b", "x" * 65])
def test_preset_token_injection_refused_by_config(tok):
    with pytest.raises(ValueError):
        CameraCfg(id="c", name="c", ptz_presets={"a": [0, 0, 1, 1]}, ptz_tokens={"a": tok})


def test_profile_token_from_camera_must_be_plain(site):
    seen = []
    evil = PROFILES.replace('token="prof_ptz"', 'token="x&lt;/ProfileToken&gt;"')

    def h(req):
        body = req.content.decode()
        seen.append(body)
        if "GetCapabilities" in body:
            return httpx.Response(200, text=CAPS.format(ptz="http://10.1.1.5/ptz", media="http://10.1.1.5/media"))
        return httpx.Response(200, text=evil if "GetProfiles" in body else OK)
    p = OnvifPtz.from_env(site, ["cam4"], env(), transport=httpx.MockTransport(h))
    with pytest.raises(PtzError, match="no PTZ profile"):
        p.goto("cam4", "left")
    assert not any("GotoPreset" in b for b in seen)


def test_fault_nested_in_normal_reply_is_a_failure(site):
    nested = ('<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body><r><deep><s:Fault/></deep></r>'
              '</s:Body></s:Envelope>')
    p = OnvifPtz.from_env(site, ["cam4"], env(), transport=transport([], goto_reply=nested))
    with pytest.raises(PtzError, match="refused"):
        p.goto("cam4", "left")
    assert p.cams["cam4"].ok is False and p.cams["cam4"].ptz_url is None


@pytest.mark.parametrize("raw", [b'<!DOCTYPE a SYSTEM "http://8.8.8.8/x"><a/>', b"<a/><!ENTITY x 'y'>",
                                 b"<?xml version='1.0'?>" + b" " * 5000 + b"<!DOCTYPE a [<!ENTITY x 'y'>]><a>&x;</a>",
                                 b"<a>" * 100000])
def test_unsafe_or_huge_xml_refused(raw):
    with pytest.raises(PtzError):
        _parse(raw)


def test_oversize_reply_refused(site):
    big = "<a>" + "x" * 1_100_000 + "</a>"
    p = OnvifPtz.from_env(site, ["cam4"], env(), transport=transport([], goto_reply=big))
    with pytest.raises(PtzError, match="too large"):
        p.goto("cam4", "left")


def test_proxy_env_is_ignored_over_real_http(site, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")
    got = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            base = f"http://127.0.0.1:{self.server.server_port}"
            out = (CAPS.format(ptz=base + "/ptz", media=base + "/media") if "GetCapabilities" in body
                   else PROFILES if "GetProfiles" in body else OK)
            got.append("GotoPreset" in body)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(out.encode())

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        p = OnvifPtz.from_env(site, ["cam4"], env(f"http://127.0.0.1:{srv.server_port}/onvif"))
        p.goto("cam4", "left")
    finally:
        srv.shutdown()
    assert got[-1] is True


def test_errors_and_status_never_hold_password_or_address(site, caplog):
    def h(req):
        raise httpx.ConnectError(f"boom {PW} 10.1.1.5")
    p = OnvifPtz.from_env(site, ["cam4"], env(), transport=httpx.MockTransport(h))
    with pytest.raises(PtzError) as ei:
        p.goto("cam4", "left")
    s = str(ei.value) + json.dumps(p.status()) + caplog.text
    assert PW not in s and "10.1.1.5" not in s and "admin" not in s


def test_from_env_off_cases(site):
    assert OnvifPtz.from_env(site, ["cam4"], env(VP_REAL_PTZ_OK="YES "), transport=transport([])) is not None
    for v in ("", "1", "true", "y"):
        assert OnvifPtz.from_env(site, ["cam4"], env(VP_REAL_PTZ_OK=v)) is None
    # cam1 is real and has a URL but no ptz_tokens: not controlled
    e = env(VP_CAM1_ONVIF_URL="http://10.1.1.7/onvif")
    p = OnvifPtz.from_env(site, ["cam4", "cam1"], e, transport=transport([]))
    assert p.controls("cam4") and not p.controls("cam1")


def test_rate_limit_spaces_moves(site, monkeypatch):
    import vpatrol.ptz.onvif as o
    monkeypatch.setattr(o, "MIN_GAP_S", 0.3)
    p = OnvifPtz.from_env(site, ["cam4"], env(), transport=transport([]))
    t0 = time.monotonic()
    p.goto("cam4", "left")
    p.goto("cam4", "right")
    assert time.monotonic() - t0 >= 0.3


# ---- engine -----------------------------------------------------------------------------------------------
class Det:
    def state(self, cam):
        from vpatrol.contracts import CameraState
        return CameraState(camera=cam, online=True, last_frame_at=time.time(), detections=[])

    def frame(self, cam):
        import numpy as np
        return np.zeros((432, 768, 3), np.uint8)


def mk(site, tmp_path, ptz, monkeypatch):
    monkeypatch.setenv("VP_PTZ_SETTLE_S", "1")
    st = Store(str(tmp_path / "t.db"))
    return PatrolEngine(site, Det(), st, tmp_path / "snaps", time_scale=0.01, ptz=ptz), st


def test_preset_without_token_fails_closed_without_moving(site, tmp_path, monkeypatch):
    seen = []
    p = OnvifPtz.from_env(site, ["cam4"], env(), transport=transport(seen))
    p.tokens["cam4"].pop("left")
    e, st = mk(site, tmp_path, p, monkeypatch)
    r = e.run_checkpoint(st.start_round("t", "x"), 0,
                         CheckpointCfg(camera="cam4", preset="left", dwell_seconds=1, checks=["camera_online"]))
    assert not r.passed and [x.check for x in r.results] == ["ptz_move"] and seen == []


def test_failed_then_good_move_resolves_alert_and_no_password_in_store(site, tmp_path, monkeypatch):
    state = {"fail": True}
    inner = transport([])

    def h(req):
        if state["fail"]:
            return httpx.Response(500, text=f"<a><s:Fault xmlns:s='x'>{PW}</s:Fault></a>")
        return inner.handle_request(req)
    p = OnvifPtz.from_env(site, ["cam4"], env(), transport=httpx.MockTransport(h))
    e, st = mk(site, tmp_path, p, monkeypatch)
    cp = CheckpointCfg(camera="cam4", preset="left", dwell_seconds=1, checks=["camera_online"])
    rid = st.start_round("t", "x")
    r = e.run_checkpoint(rid, 0, cp)
    e._update_alerts(rid, r)
    assert len(st.alerts("open")) == 1
    state["fail"] = False
    p.cams["cam4"].last_move = 0
    r = e.run_checkpoint(rid, 1, cp)
    e._update_alerts(rid, r)
    assert st.alerts("open") == []
    dump = json.dumps(st.alerts("resolved") if hasattr(st, "alerts") else [], default=str)
    assert PW not in dump


def test_non_ptz_camera_preset_keeps_virtual_crop(site, tmp_path, monkeypatch):
    p = OnvifPtz.from_env(site, ["cam4"], env(), transport=transport([]))
    e, _ = mk(site, tmp_path, p, monkeypatch)
    e2, _ = mk(site, tmp_path / "b", NullPtz(), monkeypatch)
    ref = type("R", (), {"camera": "cam4", "preset": "left"})()
    assert e.refs._view(ref) is None and e2.refs._view(ref) == site.camera("cam4").ptz_presets["left"]
