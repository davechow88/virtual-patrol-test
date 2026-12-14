"""ONVIF PTZ against a fake camera: moves only when everything is switched on, never leaks the password."""
import http.server
import json
import threading

import httpx
import pytest

from vpatrol.contracts import CheckpointCfg, load_site
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.ptz.base import PtzError
from vpatrol.ptz.onvif import OnvifPtz, safe_local_url
from vpatrol.store.db import Store

PW = "Sup3rSecretPw"
CAPS = ('<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body><tt:GetCapabilitiesResponse '
        'xmlns:tt="http://www.onvif.org/ver10/schema"><tt:Capabilities><tt:Media><tt:XAddr>{base}/media</tt:XAddr>'
        '</tt:Media><tt:PTZ><tt:XAddr>{base}/ptz</tt:XAddr></tt:PTZ></tt:Capabilities>'
        '</tt:GetCapabilitiesResponse></s:Body></s:Envelope>')
PROFILES = ('<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body><trt:GetProfilesResponse '
            'xmlns:trt="http://www.onvif.org/ver10/media/wsdl" xmlns:tt="http://www.onvif.org/ver10/schema">'
            '<trt:Profiles token="video_only"/><trt:Profiles token="prof_ptz"><tt:PTZConfiguration token="p"/>'
            '</trt:Profiles></trt:GetProfilesResponse></s:Body></s:Envelope>')
OK = '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body><x/></s:Body></s:Envelope>'
FAULT = ('<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body><s:Fault><s:Reason>'
         'bad {pw}</s:Reason></s:Fault></s:Body></s:Envelope>')


class FakeCam:
    def __init__(self, base="http://10.1.1.5"):
        self.calls: list[tuple[str, str]] = []
        self.base = base
        self.fail = False
        self.caps = CAPS

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        assert PW not in body                       # only the digest is sent, never the password itself
        assert "PasswordDigest" in body
        path = request.url.path
        if self.fail:
            return httpx.Response(500, text=FAULT.format(pw=PW))
        if "GetCapabilities" in body:
            self.calls.append(("caps", path))
            return httpx.Response(200, text=self.caps.format(base=self.base))
        if "GetProfiles" in body:
            self.calls.append(("profiles", path))
            return httpx.Response(200, text=PROFILES)
        if "GotoPreset" in body:
            self.calls.append(("goto", body.split("<PresetToken>")[1].split("<")[0] + "/" +
                               body.split("<ProfileToken>")[1].split("<")[0]))
            return httpx.Response(200, text=OK)
        return httpx.Response(400)


@pytest.fixture
def site():
    return load_site("config/site.yaml")


def make(site, fake, env_extra=None, real=("cam4",)):
    env = {"VP_REAL_PTZ_OK": "yes", "VP_CAM4_ONVIF_URL": "http://10.1.1.5/onvif/device_service",
           "VP_CAM4_ONVIF_USER": "admin", "VP_CAM4_ONVIF_PASSWORD": PW}
    env.update(env_extra or {})
    return OnvifPtz.from_env(site, list(real), env, transport=httpx.MockTransport(fake.handler))


def test_moves_to_the_right_preset_and_profile(site):
    fake = FakeCam()
    p = make(site, fake)
    assert p and p.controls("cam4") and not p.controls("cam1")
    p.goto("cam4", "left")
    assert fake.calls == [("caps", "/onvif/device_service"), ("profiles", "/media"), ("goto", "1/prof_ptz")]


def test_off_without_the_flag_or_when_camera_not_real(site):
    f = FakeCam()
    assert make(site, f, {"VP_REAL_PTZ_OK": ""}) is None
    assert make(site, f, {"VP_REAL_PTZ_OK": "true"}) is None
    assert make(site, f, real=()) is None
    assert make(site, f, {"VP_CAM4_ONVIF_URL": ""}) is None
    assert f.calls == []


@pytest.mark.parametrize("url", ["http://8.8.8.8/onvif", "http://example.com/x", "ftp://10.0.0.1/", "http://u:p@10.0.0.1/",
                                 "http://169.254.169.254/", "http://10.0.0.1/a b", "http://10.0.0.1/$x", "file:///etc/passwd"])
def test_refuses_non_local_or_odd_addresses(url, site):
    assert safe_local_url(url)
    assert make(site, FakeCam(), {"VP_CAM4_ONVIF_URL": url}) is None


@pytest.mark.parametrize("url", ["http://192.168.1.10/onvif/device_service", "http://10.0.0.7:8080/", "http://cam-4/onvif",
                                 "https://127.0.0.1:8443/x", "http://ptz.local/o"])
def test_accepts_local_addresses(url):
    assert safe_local_url(url) is None


def test_camera_cannot_send_us_to_another_host(site):
    f = FakeCam(base="http://10.9.9.9")
    p = make(site, f)
    with pytest.raises(PtzError, match="another address"):
        p.goto("cam4", "left")
    assert ("goto" not in [c[0] for c in f.calls])


def test_failures_do_not_leak_the_password_or_address(site):
    f = FakeCam()
    f.fail = True
    p = make(site, f)
    with pytest.raises(PtzError) as ei:
        p.goto("cam4", "left")
    assert PW not in str(ei.value) and "10.1.1.5" not in str(ei.value)


def test_unknown_preset_and_xml_bombs(site):
    f = FakeCam()
    p = make(site, f)
    with pytest.raises(PtzError):
        p.goto("cam4", "nowhere")
    xml = '<?xml version="1.0"?><!DOCTYPE a [<!ENTITY x "y">]><a>&x;</a>'
    bomb = httpx.MockTransport(lambda r: httpx.Response(200, text=xml))
    env = {"VP_REAL_PTZ_OK": "yes", "VP_CAM4_ONVIF_URL": "http://10.1.1.5/x"}
    q = OnvifPtz.from_env(site, ["cam4"], env, transport=bomb)
    with pytest.raises(PtzError, match="unsafe"):
        q.goto("cam4", "left")


def test_redirect_is_not_followed(site):
    seen = []

    def h(r):
        seen.append(str(r.url))
        return httpx.Response(302, headers={"Location": "http://8.8.8.8/"})
    q = OnvifPtz.from_env(site, ["cam4"], {"VP_REAL_PTZ_OK": "yes", "VP_CAM4_ONVIF_URL": "http://10.1.1.5/x"},
                          transport=httpx.MockTransport(h))
    with pytest.raises(PtzError):
        q.goto("cam4", "left")
    assert seen == ["http://10.1.1.5/x"]


def test_token_must_name_a_preset():
    with pytest.raises(ValueError):
        from vpatrol.contracts import CameraCfg
        CameraCfg(id="c", name="c", ptz_tokens={"a": "1"})


# ---- engine ------------------------------------------------------------------------------------------------
class RecordingPtz:
    def __init__(self, fail=False):
        self.moves, self.fail = [], fail

    def controls(self, c):
        return c == "cam4"

    def goto(self, c, p):
        if self.fail:
            raise PtzError("could not reach the camera (ConnectError)")
        self.moves.append((c, p))

    def status(self):
        return {}


class FakeDet:
    def state(self, cam):
        from vpatrol.contracts import CameraState
        return CameraState(camera=cam, online=True, last_frame_at=__import__("time").time(), detections=[])

    def frame(self, cam):
        import numpy as np
        return np.zeros((432, 768, 3), np.uint8)


def engine(site, tmp_path, ptz, monkeypatch):
    monkeypatch.setenv("VP_PTZ_SETTLE_S", "1")
    st = Store(str(tmp_path / "t.db"))
    return PatrolEngine(site, FakeDet(), st, tmp_path / "snaps", time_scale=0.01, ptz=ptz), st


def cp(site):
    return CheckpointCfg(camera="cam4", preset="left", dwell_seconds=1, checks=["camera_online"])


def test_engine_moves_real_camera_and_shows_full_frame(site, tmp_path, monkeypatch):
    p = RecordingPtz()
    e, st = engine(site, tmp_path, p, monkeypatch)
    r = e.run_checkpoint(st.start_round("t", "x"), 0, cp(site))
    assert p.moves == [("cam4", "left")]
    assert r.passed and [x.check for x in r.results] == ["ptz_move", "camera_online"]
    assert e.refs._view(type("R", (), {"camera": "cam4", "preset": "left"})()) is None   # no virtual crop


def test_engine_virtual_preset_unchanged_without_ptz(site, tmp_path, monkeypatch):
    e, st = engine(site, tmp_path, None, monkeypatch)
    r = e.run_checkpoint(st.start_round("t", "x"), 0, cp(site))
    assert [x.check for x in r.results] == ["camera_online"]


def test_engine_failed_move_raises_alert_and_judges_nothing_else(site, tmp_path, monkeypatch):
    e, st = engine(site, tmp_path, RecordingPtz(fail=True), monkeypatch)
    rid = st.start_round("t", "x")
    r = e.run_checkpoint(rid, 0, cp(site))
    assert not r.passed and r.results[0].check == "ptz_move" and len(r.results) == 1
    e._update_alerts(rid, r)
    open_alerts = st.alerts("open")
    assert len(open_alerts) == 1 and "ptz_move" in json.dumps(open_alerts)


# ---- real HTTP, same flow ----------------------------------------------------------------------------------
def test_over_real_http(site):
    got = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            base = f"http://127.0.0.1:{self.server.server_port}"
            out = CAPS.format(base=base) if "GetCapabilities" in body else PROFILES if "GetProfiles" in body else OK
            got.append(json.dumps(["GotoPreset" in body, PW in body]))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(out.encode())

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        p = OnvifPtz.from_env(site, ["cam4"], {"VP_REAL_PTZ_OK": "yes", "VP_CAM4_ONVIF_USER": "a",
                                               "VP_CAM4_ONVIF_PASSWORD": PW,
                                               "VP_CAM4_ONVIF_URL": f"http://127.0.0.1:{srv.server_port}/onvif"})
        p.goto("cam4", "right")
    finally:
        srv.shutdown()
    assert got[-1] == "[true, false]" and len(got) == 3
