"""Shared helpers for the checker's email tests (not a test module on its own)."""
import socketserver
import threading
import time

from vpatrol.notify.mail import SmtpConfig


class FakeSmtp:
    """Configurable fake SMTP server on 127.0.0.1.

    starttls: advertise STARTTLS (and answer 220 to it, but cannot actually speak TLS).
    delay: seconds to sleep before every reply (a slow / dripping server).
    reject_rcpt_domain: RCPT TO at this domain gets 550 with reply text that names the address.
    """

    def __init__(self, starttls=False, delay=0.0, reject_rcpt_domain="bad.test", data_reply=None):
        self.mail: list[tuple[str, str, bytes]] = []
        self.lines: list[str] = []
        outer = self

        class H(socketserver.StreamRequestHandler):
            def handle(self):
                def w(s):
                    if delay:
                        time.sleep(delay)
                    self.wfile.write(s.encode() + b"\r\n")
                    self.wfile.flush()
                w("220 fake ESMTP")
                frm = rcpt = ""
                while True:
                    try:
                        raw = self.rfile.readline()
                    except Exception:
                        return
                    line = raw.decode(errors="replace").rstrip("\r\n")
                    if not line:
                        return
                    outer.lines.append(line)
                    cmd = line.upper()
                    if cmd.startswith("EHLO"):
                        if starttls:
                            w("250-fake")
                            w("250-STARTTLS")
                        else:
                            w("250-fake")
                        w("250 AUTH PLAIN LOGIN")
                    elif cmd.startswith("STARTTLS"):
                        w("220 go ahead")
                        return          # cannot do TLS: drop the connection after the client's hello
                    elif cmd.startswith("AUTH"):
                        w("235 ok")
                    elif cmd.startswith("MAIL FROM"):
                        frm = line.split(":", 1)[1].strip(" <>")
                        w("250 ok")
                    elif cmd.startswith("RCPT TO"):
                        rcpt = line.split(":", 1)[1].strip(" <>")
                        w(f"550 5.1.1 <{rcpt}> no such user" if rcpt.endswith("@" + reject_rcpt_domain)
                          else "250 ok")
                    elif cmd == "DATA":
                        w("354 go")
                        buf = b""
                        while True:
                            ln = self.rfile.readline()
                            if ln in (b".\r\n", b""):
                                break
                            buf += ln
                        if data_reply:
                            w(data_reply)
                        else:
                            outer.mail.append((frm, rcpt, buf))
                            w("250 queued")
                    elif cmd == "QUIT":
                        w("221 bye")
                        return
                    else:
                        w("250 ok")

        class S(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True
        self.srv = S(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def cfg(port, **kw):
    d = dict(host="127.0.0.1", port=port, sender="patrol@example.com", user=None, password=None, security="none")
    d.update(kw)
    return SmtpConfig(**d)
