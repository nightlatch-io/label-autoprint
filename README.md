# label-autoprint

Email a shipping label, get it printed. A small always-on Linux service that watches a Gmail inbox for
emails with a trigger word in the subject (default `print`), downloads the attached PDF, crops it to the
label, rotates and scales it to 4x6, and prints it on a thermal label printer through CUPS.

Built for the Munbyn RW403B (see [munbyn-rw403b-linux-driver](https://github.com/nightlatch-io/munbyn-rw403b-linux-driver)),
but works with any CUPS printer that takes 4x6 media.

## How it works

- Gmail announces new mail over IMAP IDLE, so an email is handled within seconds of arriving. As a backup it
  also polls every 60 seconds (at most 2 minutes apart after errors) for unprocessed emails whose subject contains the trigger
  word (whole word, any case: `Print`, `PRINT label`, `Fwd: print`; not `Fingerprint`).
- Renders each PDF page, trims white space, turns landscape labels upright, scales to fit 4x6 at
  203 dpi with a 0.06" margin, and thresholds to pure black and white so barcodes stay crisp.
  Blank pages are skipped. Labels that are already 4x6 go through the same steps.
- Sends the result to the printer with `lp`, then tags the email `Label-Printed` in Gmail (and
  records its Message-ID locally) so nothing prints twice.
- Keeps a copy of each original and converted PDF in `~/.config/label-autoprint-v2/archive/`.
- Emails the sender a confirmation once CUPS reports the print job completed (v2).

Needs only Python 3, Pillow, pycups, Tesseract and poppler's `pdftoppm`. All but Tesseract come with Linux Mint and Ubuntu
desktop installs (`sudo apt install python3-pil python3-cups poppler-utils tesseract-ocr` otherwise).

## Setup

1. Turn on 2-Step Verification for the Gmail account, then create an app password at
   <https://myaccount.google.com/apppasswords>.
2. Run the installer. It asks for the address, trigger word, optional sender allowlist and the app
   password (typed hidden), tests the login, and saves the config to
   `~/.config/label-autoprint-v2/config.ini` with mode 600:

   ```bash
   ./install.sh
   ```

The service runs as a systemd user unit and lingering is enabled so it starts at boot without a login.

## Everyday use

```bash
journalctl --user -u label-autoprint-v2 -f                          # watch the log
python3 ~/.local/share/label-autoprint-v2/label_autoprint.py --preview  # show what would print, change nothing
python3 label_autoprint.py --convert label.pdf                   # convert a PDF to label-4x6.pdf locally
python3 ~/.local/share/label-autoprint-v2/setup.py                  # change settings or password
systemctl --user restart label-autoprint-v2
```

Optional settings in `config.ini`: `allowed_senders` (comma separated; blank lets anyone print),
`poll_seconds`, `processed_label`, and under `[printing]`: `printer` (default `Munbyn_RW403B`),
`margin_in`, `dry_run`.

## Confirmation emails (v2)

- Sent from the same Gmail account over SMTP, usually within seconds of the job finishing. An email with
  several PDFs gets one confirmation, after the last one prints.
- It lists each label's ship-to name and address, so searching Gmail for a customer shows whether their
  label was printed. It replies to the original email with the same subject, so Gmail can keep them in one
  conversation.
- Addresses are read on this computer: from the PDF's text if it has any, otherwise with Tesseract OCR.
  US addresses only. If the ship-to can't be read confidently, the email says so instead of guessing.
- "Completed" is what the printer driver reports to CUPS. It may not notice every paper problem.
- No confirmation is sent if a job was cancelled or failed, or if a PDF was blank.
- Automatic mail (auto-replies, mailing lists, no-reply addresses, the inbox itself) still prints but is
  never answered, and each address gets at most 20 confirmations an hour, so mail loops can't form.
- If sending fails it is retried for 24 hours. Printing never waits for it.
- An email whose subject is just the trigger word but that has no PDF (empty, or only a link) gets a reply
  saying nothing was printed. Same loop protection; these replies count towards the 20 an hour.
- Turn all of these replies off with `enabled = false` under `[confirmation]` in `config.ini`.

v2 installs beside v1 with its own folder, config and service. `./install.sh` switches to v2 and
`./use-v1.sh` switches back; systemd won't run both at once. Tests: `python3 -m unittest`.

## Security note

With no `allowed_senders`, anyone who emails the address with the trigger word can print on your
printer. Only PDF attachments are handled, up to 10 pages and 15 MB each.
