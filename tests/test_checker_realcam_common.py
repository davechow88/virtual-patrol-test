"""Shared helpers for the checker's real-camera tests (not a test module on its own). No real network."""
import os
import signal
import stat
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "cameras.sh"


def make_bridge(tmp_path, stub_body=None):
    foot = tmp_path / "footage"
    foot.mkdir()
    for n in ("cam1_a", "cam2_b"):
        (foot / f"{n}.mp4").write_bytes(b"x")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "calls.txt"
    stub = bindir / "ffmpeg"
    # like real ffmpeg: prints the input URL in its error line (verified in linuxserver/ffmpeg with --network none)
    body = stub_body or ('for a in "$@"; do case "$a" in rtsp://*@*) echo "Error opening input file $a.";; esac; done\n'
                         'sleep 30\n')
    stub.write_text(f'#!/bin/sh\necho "$@" >> {calls}\n' + body)
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    script = tmp_path / "cameras.sh"
    script.write_text(SCRIPT.read_text().replace("cd /footage", f"cd {foot}"))
    return script, bindir, calls


def run_bridge(tmp_path, env, seconds=2, stub_body=None, shell="/bin/sh"):
    script, bindir, calls = make_bridge(tmp_path, stub_body)
    e = {"PATH": f"{bindir}:{os.environ['PATH']}", **env}
    out = subprocess.run(["timeout", str(seconds), shell, str(script)], env=e, capture_output=True, text=True,
                         timeout=seconds + 10)
    return out.stdout + out.stderr, calls.read_text() if calls.exists() else ""


def pid1_sigterm_exit_seconds(tmp_path, wait=4.0):
    """Run cameras.sh as PID 1 of a new PID namespace (like a container), send SIGTERM, return seconds to exit
    (None if still running after `wait`)."""
    script, bindir, _ = make_bridge(tmp_path, "sleep 30\n")
    e = {"PATH": f"{bindir}:{os.environ['PATH']}"}
    p = subprocess.Popen(["unshare", "-fp", "--kill-child", "/bin/sh", str(script)], env=e,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(1.0)
        kids = Path(f"/proc/{p.pid}/task/{p.pid}/children").read_text().split()
        assert kids, "no child"
        os.kill(int(kids[0]), signal.SIGTERM)        # what `docker stop` sends to PID 1
        t0 = time.time()
        while time.time() - t0 < wait:
            if not Path(f"/proc/{kids[0]}").exists() or p.poll() is not None:
                return time.time() - t0
            time.sleep(0.1)
        return None
    finally:
        p.kill()
        p.wait()
