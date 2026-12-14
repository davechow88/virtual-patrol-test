"""Checker: attacks on feature #3 (real cameras) that were CLEARED. All pass. No real camera or host is contacted."""
import json
import re
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient
from test_checker_realcam_common import ROOT, SCRIPT, run_bridge

from vpatrol.api.app import create_app
from vpatrol.lab.api import LabContext
from vpatrol.lab.scenarios import ScenarioRunner
from vpatrol.patrol.engine import PatrolEngine
from vpatrol.realcams import real_camera_ids
from vpatrol.store.db import Store

ON = {"VP_REAL_FOOTAGE_OK": "yes"}
GUARD = re.search(r'case "\$url" in (\*\[\[:space:\].*?\]\*)\)', SCRIPT.read_text()).group(1)
# `; & | < >` are allowed since finding 1 (real Dahua addresses contain `&`); the address is always double-quoted
BAD_CHARS = ["\t", "\n", "\r", " ", '"', "'", "`", "$", "\\", "$(id)"]


@pytest.mark.parametrize("shell", [s for s in ("dash", "bash") if shutil.which(s)])
@pytest.mark.parametrize("ch", BAD_CHARS)
def test_guard_pattern_rejects_every_listed_char_in_dash_and_bash(shell, ch):
    """linuxserver/ffmpeg /bin/sh is dash (checked with --network none); bash checked as well."""
    r = subprocess.run([shell, "-c", f'case "$U" in {GUARD}) echo REJ;; *) echo ok;; esac'],
                       env={"U": f"rtsp://h/a{ch}b"}, capture_output=True, text=True)
    assert r.stdout.strip() == "REJ"


@pytest.mark.parametrize("u", ["rtsp://u:p%40x@h:554/s?channel=1#x", "rtsp://h/a*b?[c]"])
def test_guard_allows_percent_query_and_glob_chars_and_they_reach_ffmpeg_verbatim(tmp_path, u):
    out, calls = run_bridge(tmp_path, {**ON, "VP_CAM1_URL": u})
    assert "(REAL camera" in out and f"-i {u} " in calls


@pytest.mark.parametrize("u", ["RTSP://h/s", "rtsp:/h/s", " rtsp://h/s", "-rtsp://h/s", "rtsp://h/s\n-f null"])
def test_bad_scheme_or_option_injection_refused(tmp_path, u):
    out, calls = run_bridge(tmp_path, {**ON, "VP_CAM1_URL": u})
    assert "Not connected" in out and "(REAL" not in out and "-rtsp_transport tcp -timeout" not in calls


def test_command_substitution_in_url_never_runs(tmp_path):
    marker = tmp_path / "pwned"
    for i, u in enumerate((f"rtsp://h/$(touch {marker})", f"rtsp://h/`touch {marker}`")):
        d = tmp_path / str(i)
        d.mkdir()
        out, _ = run_bridge(d, {**ON, "VP_CAM1_URL": u})
        assert "Not connected" in out
    assert not marker.exists()


@pytest.mark.parametrize("flag", ["YES", "true", " yes", "yes ", "1", "y", ""])
def test_flag_must_be_exactly_yes_in_bridge_and_app(tmp_path, flag, site, monkeypatch):
    out, calls = run_bridge(tmp_path, {"VP_REAL_FOOTAGE_OK": flag, "VP_CAM1_URL": "rtsp://a:SecretPw@10.9.9.9/s"})
    assert "NOT connected" in out and "10.9.9.9" not in calls + out and "cam1 -> " not in out
    monkeypatch.setenv("VP_REAL_FOOTAGE_OK", flag)
    monkeypatch.setenv("VP_CAM1_REAL", "1")
    assert real_camera_ids(site) == []


def test_empty_url_means_simulated(tmp_path):
    out, calls = run_bridge(tmp_path, {**ON, "VP_CAM1_URL": "", "VP_CAM2_URL": ""})
    assert "cam1 -> rtsp://mediamtx:8554/cam1 (simulated clip)" in out and "REAL" not in out


def test_echo_lines_never_print_url_or_var_value():
    for msg in re.findall(r'echo "([^"]*)"', SCRIPT.read_text()):
        assert "$url" not in msg and "${url" not in msg


def test_retry_loop_retries_every_5s_and_masks_each_time(tmp_path):
    out, calls = run_bridge(tmp_path, {**ON, "VP_CAM1_URL": "rtsp://a:SecretPw@10.9.9.9/s"}, seconds=7,
                            stub_body='case "$*" in *SecretPw*) '
                                      'echo "Error opening input file rtsp://a:SecretPw@10.9.9.9/s.";; '
                                      '*) sleep 30;; esac; exit 1\n')
    assert out.count("retrying in 5s") >= 2 and "SecretPw" not in out


def test_rtsps_is_masked(tmp_path):
    out, _ = run_bridge(tmp_path, {**ON, "VP_CAM1_URL": "rtsps://a:SecretPw@10.9.9.9/s"},
                        stub_body='for a in "$@"; do case "$a" in *://*@*) '
                                  'echo "Error opening input file $a.";; esac; done\n'
                                  'sleep 30\n')
    assert "SecretPw" not in out and "rtsps://***@10.9.9.9" in out


def _compose_cfg(tmp_path, env_lines, *files):
    envf = tmp_path / "e.env"
    envf.write_text("\n".join(env_lines) + "\n")
    args = ["docker", "compose", "--project-directory", str(ROOT), "--env-file", str(envf)]
    for f in files:
        args += ["-f", str(ROOT / f)]
    r = subprocess.run(args + ["config", "--format", "json"], capture_output=True, text=True, timeout=60,
                       env={"PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(tmp_path)})
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)["services"]


@pytest.mark.skipif(not shutil.which("docker"), reason="docker compose not available")
def test_compose_interpolation_app_gets_only_flags_and_size_unreachable(tmp_path):
    s = _compose_cfg(tmp_path, ["VP_REAL_FOOTAGE_OK=yes", "VP_CAM1_URL=rtsp://a:SecretPw@10.9.9.9/s",
                                "VP_CAM_WIDTH=640", "VP_CAM_HEIGHT=360"], "docker-compose.yml")
    app = s["vpatrol"]["environment"]
    assert "VP_CAM1_REAL" not in app and "VP_REAL_FOOTAGE_OK" not in app      # the app gets no flags at all now
    assert "SecretPw" not in json.dumps(s["vpatrol"]) and "SecretPw" not in json.dumps(s["frigate"])
    cam = s["cameras"]["environment"]
    assert "VP_CAM_WIDTH" not in cam and "VP_CAM_HEIGHT" not in cam and "env_file" not in s["cameras"]
    assert "fakecam-mtx" not in s and "fakecam-pub" not in s     # test compose is not picked up by default


@pytest.mark.skipif(not shutil.which("docker"), reason="docker compose not available")
def test_lab_compose_cameras_get_no_urls(tmp_path):
    s = _compose_cfg(tmp_path, ["VP_LAB_TOKEN=" + "t" * 24, "VP_REAL_FOOTAGE_OK=yes",
                                "VP_CAM1_URL=rtsp://a:SecretPw@10.9.9.9/s"], "docker-compose.lab.yml")
    assert "SecretPw" not in json.dumps(s)


def test_no_override_or_include_picks_up_fakecam():
    assert not list(ROOT.glob("docker-compose.override.y*ml")) and not list(ROOT.glob("compose*.y*ml"))
    assert "include" not in (ROOT / "docker-compose.yml").read_text().split("services:", 1)[0]
    assert "fakecam-mtx" in (ROOT / "deploy/test/docker-compose.fakecam.yml").read_text()


def test_lab_app_never_reports_real(site, tmp_path, monkeypatch):
    from vpatrol.detection.scripted import ScriptedDetector
    monkeypatch.setenv("VP_REAL_FOOTAGE_OK", "yes")
    for i in range(1, 5):
        monkeypatch.setenv(f"VP_CAM{i}_REAL", "1")
    store = Store(tmp_path / "l.db")
    runner = ScenarioRunner(store)
    det = ScriptedDetector(site, runner, stills_dir=ROOT / "lab" / "stills")
    eng = PatrolEngine(site, det, store, tmp_path / "s", time_scale=0.0)
    c = TestClient(create_app(site, det, store, eng, tmp_path / "s", LabContext("t" * 24, runner)))
    assert not any(cam["real"] for cam in c.get("/api/status").json()["cameras"])


def test_env_ignored_and_no_credentials_in_repo():
    assert ".env" in (ROOT / ".gitignore").read_text().split()
    assert ".env" in (ROOT / ".dockerignore").read_text().split()
    allowed = {"rtsp://user:pass@192.168.1.20", "rtsp://username:password@192.168.1.20",
               "rtsp://admin:S3cretPw@10.9.9.9", "rtsp://u:p", "rtsp://admin:S3cret@10.9.9.9", "rtsp://admin:p@ss123"}
    skip = {".venv", "var", ".git", "__pycache__", ".pytest_cache", "frigate"}
    for p in ROOT.rglob("*"):
        if p.is_file() and not skip & set(p.relative_to(ROOT).parts) and p.suffix in {".py", ".yml", ".yaml", ".sh",
                                                                                     ".md", ".example", ".json"}:
            if p.name.startswith("test_checker_realcam"):
                continue
            for m in re.findall(r"rtsps?://[^\s\"'`@/]*@[\w.\-]*", p.read_text(errors="ignore")):
                assert any(m.startswith(a) for a in allowed) or m.startswith(("rtsp://*@", "rtsp://***@")), (p, m)


def test_no_automatic_snapshot_deletion_outside_lab():
    """Deletion of pictures happens in exactly two places outside lab/: scene.clear() (called only from the lab
    reset) and the retention worker (vpatrol/retention.py, added deliberately for PDPA; builder-updated test)."""
    hits = []
    for p in (ROOT / "vpatrol").rglob("*.py"):
        t = p.read_text()
        if re.search(r"unlink|rmtree|os\.remove", t) and "/lab/" not in str(p):
            hits.append(p.name)
        if "refs.clear()" in t:
            assert "/lab/" in str(p)
    assert sorted(hits) == ["retention.py", "scene.py"]


@pytest.mark.skipif(not shutil.which("docker"), reason="docker not available")
def test_image_sed_is_gnu_and_sh_is_dash():
    r = subprocess.run(["docker", "run", "--rm", "--network", "none", "--entrypoint", "sh", "linuxserver/ffmpeg:latest",
                        "-c", "readlink -f /bin/sh; sed --version | head -1; echo rtsp://u:p@h | sed -u "
                        "'s#://[^/@ ]*@#://***@#g'"], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        pytest.skip("image not available offline")
    assert r.stdout.split("\n")[:3] == ["/usr/bin/dash", "sed (GNU sed) 4.9", "rtsp://***@h"]
