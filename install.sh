#!/bin/sh
# Install files only. Does not send mail or activate the timer.
set -eu
if [ "$(id -u)" -ne 0 ]; then
    echo "This install must be run as root." >&2
    exit 1
fi
cd "$(dirname "$0")"
python3 -c 'import sys; sys.version_info >= (3,11) or sys.exit("Python 3.11+ required; install a supported Python interpreter"); from zoneinfo import ZoneInfo; ZoneInfo("America/New_York")'
command -v systemctl >/dev/null
install -d -m 0755 /opt/kuma-weekly
install -d -m 0700 /etc/kuma-weekly /var/lib/kuma-weekly
install -m 0755 weekly_report.py /opt/kuma-weekly/weekly_report.py
install -m 0755 configure_timer.py /opt/kuma-weekly/configure_timer.py
install -m 0644 kuma-weekly.service /etc/systemd/system/kuma-weekly.service
install -m 0644 kuma-weekly.timer /opt/kuma-weekly/kuma-weekly.timer
if [ ! -e /etc/kuma-weekly/config.json ]; then
    install -m 0600 config.example.json /etc/kuma-weekly/config.json
else
    echo "Existing config preserved: /etc/kuma-weekly/config.json"
fi
python3 /opt/kuma-weekly/configure_timer.py
systemctl daemon-reload
echo "Installed. Edit /etc/kuma-weekly/config.json, run the no-email test, regenerate the timer, then enable it (see README)."
