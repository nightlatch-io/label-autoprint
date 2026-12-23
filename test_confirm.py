"""Offline tests: no real inbox, printer or outgoing mail. Run: python3 -m unittest -v"""
import email
import email.policy
import io
import json
import os
import smtplib
import socketserver
import ssl
import subprocess
import tempfile
import threading
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

os.environ["LABEL_AUTOPRINT_CONFIG"] = tempfile.mkdtemp()   # before the import: never the real config

from PIL import Image, ImageDraw

import confirm
import label_autoprint as la
from confirm import DONE, FAILED, WAITING, Confirmer

ME, HER = "labels@example.com", "sender@example.org"
CFG = {"user": ME, "password": "x", "subject": "print", "allowed_senders": [], "confirm": True,
       "processed_label": "Label-Printed", "printer": "Test_Printer", "margin_in": 0.06, "dry_run": False}


def label_pdf(blank=False):
    img = Image.new("L", (850, 1100), 255)
    if not blank:
        ImageDraw.Draw(img).rectangle((100, 100, 500, 700), fill=0)
    b = io.BytesIO()
    img.save(b, "PDF", resolution=100)
    return b.getvalue()


def label_email(pdfs=1, sender=HER, subject="Print", blank_last=False, **headers):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Message-ID"] = sender, ME, subject, "<abc@example.org>"
    for k, v in headers.items():
        m[k.replace("_", "-")] = v
    m.set_content("hi")
    for i in range(pdfs):
        m.add_attachment(label_pdf(blank_last and i == pdfs - 1), maintype="application", subtype="pdf",
                         filename=f"l{i}.pdf")
    return m


class FakeIMAP:
    def __init__(self, msg):
        self.raw, self.stored = msg.as_bytes(), []

    def uid(self, cmd, *a):
        if cmd == "FETCH":
            return "OK", [(b"1", self.raw)]
        self.stored.append(a)
        return "OK", []


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.now, self.states, self.mail, self.send_error = 1_800_000_000, {}, [], None
        self.c = self.make()
        for name, val in (("STATE_FILE", self.dir / "printed.json"), ("ARCHIVE_DIR", self.dir / "archive")):
            p = mock.patch.object(la, name, val); p.start(); self.addCleanup(p.stop)
        self.jobs = iter(range(101, 200))
        self.lp = []
        real = subprocess.run

        def run(cmd, **k):
            if cmd[0] != "lp":
                return real(cmd, **k)
            self.lp.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, f"request id is Test_Printer-{next(self.jobs)} (1 file(s))\n", "")
        p = mock.patch.object(la.subprocess, "run", run); p.start(); self.addCleanup(p.stop)

    def make(self):
        return Confirmer(CFG, self.dir / "pending.json", self.outcome, self.send, lambda: self.now,
                         lambda f: self.read(f))

    def read(self, f):
        return [["PAT SAMPLE", "1 TEST ST", "ANYTOWN KS 66002"]]

    def outcome(self, j):
        s = self.states.get(j, WAITING)
        if isinstance(s, Exception):
            raise s
        return s

    def send(self, cfg, m):
        if self.send_error:
            raise self.send_error
        self.mail.append(m)

    def receive(self, msg, state=None, cfg=CFG):
        M = FakeIMAP(msg)
        la.handle_message(M, b"1", cfg, set() if state is None else state, self.c)
        return M


class Flow(Base):
    def test_sent_only_after_printer_finishes(self):
        M = self.receive(label_email())
        self.assertEqual((len(self.lp), len(M.stored)), (1, 1))
        self.c.settle()
        self.assertEqual(self.mail, [])
        self.states[101] = DONE
        self.c.settle(); self.c.settle()
        self.assertEqual([m["To"] for m in self.mail], [HER])
        self.assertEqual(self.mail[0]["In-Reply-To"], "<abc@example.org>")

    def test_waits_for_every_label(self):
        self.receive(label_email(pdfs=2))
        self.states[101] = DONE
        self.c.settle()
        self.assertEqual(self.mail, [])
        self.states[102] = DONE
        self.c.settle()
        self.assertIn("2 labels printed", self.mail[0].get_content())

    def test_cancelled_or_partly_blank_gets_nothing(self):
        self.receive(label_email())
        self.states[101] = FAILED
        self.c.settle()
        self.receive(label_email(pdfs=2, blank_last=True))
        self.states[102] = DONE
        self.c.settle()
        self.assertEqual((self.mail, self.c.pending), ([], {}))

    def test_survives_restart(self):
        self.receive(label_email())
        self.c = self.make()
        self.states[101] = DONE
        self.c.settle()
        self.assertEqual(len(self.mail), 1)
        self.assertEqual(self.make().pending, {})

    def test_same_email_never_prints_or_confirms_twice(self):
        state = set()
        self.receive(label_email(), state)
        self.states[101] = DONE
        self.c.settle()
        self.receive(label_email(), state)
        self.c.settle()
        self.assertEqual((len(self.lp), len(self.mail)), (1, 1))

    def test_confirmation_failure_never_stops_or_repeats_printing(self):
        state = set()
        with mock.patch.object(self.c, "add", side_effect=OSError("disk full")):
            M = self.receive(label_email(), state)
        self.assertEqual((len(self.lp), len(M.stored), len(state)), (1, 1, 1))

    def test_off_switch_and_dry_run(self):
        self.receive(label_email(), cfg={**CFG, "confirm": False})
        self.receive(label_email(), cfg={**CFG, "dry_run": True})
        self.assertEqual((len(self.lp), self.c.pending), (1, {}))


class Addresses(Base):
    def body(self, **kw):
        self.receive(label_email(**kw))
        self.states.update({101: DONE, 102: DONE})
        self.c.settle()
        return self.mail[0]

    def test_in_the_email_and_same_conversation(self):
        m = self.body(subject="Print")
        self.assertIn("PAT SAMPLE\n1 TEST ST\nANYTOWN KS 66002\n", m.get_content())
        self.assertEqual((m["Subject"], m["References"]), ("Re: Print", "<abc@example.org>"))

    def test_unreadable_label_is_still_confirmed(self):
        for bad in (lambda f: [None], lambda f: 1 / 0, lambda f: []):
            with self.subTest(bad):
                self.setUp()
                self.read = bad
                self.assertIn("couldn't be read", self.body().get_content())

    def test_only_the_unreadable_one_is_flagged(self):
        answers = iter([[None], [["PAT SAMPLE", "1 TEST ST", "ANYTOWN KS 66002"]]])
        self.read = lambda f: next(answers)
        t = self.body(pdfs=2).get_content()
        self.assertIn("1.\n(The name", t)
        self.assertIn("2.\nPAT SAMPLE", t)


class Loops(Base):
    def test_automatic_mail_prints_but_is_not_confirmed(self):
        cases = [dict(sender=ME), dict(sender="no-reply@shop.example"), dict(sender="donotreply@shop.example"),
                 dict(sender="MAILER-DAEMON@example.org"), dict(Auto_Submitted="auto-replied"),
                 dict(Precedence="bulk"), dict(List_Id="<x.example>"), dict(Return_Path="<>")]
        for i, kw in enumerate(cases, 1):
            with self.subTest(kw):
                self.receive(label_email(**kw))
                self.assertEqual((len(self.lp), self.c.pending), (i, {}))

    def test_ordinary_people_are_confirmed(self):
        for s in ("replyall@example.org", "Noreen <noreen@example.org>", "bouncer@example.org"):
            m = label_email(sender=s, Auto_Submitted="no")
            self.assertIsNone(confirm.should_confirm(m, email.utils.parseaddr(s)[1], ME), s)

    def test_own_confirmation_cannot_trigger_a_print(self):
        for n in (1, 3):
            m = confirm.build_email(ME, {"to": HER, "subject": "Print", "labels": n, "received": 0}, "<a@b>")
            self.assertEqual(list(m.iter_attachments()), [])
            self.assertEqual(m["Auto-Submitted"], "auto-replied")
            self.receive(m)
        self.assertEqual(self.lp, [])

    def test_hourly_cap(self):
        for i in range(30):
            self.states[i] = DONE
            self.c.add(f"<{i}@x>", HER, "Print", [i], 1)
        self.c.settle()
        self.assertEqual((len(self.mail), self.c.pending), (confirm.MAX_PER_HOUR, {}))


class Errors(Base):
    def queue(self):
        self.states[1] = DONE
        self.c.add("<a@x>", HER, "Print", [1], 1)

    def test_network_down_retries_with_backoff_then_sends_once(self):
        self.queue()
        self.send_error = OSError("network down")
        self.c.settle()
        self.assertEqual(len(self.c.pending), 1)
        self.send_error = None
        self.c.settle()
        self.assertEqual(self.mail, [])
        self.now += 61
        self.c.settle(); self.c.settle()
        self.assertEqual(len(self.mail), 1)

    def test_gives_up(self):
        self.queue()
        self.send_error = smtplib.SMTPRecipientsRefused({HER: (550, b"no such user")})
        self.c.settle()
        self.assertEqual(self.c.pending, {})
        self.queue()
        self.send_error = smtplib.SMTPAuthenticationError(535, b"bad password")
        self.c.settle()
        self.assertEqual(len(self.c.pending), 1)
        self.now += confirm.GIVE_UP_AFTER + 1
        self.c.settle()
        self.assertEqual(self.c.pending, {})

    def test_print_system_unreachable_keeps_waiting(self):
        self.queue()
        self.states[1] = RuntimeError("failed to connect to server")
        self.c.settle()
        self.assertEqual((self.mail, len(self.c.pending)), ([], 1))

    def test_damaged_queue_file(self):
        (self.dir / "pending.json").write_text("{oops")
        self.assertEqual(self.make().pending, {})


class LocalSMTP(Base):
    """The real send_email against a throwaway TLS mail server on this machine."""
    def test_real_smtp_conversation(self):
        crt, key = self.dir / "c.pem", self.dir / "k.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", crt,
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"],
                       check=True, capture_output=True)
        got = []

        class H(socketserver.StreamRequestHandler):
            def handle(self):
                say = lambda s: self.wfile.write(s.encode() + b"\r\n")
                say("220 test")
                while line := self.rfile.readline():
                    got.append(line.decode().strip())
                    cmd = line[:4].upper()
                    if cmd == b"EHLO":
                        say("250-test"); say("250 AUTH PLAIN")
                    elif cmd == b"AUTH":
                        say("235 ok")
                    elif cmd == b"DATA":
                        say("354 go")
                        while (d := self.rfile.readline()) != b".\r\n":
                            got.append(d.decode().rstrip())
                        say("250 ok")
                    elif cmd == b"QUIT":
                        return say("221 bye")
                    else:
                        say("250 ok")

        srv = socketserver.TCPServer(("localhost", 0), H)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); ctx.load_cert_chain(crt, key)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close); self.addCleanup(srv.shutdown)
        trust = ssl.create_default_context(cafile=crt)
        with mock.patch.multiple(confirm, SMTP_HOST="localhost", SMTP_PORT=srv.server_address[1]), \
                mock.patch.object(confirm.ssl, "create_default_context", lambda: trust):
            self.c.send = confirm.send_email
            self.receive(label_email())
            self.states[101] = DONE
            self.c.settle()
        self.assertEqual(self.c.pending, {})
        self.assertIn(f"rcpt TO:<{HER}>", got)
        self.assertIn("Subject: Re: Print", got)
        self.assertIn("PAT SAMPLE", got)


if __name__ == "__main__":
    unittest.main()
