#!/usr/bin/env bash
# Install label-autoprint as an always-on systemd user service.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
dest="$HOME/.local/share/label-autoprint"
mkdir -p "$dest" "$HOME/.config/systemd/user"
cp "$here/label_autoprint.py" "$here/setup.py" "$dest/"
cp "$here/label-autoprint.service" "$HOME/.config/systemd/user/"
[ -f "$HOME/.config/label-autoprint/config.ini" ] || python3 "$dest/setup.py"
systemctl --user daemon-reload
systemctl --user enable --now label-autoprint.service
loginctl enable-linger "$USER"   # keep running when nobody is logged in
systemctl --user restart label-autoprint.service
echo "Installed. Logs: journalctl --user -u label-autoprint -f"
