#!/usr/bin/env bash
# Go back to v1. Emails v2 printed carry the Gmail tag Label-Printed, so v1 won't print them again.
set -euo pipefail
systemctl --user disable --now label-autoprint-v2.service
systemctl --user enable --now label-autoprint.service
echo "v1 is running again."
