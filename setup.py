#!/usr/bin/env python3
"""Interactive setup: writes ~/.config/label-autoprint-v2/config.ini (mode 600) and tests the Gmail login.
The app password is typed here on the laptop and never leaves it."""
import configparser, getpass, imaplib, os, sys
from pathlib import Path

d = Path.home() / ".config" / "label-autoprint-v2"
d.mkdir(parents=True, exist_ok=True, mode=0o700)
f = d / "config.ini"
cp = configparser.ConfigParser(interpolation=None)
cp.read(f)
g = cp["gmail"] if cp.has_section("gmail") else {}

def ask(prompt, default=""):
    v = input(f"{prompt}" + (f" [{default}]" if default else "") + ": ").strip()
    return v or default

addr = ask("Gmail address", g.get("address", ""))
subject = ask("Subject text that triggers printing", g.get("subject", "print"))
senders = ask("Only accept from these senders (comma separated, blank = anyone)", g.get("allowed_senders", ""))
pw = getpass.getpass("Gmail app password (16 letters, input hidden; Enter keeps the saved one): ").replace(" ", "") or g.get("app_password", "")
if not (subject and pw):
    sys.exit("Subject and app password are required.")

print("Testing Gmail login...")
try:
    M = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=30); M.login(addr, pw); M.logout()
except Exception as e:
    sys.exit(f"Login failed: {e}\nCheck the app password and that IMAP is on in Gmail settings.")
print("Login OK.")

cp["gmail"] = {"address": addr, "app_password": pw, "subject": subject, "allowed_senders": senders,
               "processed_label": g.get("processed_label", "Label-Printed"), "poll_seconds": g.get("poll_seconds", "60")}
if not cp.has_section("printing"):
    cp["printing"] = {"printer": "Munbyn_RW403B", "margin_in": "0.06", "dry_run": "false"}
if not cp.has_section("confirmation"):
    cp["confirmation"] = {"enabled": "true"}
old = os.umask(0o077)
with open(f, "w") as fh:
    cp.write(fh)
os.umask(old); os.chmod(f, 0o600)
print(f"Saved {f}")
