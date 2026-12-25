"""Notice new mail the moment Gmail gets it (IMAP IDLE), instead of at the next regular check.

Runs in its own thread on its own read-only connection and only ever wakes the main loop.
If it breaks, it reconnects, and the regular checks carry on without it.
"""
import imaplib
import logging
import re
import threading
import time

log = logging.getLogger("label-autoprint")

SILENCE = 300       # nothing heard for this long: assume the connection is dead and reconnect
RENEW = 25 * 60     # servers may drop an IDLE after 29 minutes
MAX_RETRY = 120


class Watcher:
    def __init__(self, cfg, connect=None, sleep=time.sleep):
        self.cfg, self.sleep = cfg, sleep
        self.connect = connect or (lambda: imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=30))
        self.wake = threading.Event()       # time to check the inbox
        self.arrived = False                # ... because something new came in

    def start(self):
        threading.Thread(target=self.run, name="inbox-watcher", daemon=True).start()

    def run(self):
        retry = 5
        while True:
            try:
                self.watch()
                retry = 5
            except Exception as e:
                log.warning("Instant mail detection interrupted, reconnecting in %ds "
                            "(regular checks continue): %r", retry, e)
                self.sleep(retry)
                retry = min(retry * 2, MAX_RETRY)

    def watch(self):
        """One connection's worth of listening. Returns when it is time for a fresh one."""
        M = self.connect()
        try:
            M.login(self.cfg["user"], self.cfg["password"])
            M.select("INBOX", readonly=True)
            M.sock.settimeout(SILENCE)
            started = time.monotonic()
            M.send(b"IDLE1 IDLE\r\n")
            while time.monotonic() - started < RENEW:
                try:
                    line = M.readline()
                except TimeoutError:
                    return
                if not line:
                    raise ConnectionError("connection closed")
                if line.startswith(b"+"):
                    self.wake.set()         # catch anything that came in while not listening
                elif re.match(rb"\* \d+ EXISTS", line):
                    self.arrived = True
                    self.wake.set()
                elif line.startswith((b"IDLE1 ", b"* BYE")):
                    raise ConnectionError(line.decode(errors="replace").strip()[:200])
        finally:
            try:
                M.shutdown()
            except Exception:
                pass
