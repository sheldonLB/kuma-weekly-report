# Uptime Kuma Weekly Report

A weekly, read-only reporting job for **Uptime Kuma 2.x with SQLite**, running on Linux with systemd, including Proxmox LXC containers. Reports use neutral defaults and can be branded through configuration. Version 1 of this reporting automation intentionally does **not** archive or process raw heartbeats or override pending/maintenance behavior.

## What it produces

- A single HTML email with overall uptime, composite uptime by tag, and every included monitor's uptime.
- Recorded up/down check counts, hour-bucket coverage, target status, week-over-week change (percentage points), and estimated average response time per monitor.
- CSV attachment with those metrics plus previous uptime, min/max recorded response time (when available), stable monitor/tag keys, and membership and quality fields.
- A dated local HTML preview and CSV, plus cumulative `history.csv` for Power BI or Excel.
- Multi-tag monitors contribute once to each applicable tag and exactly once to overall. Untagged monitors are grouped under Untagged.

No other platforms, Python packages, or Uptime Kuma credentials are required.

## Requirements

- Existing Uptime Kuma **v2.x** using SQLite, with hourly aggregate history.
- Python 3.11+ with standard library, systemd, and IANA timezone data (`tzdata`). CI tests Python 3.11 and the latest stable Python 3.
- SMTP relay reachable from LXC.
- Read access to Kuma's SQLite database and its WAL/SHM files (if present). Do not change the database's owner, loosen access permissions, or copy just the live .db file to another location: a live WAL database may need its companion files.

The package uses only `monitor`, `monitor_tag`, `tag`, and `stat_hourly` tables. It opens the source with SQLite URI `mode=ro`, applies `PRAGMA query_only=ON`, uses a short read transaction, then closes it before rendering or sending mail. It never modifies the Kuma database. This internal schema is not a stable public API; rerun the dry run after Kuma updates. The installer runs as root inside the LXC; by default the one-shot systemd service also runs as root so it can read the local database. If you prefer a dedicated service user, configure a systemd drop-in with `User=` and grant only the needed file/directory access, plus private read access to configuration/password and write access to report state. Avoid exposing reports or SMTP secrets to other users.

## 1. Install inside the LXC

Transfer and extract the ZIP archive **inside your Uptime Kuma LXC**, not on the Proxmox host. Run these commands in the extracted directory, using root or prefixing privileged commands with `sudo`.

On Debian/Ubuntu, install Python and timezone support from the distribution repositories:

```bash
apt update
apt install -y python3 tzdata unzip
python3 --version
```

Confirm `python3` is version 3.11 or newer. Older Ubuntu/Debian releases may ship an older Python; upgrade the operating system or provide a supported interpreter before installing. The installer and service both use `python3` (`/usr/bin/python3` in the supplied service).

Find the real SQLite database if the example path does not exist:

```bash
find /opt /app /var/lib /root -type f -name 'kuma.db' 2>/dev/null
```

Typical LXC installation: `/opt/uptime-kuma/data/kuma.db`. Use your actual path.

```bash
cd kuma-weekly-report
sh install.sh
nano /etc/kuma-weekly/config.json
```

The installer copies the script and units, preserves an existing configuration, reloads systemd, and **does not** enable a schedule or send email. Review the files before running.

## 2. Configure the report and SMTP

Edit `/etc/kuma-weekly/config.json` (created from config.example.json):

| Field | Meaning |
| --- | --- |
| title | Report heading, plain-text heading, and email subject prefix. Default `Weekly Uptime Report`. |
| branding.organization | Optional organization name above the heading. Default empty. |
| branding.logo_url | Optional absolute HTTPS image URL. Default empty (no logo). |
| branding.accent_color | Heading color as `#RRGGBB`. Default `#172337`. Status colors retain their meaning. |
| branding.footer | Optional plain-text footer in HTML and text reports. Default empty. |
| database | Absolute path to the real Kuma SQLite DB. |
| output_dir | Default `/var/lib/kuma-weekly`. Keep it private; if changed, ensure the directory exists and is writable. |
| timezone | `America/New_York`. Changing this requires adjusting timer timezone too. |
| target_pct | Default 99.90%. |
| min_hour_bucket_coverage_pct | Default 100. Rows with missing hourly buckets are flagged PARTIAL, with no pass/fail or WoW delta. Can be lowered deliberately if appropriate for long-interval monitoring. |
| composite_method | `equal_monitor` recommended, or `check_weighted`. |
| tag_grouping | `name` groups by Kuma tag definition; `name_value` splits each tag into its assigned values. |
| include_inactive_with_data | true: include monitors currently inactive if they recorded checks in the requested week. False: active monitors only. |
| smtp.host, port | Your relay hostname/IP and TCP port. |
| smtp.tls | `starttls` (typically 587 or configured relay port), `ssl` (typically 465), or `none` for a trusted internal relay with no authentication. TLS validates certificates. |
| smtp.from, smtp.to | Authorized sender and recipient list. |
| smtp.username | Leave blank for an IP-authorized relay. Otherwise enter username. |
| smtp.password_file | If authenticating, file path or omit to use KUMA_SMTP_PASSWORD. Do not store passwords in the JSON or the unit. |

### Branding

Set these fields in your config to customize the HTML preview, email, and plain-text alternative without changing Python code:

```json
"title": "Weekly Service Health",
"branding": {
  "organization": "Example Organization",
  "logo_url": "https://example.com/logo.png",
  "accent_color": "#2457A7",
  "footer": "Prepared by the Operations team."
}
```

All branding fields are optional. Existing configurations with only `title` continue to work. Text is escaped in HTML; the footer accepts plain text, not HTML. Use a publicly reachable HTTPS logo without credentials; email clients may block remote images. The report generator does not download the logo. Your SMTP `from` value can include a display name, such as `Example Operations <uptime@example.com>`.

Branding changes apply when a report is generated. Already-sent snapshots remain preserved unless you explicitly use `--resend`. Monitor/tag names still come from your Kuma database.

### SMTP

Example unauthenticated SMTP relay (edit with your actual values):

```json
"smtp": {
  "host": "smtp.yourdomain.example",
  "port": 25,
  "tls": "starttls",
  "from": "uptime@yourdomain.example",
  "to": ["it@yourdomain.example"],
  "username": ""
}
```

For authenticated SMTP, create a protected password file interactively:

```bash
if [ ! -e /etc/kuma-weekly/smtp-password ]; then
    install -m 0600 /dev/null /etc/kuma-weekly/smtp-password
fi
nano /etc/kuma-weekly/smtp-password
```

Enter only the password. Set the `username` and `password_file` fields in config. An existing password file should not be overwritten by the install command above; just edit it with nano instead. The script will not authenticate over unencrypted SMTP. Use the actual sender/recipient addresses and relay configuration rather than the examples. Never put secrets into shared screenshots, shell command arguments, or email. The package does not include SMTP credentials.

## 3. Run a dry test (no email)

```bash
python3 /opt/kuma-weekly/weekly_report.py --no-email
ls -lh /var/lib/kuma-weekly
```

Review the latest `weekly_YYYY-MM-DD.html` and CSV. They are named by the local **Sunday start date**. Transfer them to your workstation securely if you want to preview the HTML in a browser. For a specific prior week:

```bash
python3 /opt/kuma-weekly/weekly_report.py --week-start 2026-12-06 --no-email
```

Use a Sunday date that has already completed. Default is the most recent complete Sunday–Saturday week in the configured timezone (`America/New_York` by default). Check the result against a few Kuma monitors before scheduling (Kuma's UI may show a rolling period rather than the exact calendar week).

### Send the first real email

```bash
systemctl start kuma-weekly.service
journalctl -u kuma-weekly.service -n 50 --no-pager
```

The first successful send creates a local .sent marker. Subsequent runs for that week preserve the sent report and avoid duplicate emails. To deliberately regenerate and send a past week again:

```bash
python3 /opt/kuma-weekly/weekly_report.py --week-start 2026-12-06 --resend
```

Use `--no-email --resend` only if you intentionally want to replace a saved snapshot without sending. SMTP acceptance is not an inbox-delivery guarantee. If the process stops just after SMTP acceptance or reports that some recipients were refused, inspect relay logs and recipients before retrying; a local marker cannot provide exactly-once email delivery in that situation.

## 4. Enable the weekly schedule

```bash
systemctl enable --now kuma-weekly.timer
systemctl list-timers --all kuma-weekly.timer
systemctl status kuma-weekly.timer
systemd-analyze calendar 'Sun *-*-* 08:00:00 America/New_York'
```

The supplied timer runs **Sunday at 8:00 AM America/New_York**, independently of the machine's default timezone. If you change the report timezone, update `OnCalendar` in the timer to match. The selected interval is [previous Sunday 00:00, current Sunday 00:00), end exclusive. A daylight-saving week can contain 167 or 169 actual hours instead of 168. All comparisons use UTC Unix timestamps for the configured calendar boundaries. Timezones must have week boundaries aligned to UTC hours because the source data uses hourly buckets.

A persistent timer can catch up after downtime. If the LXC is down for more than one reporting week, it runs the latest completed week on restart; explicitly backfill any additional missed weeks while hourly data still exists. The timer never sends a rolling 168-hour report.

Change delivery time by editing `/etc/systemd/system/kuma-weekly.timer` and running:

```bash
systemctl daemon-reload
systemctl restart kuma-weekly.timer
```

Disable automation (without deleting history):

```bash
systemctl disable --now kuma-weekly.timer
```

## Calculation policy and limitations

- **Individual uptime** = 100 × sum of native hourly up counters / sum of native hourly up + down counters. This is check-based, not a measurement of exact outage duration. Native Kuma aggregation determines how each recorded status is counted. No separate raw-heartbeat, pending, maintenance, or incident handling is implemented. This can differ from an uptime calculation based on wall-clock duration.
- **Composite (default)** = arithmetic mean of monitor uptime percentages that have recorded checks; a 20-second monitor does not dominate a 60-second monitor. Alternatively, `check_weighted` uses total up checks / total recorded checks, which gives more weight to more frequently checked monitors.
- **Monitoring coverage** is the percentage of expected hourly buckets containing one or more recorded native checks (or total monitor-hours for composites). It is not complete heartbeat coverage or proof of continuous monitoring within any hour. A newly added, paused, or history-pruned monitor may be PARTIAL. Long-interval monitors may also legitimately have missing hourly buckets. No data is N/A, never 100%. Composite values with partial data are shown but flagged, not passed against target.
- **Tags** are read automatically from the current configuration at report generation. Monitor/tag membership as it existed in previous weeks cannot be reconstructed from the current database. Saved weekly reports preserve the membership used at generation time. Deleted monitors are not recoverable from current metadata. Group monitors are excluded to avoid double-counting child monitors.
- **Week over week** = current percentage minus last week's percentage (percentage points). It uses the saved prior weekly CSV if available; on first run it reconstructs the previous period from hourly data using current monitor/tag configuration and labels that comparison. Deltas are withheld if data quality is PARTIAL/NO DATA, composite membership changes, or aggregation method changes.
- **Average latency** is an estimate from the hourly ping averages weighted by each hour's native up count. Min/max are native hourly values, if present. Latency across different monitor types isn't averaged into tag or overall scores.
- **Exact downtime minutes and incident counts are intentionally not reported**. They require raw transitions or an independent time-series collector and are outside this first reporting version. Down checks are counts, not minutes or incidents.
- **History retention:** set Kuma's history settings to retain hourly statistics for at least 15 days if you want the initial report to compare to the preceding week (more for manual backfills). The existing hourly history must actually be present; increasing retention now cannot restore data already pruned. Later week-over-week comparisons use saved reports. A duplicate/malformed aggregate row or incompatible schema stops the job with a clear error instead of silently calculating a bad score. No rows result in an explicit N/A email, not a false healthy score.

Relevant upstream background:
- https://github.com/louislam/uptime-kuma/issues/4500
- https://github.com/louislam/uptime-kuma/issues/5357
- https://github.com/louislam/uptime-kuma/issues/5949

## CSVs and Power BI

`/var/lib/kuma-weekly/weekly_YYYY-MM-DD.csv` is one period with rows for scopes `overall`, `tag`, and `monitor`. `history.csv` is the cumulative history rebuilt atomically from the weekly CSV files each run. Reruns replace only the selected unsent or explicitly regenerated week instead of appending duplicates.

Use **scope + key + week_start** as the logical grain. Filter scope to avoid adding tag totals and overall rows together (monitor tag membership overlaps). `uptime_pct` is in 0–100 units; if formatted as a percentage in Power BI, divide by 100 first. `change_pp` is already in percentage points; don't divide it before displaying as pp. Empty cells indicate unavailable values. CSV names and tag labels beginning with spreadsheet formula characters are prefixed with an apostrophe for safety. For Power BI, copy `history.csv` to a protected reporting location or ingest it via your approved file transfer/refresh process; back up the output folder. No automatic history deletion is configured.

## Testing and troubleshooting

Run offline regression tests from the extracted package:

```bash
python3 tests.py
```

These use an artificial v2 SQLite schema and mock SMTP, not your production database. The tests cover DST boundaries, equal/check-weighted composites, overlapping tags, inactive/group exclusion, missing data, duplicate rows, protected source DB access, history and comparisons, and SMTP no-double-send markers. Actual DB schema and relay delivery must be verified in your LXC.

- "Unsupported Kuma schema": confirm this is the v2 SQLite DB with migration completed.
- "unable to open database file": confirm path and rights for DB directory, WAL and SHM files.
- Locked DB: rerun outside Kuma's maintenance window; do not modify journal settings or run destructive database commands. 
- No email: check `journalctl -u kuma-weekly.service -n 100 --no-pager`, SMTP connectivity, TLS mode, relay authorization and routing. Do not bypass certificate checking.
- Timer not found: run `systemctl daemon-reload`, validate the calendar expression as above and check the LXC clock/timezone.
- Missing tag or monitor: verify Kuma's current monitor tags and the include-inactive setting.

## Preparing a public repository

Keep deployment configuration, SMTP password files, real databases, and generated reports private. The included `.gitignore` excludes common local files; it does not remove files already tracked by Git or redact commit history. Share only synthetic monitor data when reporting issues.

The offline test suite runs with `python3 tests.py` on Linux. It uses temporary databases and mocked SMTP and does not require a live Kuma instance. CI runs the suite and checks installer shell syntax using Python 3.11 and the latest stable Python 3 (`3.x`) on `ubuntu-latest`. CI does not start systemd or verify installation against a live Kuma instance.

CI follows GitHub's current `ubuntu-latest` image. With `check-latest: true`, it picks up Python 3.11 patch updates and new stable Python 3 releases automatically. The minimum supported Python version is 3.11; Python 3.10 and older are not supported.

This is an independent reporting utility for Uptime Kuma; references to the upstream project describe compatibility.

## License

Licensed under the [MIT License](LICENSE).
