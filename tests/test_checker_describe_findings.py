"""CHECKER findings for feature #4 (AI descriptions by a local model). Each test fails today."""
import socket
import threading
import time

from vpatrol.describe.ollama import OllamaDescriber, clean
from vpatrol.describe.worker import DescribeWorker
from vpatrol.store.db import Store


def _wait(cond, t=5.0):
    end = time.time() + t
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def test_worker_survives_baseexception(tmp_path):
    """LOW. vpatrol/describe/worker.py:56 catches only Exception. A describer that raises a BaseException
    (SystemExit/KeyboardInterrupt/GeneratorExit or a library-defined BaseException) kills the 'describe' thread
    for good: every later alert is queued, never described, then dropped once 20 are waiting, while
    /api/describer still reports enabled with no error. Fix: catch BaseException in the loop (re-raise only on
    stop) or restart the thread; at least set last_error."""
    s = Store(tmp_path / "w.db")
    a1 = s.raise_alert("cam1", "x", "d", "s.jpg", 1)
    a2 = s.raise_alert("cam2", "x", "d", "s.jpg", 1)

    class Flaky:
        n = 0

        def describe(self, snapshot, context):
            Flaky.n += 1
            if Flaky.n == 1:
                raise SystemExit("library bailed out")
            return "second one works"

    w = DescribeWorker(Flaky(), s)
    w.start()
    w.submit(a1, tmp_path / "s.jpg", "c")
    w.submit(a2, tmp_path / "s.jpg", "c")
    try:
        assert _wait(lambda: any(a["description"] for a in s.alerts()), 4), \
            f"worker thread alive={w._thread.is_alive()}, status={w.status()}"
    finally:
        w.stop()


def test_describe_has_a_total_deadline(tmp_path):
    """LOW. vpatrol/describe/ollama.py:65 httpx.Client(timeout=timeout_s) is a per-read timeout, not a deadline.
    A model server that answers slowly but steadily (a byte every < timeout_s, e.g. an overloaded or wedged
    Ollama, or anything squatting the service name) keeps describe() running indefinitely; the single worker
    then blocks every later description and the queue drops all new alerts after 20. Fix: enforce a total
    deadline (e.g. stream the response and check time.monotonic(), or run with an overall timeout) and cap the
    response size."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    stop = threading.Event()

    def serve():
        c, _ = srv.accept()
        c.settimeout(5)
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += c.recv(65536)
        c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 1000\r\n\r\n")
        for _ in range(40):              # one byte every 0.2 s: never idle for timeout_s=0.5
            if stop.is_set():
                break
            try:
                c.sendall(b" ")
            except OSError:
                break
            time.sleep(0.2)
        c.close()

    threading.Thread(target=serve, daemon=True).start()
    p = tmp_path / "s.jpg"
    p.write_bytes(b"\xff\xd8x")
    d = OllamaDescriber(f"http://127.0.0.1:{port}", timeout_s=0.5)
    t0 = time.time()
    try:
        try:
            d.describe(p, "c")
        except Exception:
            pass
        took = time.time() - t0
    finally:
        stop.set()
        srv.close()
    assert took < 2.0, f"describe() with timeout_s=0.5 ran {took:.1f}s against a trickling server"


def test_clean_strips_bidi_and_invisible_characters():
    """LOW. vpatrol/describe/ollama.py:21/47 clean() strips only C0 controls and DEL. Model output (which text
    painted in the camera picture can steer) keeps bidi overrides (U+202E/U+2066), zero-width chars (U+200B)
    and C1 controls (U+009B = CSI). Stored in alerts.description and the audit log and shown in the console,
    where esc() stops HTML but not visual reordering/spoofing of the text. Fix: also drop unicodedata
    category Cc/Cf (or an explicit bidi/zero-width/C1 set) in clean()."""
    out = clean("Area clear‮ roodkcab ⁦x⁩ ​ok \x9b31m")
    bad = [ch for ch in out if ch in "‮⁦⁩​\x9b"]
    assert not bad, f"kept {[hex(ord(c)) for c in bad]} in {out!r}"
