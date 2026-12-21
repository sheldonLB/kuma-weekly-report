# Uptime Kuma Weekly Report

A weekly, read-only reporting job for **Uptime Kuma 2.x with SQLite**, running on Linux with systemd, including Proxmox LXC containers. Reports use neutral defaults and can be configured.

## What it produces

- A single HTML email with overall uptime, composite uptime by tag, and every included monitor's uptime.
- SLA status, week-over-week change, recorded outage minutes, and average response time per monitor. The subject contains the report title and dates.

Overall uptime is the equal-weight average of the available tag composite percentages,
including the Untagged group. Each tag's composite uses `composite_method`. A monitor
with multiple tags contributes to each tag, so it can influence multiple tag scores.
Tags without data are excluded from the average and missing data remains flagged.

Status is `Meets SLA` at or above `target_pct`. Below target, tag composites and the
overall row use `SLA Not Met`; individual monitors use `Needs Review`. Without checks,
status is `N/A`. Partial data is flagged separately; SLA status uses recorded uptime.
WoW remains a percentage-point change even though the email omits the unit suffix.

Outage minutes use retained heartbeat timestamps: DOWN and PENDING status last until
the next heartbeat; UP and MAINTENANCE do not count. Intervals are clipped to the
report boundaries. Both boundary observations must be retained, otherwise minutes
are N/A. This measures observed outages at polling precision, not exact failure times.
Tag totals sum monitor-minutes; overlapping outages on different monitors add together.
The overall duration counts each monitor once, regardless of tags. Incomplete totals
are N/A. Outage minutes appear in the email; the existing CSV schema is preserved.

### Uptime methods

`uptime_method` selects how uptime is calculated:

- `check_ratio` (default): up checks ÷ (up + down checks) from Kuma's hourly
  statistics. Kuma's counters do not separate PENDING from DOWN. Outage minutes are
  calculated as described above.
- `heartbeat_time`: UP seconds ÷ (UP + DOWN seconds) from heartbeat intervals,
  for true downtime: PENDING (retry) is not down. Each heartbeat's status lasts
  until the next heartbeat. Kuma 2 keeps every heartbeat only for about the last
  day and afterwards only status changes (UP↔DOWN, maintenance). Older retries
  that recovered leave no heartbeat and count as UP. Recent PENDING heartbeats
  count toward neither. Downtime runs from the DOWN heartbeat to the recovering
  UP heartbeat. Only hours with `stat_hourly` checks for the monitor count; other
  hours (Kuma stopped, monitor paused) are unobserved, at hourly precision. Rows
  whose observed time is below `min_hour_bucket_coverage_pct` are PARTIAL.
  Outage minutes count DOWN time only, under the same rules, and are N/A without
  a heartbeat at or before the period start. With `check_weighted`, tag
  composites weight by seconds instead of checks. The email notes the method.

Numbers from the two methods are never compared: after switching, WoW shows
`Membership/method changed` until a saved week from the same method exists.
Expect `heartbeat_time` to differ slightly from Kuma's dashboard percentages.

`Avg ms` weights stored hourly ping means by successful checks, matching Kuma's
aggregation. It was previously labeled an estimate because it uses aggregates,
which can have rounding, instead of individual response samples.

## Requirements

- Existing Uptime Kuma **v2.x** using SQLite, with hourly aggregate history.
- Python 3.11+ with standard library, systemd, and IANA timezone data (`tzdata`).
- SMTP server reachable from the machine running the report.
- Read access to Kuma's SQLite database and its WAL/SHM files (if present). Do not change the database's owner, loosen access permissions, or copy just the live .db file to another location: a live WAL database may need its companion files.

## Quick start

### 1. Install

Download and extract this repository, then open the extracted folder in your terminal:

```bash
apt update
apt install -y python3 tzdata
python3 --version
sh install.sh
```

### 2. Configure

```bash
nano /etc/kuma-weekly/config.json
```

Update these values; leave the other settings at their defaults to start:

| Setting | What to enter |
| --- | --- |
| `database` | Your Kuma database path, usually `/opt/uptime-kuma/data/kuma.db`. |
| `smtp.host`, `smtp.port`, `smtp.tls` | Your mail server settings. Usually port `587` with `starttls`. |
| `smtp.from` | An email address your mail server allows you to send from. |
| `smtp.to` | Recipient addresses, for example `["it@example.com"]`. |

If your mail server requires a login, set `smtp.username` and follow [SMTP authentication](#smtp-authentication) below. Otherwise, leave the username blank.

The default reporting timezone is `America/New_York`, with delivery on Sundays at midnight. To change it, see [Schedule and timezone](#schedule-and-timezone).

### 3. Preview and send

Generate a report without sending email:

```bash
python3 /opt/kuma-weekly/weekly_report.py --no-email
ls -lh /var/lib/kuma-weekly/weekly_*
```

Review the generated HTML and CSV for the previous completed Sunday-to-Saturday week. Once the results look right, send the first email:

```bash
systemctl start kuma-weekly.service
```

Check that the email arrived. If it did not, inspect the logs with `journalctl -u kuma-weekly.service -n 50 --no-pager`.

To test SMTP separately, send a short test message to every address in `smtp.to`:

```bash
python3 /opt/kuma-weekly/weekly_report.py --test-email
```

This uses your configured server, TLS, and authentication settings. It does not read
the Kuma database, generate reports, or create send markers, and can be repeated.
The subject ends with `SMTP test`. A successful log means the SMTP server accepted
the message; check the recipient inbox (and spam folder) to confirm delivery.
Use `--test-email` alone, or with `--config` for a different configuration file.

### 4. Schedule

Generate the timer from your configured timezone, then enable it:

```bash
python3 /opt/kuma-weekly/configure_timer.py
systemctl daemon-reload
systemctl enable --now kuma-weekly.timer
systemctl list-timers --all kuma-weekly.timer
```

Reports and cumulative `history.csv` are saved in `/var/lib/kuma-weekly`.

## Optional setup and configuration

### Find your database

If the default database path does not exist:

```bash
find /opt /app /var/lib /root -type f -name 'kuma.db' 2>/dev/null
```

Use the actual path in your config. The service needs read access to the database and its WAL/SHM files; avoid changing ownership or copying only the live `.db` file. The supplied service runs as root. A dedicated service user needs read access to the database and secrets, plus write access to the report directory.

### SMTP authentication

Set `smtp.username` in the config. Keep `smtp.password_file` set to `/etc/kuma-weekly/smtp-password`, then create or edit that file:

```bash
if [ ! -e /etc/kuma-weekly/smtp-password ]; then
    install -m 0600 /dev/null /etc/kuma-weekly/smtp-password
fi
nano /etc/kuma-weekly/smtp-password
```

Enter only the password. Use `starttls` or `ssl` when authenticating; the script refuses to send login credentials over unencrypted SMTP. Passwords belong in this protected file, not in the JSON config.

### Schedule and timezone

Set `timezone` in `/etc/kuma-weekly/config.json`; it controls both reporting boundaries and the generated timer's timezone. After changing it, regenerate and reload the timer:

```bash
python3 /opt/kuma-weekly/configure_timer.py
systemctl daemon-reload
systemctl restart kuma-weekly.timer
```

Timezone changes take effect in the report immediately, but the timer requires the commands above. The repository's `kuma-weekly.timer` is a template containing `@TIMEZONE@`; do not copy it directly into systemd. The installer generates `/etc/systemd/system/kuma-weekly.timer` from it. To change delivery time, edit `OnCalendar` in `/opt/kuma-weekly/kuma-weekly.timer`, keeping `@TIMEZONE@`, then regenerate and reload as above. Reinstalling restores the supplied template.

The reporting week follows the configured timezone, including daylight-saving changes. Week boundaries must align to UTC hours because Kuma's source data uses hourly buckets. The timer catches up after downtime by reporting the latest completed week; older missed weeks require manual backfilling.

To stop scheduled reports:

```bash
systemctl disable --now kuma-weekly.timer
```

### Past weeks and resending

To send this week's data before the week ends:

```bash
python3 /opt/kuma-weekly/weekly_report.py --current-week
```

Add `--no-email` to preview first. The email is labeled "Week to date" and includes
only completed hourly buckets, with the exact cutoff shown. Coverage measures
elapsed hours since Sunday; missing earlier records still produce partial coverage.
Week-over-week changes are withheld. Files use `week_to_date_YYYY-MM-DD` and stay
out of `history.csv`. A separate send marker prevents duplicate sends without
blocking the regular completed-week report. Use `--current-week --resend` to send
an updated snapshot. `--current-week` cannot be combined with `--week-start`.

Choose a Sunday whose reporting week has already ended:

```bash
python3 /opt/kuma-weekly/weekly_report.py --week-start 2026-12-06 --no-email
```

Reports are named by that Sunday date. A successful send creates a `.sent` marker that prevents duplicate emails and preserves the saved snapshot. To deliberately regenerate and resend a week:

```bash
python3 /opt/kuma-weekly/weekly_report.py --week-start 2026-12-06 --resend
```

`--no-email --resend` replaces a saved snapshot without sending. If a send stops after SMTP acceptance or reports refused recipients, check the relay logs before retrying: some recipients may already have received the email.

### Configuration reference

All settings are in `/etc/kuma-weekly/config.json`, initially copied from [config.example.json](config.example.json).

| Field | Meaning |
| --- | --- |
| title | Report heading, plain-text heading, and email subject prefix. Default `Weekly Uptime Report`. |
| kuma_url | Your absolute HTTP/HTTPS Kuma URL, used for the `Login to Uptime Kuma` footer link. Default empty; set it to show the link. |
| branding.organization | Optional organization name above the heading. Default empty. |
| branding.logo_url | Optional absolute HTTPS image URL. Default empty (no logo). |
| branding.accent_color | Heading color as `#RRGGBB`. Default `#172337`. Status colors retain their meaning. |
| branding.footer | Optional plain-text footer in HTML and text reports. Default empty. |
| database | Absolute path to the real Kuma SQLite DB. |
| output_dir | Default `/var/lib/kuma-weekly`. Keep it private; if changed, ensure the directory exists and is writable. |
| timezone | Default `America/New_York`. Used by the report and timer generator; regenerate and reload the timer after changing it. |
| target_pct | Default 99.90%. |
| min_hour_bucket_coverage_pct | Default 100. Rows with missing hourly buckets are flagged PARTIAL and have no WoW delta. SLA status still compares recorded uptime with the target. Can be lowered deliberately if appropriate for long-interval monitoring. |
| composite_method | Within each tag: `equal_monitor` (default) or `check_weighted`. Overall uptime always weights tag composites equally. |
| uptime_method | `check_ratio` (default): Kuma's hourly up/down check counts. `heartbeat_time`: time-weighted from heartbeats, excluding PENDING and maintenance time; see [Uptime methods](#uptime-methods). |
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

## CSV Files

`/var/lib/kuma-weekly/weekly_YYYY-MM-DD.csv` is one period with rows for scopes `overall`, `tag`, and `monitor`. `history.csv` is the cumulative history rebuilt atomically from the weekly CSV files each run. Reruns replace only the selected unsent or explicitly regenerated week instead of appending duplicates.

## Testing and troubleshooting

Run offline regression tests from the extracted package:

```bash
python3 tests.py
```

These use an artificial v2 SQLite schema and mock SMTP. The tests cover DST boundaries, equal/check-weighted composites, overlapping tags, inactive/group exclusion, missing data, duplicate rows, protected source DB access, history and comparisons, and SMTP no-double-send markers.

- "Unsupported Kuma schema": confirm this is the v2 SQLite DB with migration completed.
- "unable to open database file": confirm path and rights for DB directory, WAL and SHM files.
- Locked DB: rerun outside Kuma's maintenance window.
- No email: check `journalctl -u kuma-weekly.service -n 100 --no-pager`, SMTP connectivity, TLS mode, relay authorization and routing. Do not bypass certificate checking.
- Timer not found: regenerate it with `python3 /opt/kuma-weekly/configure_timer.py`, run `systemctl daemon-reload`, validate the schedule with `systemd-analyze calendar 'Sun *-*-* 00:00:00 America/New_York'` (adjust for your timezone and schedule) and check the machine clock/timezone.
- Missing tag or monitor: verify Kuma's current monitor tags and the include-inactive setting.

## License

Licensed under the [MIT License](LICENSE).
