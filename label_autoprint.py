#!/usr/bin/env python3
"""Watch a Gmail inbox for shipping-label emails and print the PDF on a 4x6 label printer.

Uses only the Python standard library plus Pillow (python3-pil) and poppler's
pdftoppm, both already on Linux Mint.

Flow, as soon as Gmail reports new mail (watch.py) and every POLL_SECONDS regardless:
  1. IMAP search: subject matches, has an attachment, not yet labelled PROCESSED_LABEL.
  2. For each PDF attachment: render each page, crop to the printed content,
     rotate to portrait if needed, scale to fit 4x6 at 203 dpi, print with lp.
  3. Apply the Gmail label PROCESSED_LABEL (and remember the Message-ID locally)
     so nothing ever prints twice.
  4. Once CUPS reports every job for an email completed, email the sender a
     confirmation (confirm.py). Nothing in this step can stop or repeat a print.
  5. Emails with the trigger word but no PDF get a reply saying so.
"""
import configparser
import email
import email.policy
import email.utils
import hashlib
import imaplib
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from PIL import Image, ImageOps

from confirm import Confirmer, should_confirm
from watch import Watcher

CONFIG_DIR = Path(os.environ.get("LABEL_AUTOPRINT_CONFIG", Path.home() / ".config" / "label-autoprint-v2"))
CONFIG_FILE = CONFIG_DIR / "config.ini"
STATE_FILE = CONFIG_DIR / "printed.json"
PENDING_FILE = CONFIG_DIR / "pending-confirmations.json"
NO_PDF_FILE = CONFIG_DIR / "no-pdf-seen.json"
ARCHIVE_DIR = CONFIG_DIR / "archive"

LABEL_W_IN, LABEL_H_IN, DPI = 4.0, 6.0, 203
MAX_PAGES = 10          # safety cap per PDF
MAX_PDF_BYTES = 15_000_000
MAX_WAIT_SECONDS = 120      # longest wait between inbox checks after errors
RECHECKS = (2, 5, 15)      # after new mail, in case Gmail's search doesn't list it straight away
CONFIRM_CHECK_SECONDS = 5   # how often to look at the printer while a confirmation is waiting

log = logging.getLogger("label-autoprint")


def load_config():
    cp = configparser.ConfigParser(interpolation=None)
    if not cp.read(CONFIG_FILE):
        sys.exit(f"No config at {CONFIG_FILE}. Run setup.py first.")
    c = cp["gmail"]
    p = cp["printing"] if cp.has_section("printing") else {}
    conf = cp["confirmation"] if cp.has_section("confirmation") else {}
    cfg = {
        "user": c["address"],
        "password": c["app_password"].replace(" ", ""),
        "subject": c["subject"],
        "allowed_senders": [s.strip().lower() for s in c.get("allowed_senders", "").split(",") if s.strip()],
        "processed_label": c.get("processed_label", "Label-Printed"),
        "poll_seconds": int(c.get("poll_seconds", "60")),
        "printer": p.get("printer", "Munbyn_RW403B"),
        "margin_in": float(p.get("margin_in", "0.06")),
        "dry_run": p.get("dry_run", "false").lower() == "true",
        "confirm": conf.get("enabled", "true").lower() == "true",
    }
    return cfg


def load_state():
    try:
        return set(json.loads(STATE_FILE.read_text()))
    except (FileNotFoundError, ValueError):
        return set()


def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(sorted(state)[-5000:]))
    tmp.replace(STATE_FILE)


# ---------------------------------------------------------------- PDF -> 4x6

def render_pages(pdf_path, workdir, dpi=300):
    subprocess.run(
        ["pdftoppm", "-gray", "-r", str(dpi), "-l", str(MAX_PAGES), "-png", str(pdf_path), str(workdir / "page")],
        check=True, timeout=120,
    )
    return sorted(workdir.glob("page*.png"))


def page_to_label(png_path, margin_in):
    """Crop to content, rotate to portrait, fit into a 4x6 canvas at 203 dpi. None if blank."""
    img = Image.open(png_path).convert("L")
    # bbox of anything darker than near-white
    mask = img.point(lambda v: 255 if v < 200 else 0)
    bbox = mask.getbbox()
    if not bbox:
        return None
    img = img.crop(bbox)
    if img.width > img.height:          # landscape content -> portrait label
        img = img.rotate(90, expand=True)
    W, H = int(LABEL_W_IN * DPI), int(LABEL_H_IN * DPI)
    m = int(margin_in * DPI)
    fitted = ImageOps.contain(img, (W - 2 * m, H - 2 * m), Image.LANCZOS)
    canvas = Image.new("L", (W, H), 255)
    canvas.paste(fitted, ((W - fitted.width) // 2, (H - fitted.height) // 2))
    # hard threshold so barcodes come out crisp on the thermal head
    return canvas.point(lambda v: 0 if v < 140 else 255).convert("1")


def pdf_to_label_pdf(pdf_path, out_path, margin_in):
    with tempfile.TemporaryDirectory() as td:
        labels = [l for l in (page_to_label(p, margin_in) for p in render_pages(pdf_path, Path(td))) if l]
    if not labels:
        return 0
    labels[0].save(out_path, "PDF", resolution=DPI, save_all=True, append_images=labels[1:])
    return len(labels)


def print_pdf(path, printer, dry_run):
    """Queue the file. Returns the CUPS job number, or None if unknown or a dry run."""
    cmd = ["lp", "-d", printer, "-o", "PageSize=w288h432", "-o", "fit-to-page", str(path)]
    if dry_run:
        log.info("DRY RUN, would run: %s", shlex.join(cmd))
        return None
    out = subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=60)
    log.info("Sent to printer: %s", out.stdout.strip())
    m = re.search(re.escape(printer) + r"-(\d+)", out.stdout)
    return int(m.group(1)) if m else None


# ---------------------------------------------------------------- Gmail

def imap_quote(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def check_once(cfg, state, confirmer):
    M = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=60)
    try:
        M.login(cfg["user"], cfg["password"])
        M.select("INBOX")
        raw = f'subject:"{cfg["subject"]}" has:attachment -label:{cfg["processed_label"]} newer_than:7d'
        typ, data = M.uid("SEARCH", "X-GM-RAW", imap_quote(raw))
        uids = data[0].split() if typ == "OK" and data and data[0] else []
        for uid in uids:
            handle_message(M, uid, cfg, state, confirmer)
        if cfg["confirm"] and not cfg["dry_run"]:
            try:
                check_missing_pdfs(M, cfg, confirmer)
            except Exception:
                log.exception("Could not check for emails without a PDF (printing is not affected)")
    finally:
        try:
            M.logout()
        except Exception:
            pass


def find_pdfs(msg):
    pdfs = []
    for part in msg.iter_attachments():
        name = part.get_filename() or ""
        if part.get_content_type() == "application/pdf" or name.lower().endswith(".pdf"):
            payload = part.get_payload(decode=True) or b""
            if payload.startswith(b"%PDF") and len(payload) <= MAX_PDF_BYTES:
                pdfs.append((name or "label.pdf", payload))
    return pdfs


def tell_no_pdf(msg, msg_id, sender, subject, cfg, confirmer):
    """Reply that there was no PDF. True when there is nothing more to do for this email."""
    # Stricter than printing: the subject must be just the trigger word, so that newsletters
    # and strangers who happen to mention it never get a reply.
    bare = re.sub(r"^(\s*(re|fwd?)\s*:)+", "", subject, flags=re.I).strip()
    if bare.lower() != cfg["subject"].strip().lower():
        return True
    if cfg["allowed_senders"] and sender not in cfg["allowed_senders"]:
        return True
    why_not = should_confirm(msg, sender, cfg["user"])
    if why_not:
        log.info("No reply about the missing PDF in %r: %s", subject, why_not)
        return True
    return confirmer.no_pdf(msg_id, sender, subject)


def check_missing_pdfs(M, cfg, confirmer):
    """The printing search only sees emails with attachments. Answer the ones without."""
    raw = f'subject:"{cfg["subject"]}" -has:attachment -label:{cfg["processed_label"]} newer_than:2d'
    typ, data = M.uid("SEARCH", "X-GM-RAW", imap_quote(raw))
    if typ != "OK":
        return
    uids = [u.decode() for u in data[0].split()] if data and data[0] else []
    try:
        seen = json.loads(NO_PDF_FILE.read_text())
    except (FileNotFoundError, ValueError):
        # First run: emails from before this feature existed are old news, don't answer them.
        save_seen(uids)
        return
    for uid in uids:
        if uid in seen:
            continue
        typ, data = M.uid("FETCH", uid, "(BODY.PEEK[])")
        if typ != "OK" or not data or not isinstance(data[0], tuple):
            continue
        msg = email.message_from_bytes(data[0][1], policy=email.policy.default)
        if find_pdfs(msg):
            continue        # Gmail hasn't indexed the attachment yet; the next check prints it
        msg_id = (msg.get("Message-ID") or f"uid-{uid}").strip()
        sender = email.utils.parseaddr(str(msg.get("From", "")))[1].lower()
        if tell_no_pdf(msg, msg_id, sender, str(msg.get("Subject", "")), cfg, confirmer):
            seen.append(uid)
            save_seen(seen)


def save_seen(uids):
    tmp = NO_PDF_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(uids[-1000:]))
    tmp.replace(NO_PDF_FILE)


def handle_message(M, uid, cfg, state, confirmer):
    typ, data = M.uid("FETCH", uid, "(BODY.PEEK[])")
    if typ != "OK" or not data or not isinstance(data[0], tuple):
        log.warning("Could not fetch uid %s", uid)
        return
    msg = email.message_from_bytes(data[0][1], policy=email.policy.default)
    msg_id = (msg.get("Message-ID") or f"uid-{uid.decode()}").strip()
    subject = str(msg.get("Subject", ""))
    sender = email.utils.parseaddr(str(msg.get("From", "")))[1].lower()

    def mark_done():
        if cfg.get("preview"):
            log.info("PREVIEW: would mark %r done", subject)
            return
        M.uid("STORE", uid, "+X-GM-LABELS", imap_quote(cfg["processed_label"]))
        state.add(msg_id)
        save_state(state)

    if msg_id in state:
        mark_done()
        return
    # Whole-word, case-insensitive: "print" matches "Print" / "PRINT label", not "Fingerprint".
    if not re.search(r"(?<!\w)" + re.escape(cfg["subject"]) + r"(?!\w)", subject, re.I):
        return
    if cfg["allowed_senders"] and sender not in cfg["allowed_senders"]:
        log.warning("Ignoring %r from non-allowed sender %s", subject, sender)
        mark_done()
        return

    pdfs = find_pdfs(msg)
    if not pdfs:
        if cfg["confirm"] and not cfg["dry_run"]:
            try:
                if not tell_no_pdf(msg, msg_id, sender, subject, cfg, confirmer):
                    return      # not marked done, so the next check tries the reply again
            except Exception:
                log.exception("Could not reply about the missing PDF")
        log.info("No PDF in %r from %s, marking done", subject, sender)
        mark_done()
        return

    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    jobs, files, label_count = [], [], 0
    for i, (name, payload) in enumerate(pdfs):
        h = hashlib.sha1(payload).hexdigest()[:8]
        src = ARCHIVE_DIR / f"{stamp}-{i}-{h}-original.pdf"
        out = ARCHIVE_DIR / f"{stamp}-{i}-{h}-4x6.pdf"
        src.write_bytes(payload)
        n = pdf_to_label_pdf(src, out, cfg["margin_in"])
        if n == 0:
            log.warning("%s: no printable content", name)
            jobs.append(None)
            continue
        log.info("Printing %s (%d label(s)) from %s, subject %r", name, n, sender, subject)
        jobs.append(print_pdf(out, cfg["printer"], cfg["dry_run"]))
        files.append(src)
        label_count += n

    if cfg["confirm"] and not cfg["dry_run"]:
        try:
            why_not = should_confirm(msg, sender, cfg["user"])
            if why_not:
                log.info("No confirmation for %r: %s", subject, why_not)
            elif None in jobs:
                log.warning("No confirmation for %r: not every PDF in it was printed", subject)
            else:
                # Saved before mark_done and keyed by Message-ID, so a crash here can't lose or double it.
                confirmer.add(msg_id, sender, subject, jobs, label_count, files)
        except Exception:
            log.exception("Could not queue the confirmation; the label itself was sent to the printer")
    mark_done()


def wait_until_next_poll(confirmer, seconds, wake):
    """Sleep until the next inbox check or new mail, sending confirmations as print jobs finish."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            confirmer.settle()
        except Exception:
            log.exception("Confirmation error (printing is not affected)")
        left = deadline - time.monotonic()
        if left <= 0:
            return
        if wake.wait(min(left, CONFIRM_CHECK_SECONDS) if confirmer.pending else left):
            return


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    if len(sys.argv) == 3 and sys.argv[1] == "--convert":
        # Local test: label_autoprint.py --convert some.pdf  -> some-4x6.pdf
        src = Path(sys.argv[2])
        out = src.with_name(src.stem + "-4x6.pdf")
        print(f"{pdf_to_label_pdf(src, out, 0.06)} label(s) -> {out}")
        return
    cfg = load_config()
    once = "--once" in sys.argv
    if "--preview" in sys.argv:   # list what would print, touch nothing
        cfg["dry_run"] = cfg["preview"] = True
        once = True
    state = load_state()
    confirmer = Confirmer(cfg, PENDING_FILE)
    log.info("Watching %s for subject %r every %ds (printer %s%s)", cfg["user"], cfg["subject"],
             cfg["poll_seconds"], cfg["printer"], ", DRY RUN" if cfg["dry_run"] else "")
    backoff = cfg["poll_seconds"]
    watcher, rechecks = Watcher(cfg), []
    if not once:
        watcher.start()
    while True:
        watcher.wake.clear()        # before the check, so mail arriving during it isn't missed
        if watcher.arrived:
            watcher.arrived, rechecks = False, list(RECHECKS)
        try:
            check_once(cfg, state, confirmer)
            backoff = cfg["poll_seconds"]
        except imaplib.IMAP4.error as e:
            log.error("IMAP error: %s", e)
            backoff = min(backoff * 2, max(MAX_WAIT_SECONDS, cfg["poll_seconds"]))
        except Exception:
            log.exception("Unexpected error")
            backoff = min(backoff * 2, max(MAX_WAIT_SECONDS, cfg["poll_seconds"]))
        if once:
            if not cfg["dry_run"]:
                wait_until_next_poll(confirmer, 0, watcher.wake)
            return
        wait_until_next_poll(confirmer, rechecks.pop(0) if rechecks else backoff, watcher.wake)


if __name__ == "__main__":
    main()
