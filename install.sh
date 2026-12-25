#!/usr/bin/env bash
# Switch the laptop to v2. v1's files are left exactly as they are; its service is only stopped.
# To go back:  ./use-v1.sh
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
dest="$HOME/.local/share/label-autoprint-v2"
conf="$HOME/.config/label-autoprint-v2"
v1conf="$HOME/.config/label-autoprint"
python3 -c "import cups, PIL" || { echo "Missing packages: sudo apt install python3-cups python3-pil"; exit 1; }
command -v tesseract >/dev/null || { echo "Missing package: sudo apt install tesseract-ocr"; exit 1; }
mkdir -p "$dest" "$HOME/.config/systemd/user"
mkdir -p -m 700 "$conf"
cp "$here/label_autoprint.py" "$here/confirm.py" "$here/address.py" "$here/watch.py" "$here/setup.py" "$dest/"
cp "$here/label-autoprint-v2.service" "$HOME/.config/systemd/user/"
if [ ! -f "$conf/config.ini" ]; then
  if [ -f "$v1conf/config.ini" ]; then install -m 600 "$v1conf/config.ini" "$conf/config.ini"
  else python3 "$dest/setup.py"; fi
fi
systemctl --user daemon-reload
systemctl --user disable --now label-autoprint.service 2>/dev/null || true
# v1 is stopped now, so its list of printed emails is final. Gmail's Label-Printed tag guards this too.
# Merged, so updating v2 never loses its own list.
python3 - "$v1conf/printed.json" "$conf/printed.json" <<'PY'
import json, pathlib, sys
old, new = map(pathlib.Path, sys.argv[1:])
ids = set()
for f in (old, new):
    if f.exists():
        ids |= set(json.loads(f.read_text()))
new.write_text(json.dumps(sorted(ids)))
PY
systemctl --user enable label-autoprint-v2.service
systemctl --user restart label-autoprint-v2.service
loginctl enable-linger "$USER"
echo "v2 is running. Logs: journalctl --user -u label-autoprint-v2 -f"
