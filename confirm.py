"""Email the sender once their label has printed.

A confirmation is queued when a label goes to the printer and is sent only after
CUPS reports every job for that email as completed. The queue is a small JSON
file, so a restart in between loses nothing. Cancelled or failed jobs get no email.
The email names each label's ship-to address, so a Gmail search for a customer finds it.
"""
import email.message
import email.utils
import json
import logging
import re
import smtplib
import ssl
import time

from address import read_addresses

log = logging.getLogger("label-autoprint")

SMTP_HOST, SMTP_PORT = "smtp.gmail.com", 465
MAX_PER_HOUR = 20           # per address; ends any mail loop the header checks miss
GIVE_UP_AFTER = 24 * 3600   # stop retrying an email that can't be sent

DONE, FAILED, WAITING = "done", "failed", "waiting"


def job_outcome(job_id):
    """Ask CUPS about one job: DONE, FAILED or WAITING (queued, printing, or printer stopped)."""
    import cups     # python3-cups; imported here so a missing package can't stop printing
    try:
        state = cups.Connection().getJobAttributes(job_id, ["job-state"])["job-state"]
    except cups.IPPError as e:
        if e.args and e.args[0] == cups.IPP_NOT_FOUND:
            return FAILED
        raise
    if state == cups.IPP_JOB_COMPLETED:
        return DONE
    if state in (cups.IPP_JOB_CANCELED, cups.IPP_JOB_ABORTED):
        return FAILED
    return WAITING


def should_confirm(msg, sender, own_address):
    """None if this email should get a confirmation, otherwise the reason it shouldn't."""
    if not re.fullmatch(r"[^@\s]+@[^@\s]+", sender):
        return "no usable sender address"
    if sender == own_address.lower():
        return "sent from the label inbox itself"
    local = sender.split("@")[0]
    if re.fullmatch(r"(mailer-daemon|postmaster|bounces?|(no|do-?not)[-_.]?reply)([-+_.].*)?", local):
        return "sender is an automated address"
    if str(msg.get("Auto-Submitted", "no")).split(";")[0].strip().lower() != "no":
        return "automatic email"
    if str(msg.get("Precedence", "")).strip().lower() in ("bulk", "junk", "list", "auto_reply"):
        return "bulk or automatic email"
    if msg.get("List-Id") or msg.get("X-Autoreply"):
        return "mailing list or automatic email"
    if str(msg.get("Return-Path", "")).strip() == "<>":
        return "bounce message"
    return None


def reply_to(own_address, to, subject, msg_id):
    """An automatic reply with everything but its text."""
    original = " ".join(subject.split())[:200]
    m = email.message.EmailMessage()
    m["From"] = email.utils.formataddr(("Label Printer", own_address))
    m["To"] = to
    # Gmail only keeps a reply in the same conversation if the subject matches. The trigger word
    # in it is harmless: this email has no PDF, and only emails with a PDF print anything.
    m["Subject"] = original if re.match(r"re:", original, re.I) else f"Re: {original}"
    m["Date"] = email.utils.localtime()
    m["Message-ID"] = email.utils.make_msgid(domain=own_address.split("@")[1])
    if re.fullmatch(r"<[^<>\s]+>", msg_id):
        m["In-Reply-To"] = m["References"] = msg_id
    m["Auto-Submitted"] = "auto-replied"        # tells other mail systems not to auto-reply
    m["X-Auto-Response-Suppress"] = "All"       # same, for Outlook/Exchange
    return m


def build_email(own_address, item, msg_id):
    n = item["labels"]
    m = reply_to(own_address, item["to"], item["subject"], msg_id)
    sent = time.strftime("%b %d at %I:%M %p", time.localtime(item["received"]))
    addresses = item.get("addresses") or [None] * n
    blocks = ["\n".join(a) if a else "(The name and address on this label couldn't be read.)" for a in addresses]
    if n > 1:
        blocks = [f"{i}.\n{b}" for i, b in enumerate(blocks, 1)]
    m.set_content(
        f"{'Label printed' if n == 1 else f'{n} labels printed'}:\n\n"
        + "\n\n".join(blocks) +
        f"\n\nSent to the printer: {sent}\n\n"
        "This is an automatic message.\n")
    return m


def build_no_pdf_email(own_address, to, subject, msg_id):
    m = reply_to(own_address, to, subject, msg_id)
    m.set_content(
        "Nothing was printed: your email had no PDF attached that could be printed.\n\n"
        "A link to a label doesn't work. Please send it again with the PDF file itself attached.\n\n"
        "This is an automatic message.\n")
    return m


def send_email(cfg, message):
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=30, context=ssl.create_default_context()) as s:
        s.login(cfg["user"], cfg["password"])
        s.send_message(message)


def is_permanent(e):
    if isinstance(e, smtplib.SMTPAuthenticationError):
        return False    # a login problem can be fixed; keep the confirmation until it expires
    if isinstance(e, smtplib.SMTPRecipientsRefused):
        return all(code >= 500 for code, _ in e.recipients.values())
    if isinstance(e, smtplib.SMTPResponseException):
        return e.smtp_code >= 500
    return isinstance(e, (smtplib.SMTPNotSupportedError, ValueError))


class Confirmer:
    def __init__(self, cfg, path, outcome=job_outcome, send=send_email, clock=time.time,
                 read=read_addresses):
        self.cfg, self.path = cfg, path
        self.outcome, self.send, self.clock, self.read = outcome, send, clock, read
        self.sent = {}          # address -> times of recent confirmations
        self.retry_at = 0
        self.failures = 0
        try:
            self.pending = dict(json.loads(path.read_text()))
        except (FileNotFoundError, ValueError, TypeError):
            self.pending = {}

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.pending))
        tmp.replace(self.path)

    def add(self, msg_id, to, subject, jobs, labels, files=()):
        self.pending[msg_id] = {"to": to, "subject": subject, "jobs": jobs, "labels": labels,
                                "files": [str(f) for f in files],
                                "received": self.clock()}
        self.save()

    def drop(self, msg_id):
        del self.pending[msg_id]
        self.save()

    def addresses(self, item):
        """Ship-to addresses for every label. A label that can't be read never blocks the email."""
        found = []
        for f in item.get("files", []):
            try:
                found += self.read(f)
            except Exception as e:
                log.warning("Could not read addresses from %s: %r", f, e)
        # If the count is off, some label is missing and the list would mislead.
        return found if len(found) == item["labels"] else [None] * item["labels"]

    def back_off(self):
        self.failures += 1
        self.retry_at = self.clock() + min(30 * 2 ** self.failures, 3600)

    def recent(self, to):
        """Times of the automatic replies sent to this address in the last hour."""
        return [t for t in self.sent.get(to, []) if self.clock() - t < 3600]

    def no_pdf(self, msg_id, to, subject):
        """Tell the sender their email had no PDF. False means try again later."""
        recent = self.recent(to)
        if len(recent) >= MAX_PER_HOUR:
            log.warning("No reply to %s: already sent %d in the last hour", to, len(recent))
            return True
        try:
            self.send(self.cfg, build_no_pdf_email(self.cfg["user"], to, subject, msg_id))
        except Exception as e:
            if is_permanent(e):
                log.error("Giving up on the no-PDF reply to %s: %r", to, e)
                return True
            log.warning("No-PDF reply to %s not sent, will try again: %r", to, e)
            return False
        self.sent[to] = recent + [self.clock()]
        log.info("Told %s that %r had no PDF", to, subject)
        return True

    def settle(self):
        """Send every confirmation whose print jobs have all finished."""
        if self.clock() < self.retry_at:
            return
        for msg_id, item in list(self.pending.items()):
            try:
                outcomes = [self.outcome(j) for j in item["jobs"]]
            except Exception as e:
                log.warning("Can't read print job status, will try again: %r", e)
                self.back_off()
                return
            if FAILED in outcomes:
                log.warning("No confirmation to %s: print job %s was cancelled or failed", item["to"], item["jobs"])
                self.drop(msg_id)
                continue
            if WAITING in outcomes:
                continue
            now = self.clock()
            item.setdefault("finished", now)
            recent = self.recent(item["to"])
            if len(recent) >= MAX_PER_HOUR:
                log.warning("No confirmation to %s: already sent %d in the last hour", item["to"], len(recent))
                self.drop(msg_id)
                continue
            if "addresses" not in item:
                item["addresses"] = self.addresses(item)
                log.info("Read %d of %d address(es)", sum(map(bool, item["addresses"])), item["labels"])
            try:
                self.send(self.cfg, build_email(self.cfg["user"], item, msg_id))
            except Exception as e:
                if is_permanent(e) or now - item["finished"] > GIVE_UP_AFTER:
                    log.error("Giving up on confirmation to %s: %r", item["to"], e)
                    self.drop(msg_id)
                    continue
                log.warning("Confirmation to %s not sent, will try again: %r", item["to"], e)
                self.save()
                self.back_off()
                return
            self.failures = 0
            self.sent[item["to"]] = recent + [now]
            self.drop(msg_id)
            log.info("Confirmation sent to %s (print job %s completed)", item["to"], item["jobs"])
