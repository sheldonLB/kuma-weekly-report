#!/usr/bin/env python3
import sys

if sys.version_info < (3, 11):
    raise SystemExit("Python 3.11+ required")

import argparse
import csv
import fcntl
import html
import io
import json
import logging
import math
import os
import re
import smtplib
import sqlite3
import ssl
import tempfile
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

LOG = logging.getLogger("kuma-weekly")
VERSION = "1.0"
FIELDS = [
    "week_start", "week_end", "timezone", "start_utc", "end_utc_exclusive",
    "scope", "key", "name", "monitor_id", "monitor_type", "active_now", "tags",
    "monitor_count", "monitors_with_data", "uptime_pct", "previous_uptime_pct",
    "change_pp", "comparison_basis", "target_pct", "quality", "target_status",
    "up_checks", "down_checks", "total_checks", "hours_with_data",
    "expected_monitor_hours", "hour_bucket_coverage_pct", "avg_response_ms_est",
    "min_response_ms", "max_response_ms", "composite_method", "generated_utc",
]

def load_config(path):
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    for key in ("database", "output_dir"):
        if not cfg.get(key) or not Path(cfg[key]).is_absolute():
            raise ValueError(f"{key} must be an absolute path")
    cfg.setdefault("timezone", "America/New_York")
    ZoneInfo(cfg["timezone"])
    cfg.setdefault("target_pct", 99.9)
    cfg.setdefault("min_hour_bucket_coverage_pct", 100)
    for key in ("target_pct", "min_hour_bucket_coverage_pct"):
        if not 0 <= float(cfg[key]) <= 100:
            raise ValueError(f"{key} must be between 0 and 100")
        cfg[key] = float(cfg[key])
    cfg.setdefault("composite_method", "equal_monitor")
    if cfg["composite_method"] not in ("equal_monitor", "check_weighted"):
        raise ValueError("composite_method must be equal_monitor or check_weighted")
    cfg.setdefault("uptime_method", "check_ratio")
    if cfg["uptime_method"] not in ("check_ratio", "heartbeat_time"):
        raise ValueError("uptime_method must be check_ratio or heartbeat_time")
    cfg.setdefault("tag_grouping", "name")
    if cfg["tag_grouping"] not in ("name", "name_value"):
        raise ValueError("tag_grouping must be name or name_value")
    cfg.setdefault("include_inactive_with_data", True)
    cfg.setdefault("title", "Weekly Uptime Report")
    cfg.setdefault("kuma_url", "")
    if not isinstance(cfg["kuma_url"], str):
        raise ValueError("kuma_url must be an HTTP or HTTPS URL")
    if cfg["kuma_url"]:
        link = urlsplit(cfg["kuma_url"])
        if (link.scheme not in ("http", "https") or not link.hostname
                or link.username is not None or link.password is not None
                or any(c.isspace() for c in cfg["kuma_url"])):
            raise ValueError("kuma_url must be an absolute HTTP or HTTPS URL without credentials or whitespace")
    if not isinstance(cfg["title"], str) or not cfg["title"].strip() or any(c in cfg["title"] for c in "\r\n"):
        raise ValueError("title must be non-empty text without line breaks")
    branding = cfg.setdefault("branding", {})
    if not isinstance(branding, dict):
        raise ValueError("branding must be an object")
    for key, default in (("organization", ""), ("logo_url", ""),
                         ("accent_color", "#172337"), ("footer", "")):
        branding.setdefault(key, default)
        if not isinstance(branding[key], str):
            raise ValueError(f"branding.{key} must be text")
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", branding["accent_color"]):
        raise ValueError("branding.accent_color must be a six-digit hex color (#RRGGBB)")
    if branding["logo_url"]:
        logo = urlsplit(branding["logo_url"])
        if (logo.scheme != "https" or not logo.hostname or logo.username is not None
                or logo.password is not None or any(c.isspace() for c in branding["logo_url"])):
            raise ValueError("branding.logo_url must be an absolute HTTPS URL without credentials or whitespace")
    cfg.setdefault("smtp", {})
    cfg.setdefault("attach_csv", False)
    if not isinstance(cfg["attach_csv"], bool):
        raise ValueError("attach_csv must be a boolean")
    return cfg

def period(cfg, start=None, now=None, current_week=False):
    tz = ZoneInfo(cfg["timezone"])
    current = (now or datetime.now(timezone.utc)).astimezone(tz)
    if start is None:
        sunday = current.date() - timedelta(days=(current.weekday() + 1) % 7)
        start = sunday if current_week else sunday - timedelta(days=7)
    if start.weekday() != 6:
        raise ValueError("--week-start must be a Sunday (YYYY-MM-DD)")
    end = start + timedelta(days=7)
    s = datetime.combine(start, time.min, tz)
    e = datetime.combine(end, time.min, tz)
    if e > current and not current_week:
        raise ValueError("Reporting week has not ended")
    a, b = int(s.timestamp()), int(e.timestamp())
    if a % 3600 or b % 3600:
        raise ValueError("Timezone boundaries must align to UTC hours for stat_hourly")
    if current_week:
        b = int(current.timestamp()) // 3600 * 3600
        if b <= a:
            raise ValueError("No completed hourly buckets in the current week yet")
        end = datetime.fromtimestamp(b-1, tz).date() + timedelta(days=1)
    return {"start": start, "end": end, "a": a, "b": b, "hours": (b-a)//3600,
            "current_week": current_week,
            "timezone": cfg["timezone"]}

def connect_readonly(path):
    p = Path(path).resolve(strict=True)
    conn = sqlite3.connect(p.as_uri() + "?mode=ro", uri=True, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn

def columns(conn, table):
    # Only called with fixed table names.
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}

def check_schema(conn):
    requirements = {
        "monitor": {"id", "name", "type", "active"},
        "stat_hourly": {"monitor_id", "timestamp", "up", "down"},
        "monitor_tag": {"monitor_id", "tag_id"},
        "tag": {"id", "name"},
    }
    for table, needed in requirements.items():
        missing = needed - columns(conn, table)
        if missing:
            raise ValueError(f"Unsupported Kuma schema: {table} missing {', '.join(sorted(missing))}. Requires Kuma v2 SQLite hourly statistics.")
    return columns(conn, "stat_hourly"), columns(conn, "monitor_tag")

def read_source(cfg, periods):
    """Read metadata, hourly aggregates, and heartbeat intervals in one snapshot."""
    result = {}
    with closing(connect_readonly(cfg["database"])) as conn:
        conn.execute("BEGIN")
        stat_cols, mt_cols = check_schema(conn)
        heartbeat_time = cfg["uptime_method"] == "heartbeat_time"
        if heartbeat_time and not {"monitor_id", "time", "status"}.issubset(columns(conn, "heartbeat")):
            raise ValueError("uptime_method heartbeat_time requires the Kuma heartbeat table")
        mon_cols = columns(conn, "monitor")
        intervals = ", ".join(f'"{c}" AS {c}' if c in mon_cols else f"NULL AS {c}"
                              for c in ("interval", "retry_interval"))
        monitors = {r["id"]: dict(r) for r in conn.execute(
            f"SELECT id, name, type, active, {intervals} FROM monitor WHERE type <> 'group'")}
        tags = defaultdict(list)
        value = "mt.value" if "value" in mt_cols else "NULL"
        for r in conn.execute(f"""SELECT mt.monitor_id, t.id, t.name, {value} AS value
                    FROM monitor_tag mt JOIN tag t ON mt.tag_id=t.id
                    ORDER BY t.name, t.id"""):
            if r["monitor_id"] in monitors:
                tags[r["monitor_id"]].append((r["id"], str(r["name"]), str(r["value"] or "")))
        for mid, m in monitors.items():
            m["tags"] = sorted(set(tags[mid]), key=lambda t:(t[1].casefold(), t[2], t[0]))
        pfields = [col if col in stat_cols else f"NULL AS {col}" for col in ("ping","ping_min","ping_max")]
        for p in periods:
            stats = defaultdict(list)
            seen = set()
            query = f"""SELECT monitor_id, timestamp, up, down, {', '.join(pfields)}
                     FROM stat_hourly WHERE timestamp >= ? AND timestamp < ?
                     ORDER BY monitor_id, timestamp"""
            for r in conn.execute(query, (p["a"],p["b"])):
                mid, ts = r["monitor_id"], r["timestamp"]
                if mid not in monitors:
                    continue
                if not isinstance(ts, int) or ts % 3600:
                    raise ValueError("Unexpected stat_hourly timestamp; expected UTC Unix seconds on an hour boundary")
                if (mid, ts) in seen:
                    raise ValueError(f"Duplicate hourly statistics for monitor {mid}, timestamp {ts}; investigate Kuma database before reporting")
                seen.add((mid, ts))
                if any(not isinstance(r[k], int) or r[k] < 0 for k in ("up","down")):
                    raise ValueError(f"Invalid up/down counters for monitor {mid}, timestamp {ts}")
                if r["up"] + r["down"] > 0:
                    stats[mid].append(dict(r))
            result[p["start"]] = stats
            for mid, monitor in monitors.items():
                if heartbeat_time:
                    hb = read_heartbeat_time(conn, mid, p, max_gap(monitor))
                    monitor.setdefault("heartbeat", {})[p["start"]] = hb
                    outage = hb["down"] / 60 if hb and hb["retained"] else None
                else:
                    outage = read_outage_minutes(conn, mid, p)
                monitor.setdefault("outage_minutes", {})[p["start"]] = outage
        conn.rollback()
    return monitors, result


GAP_FACTOR = 3

def max_gap(monitor):
    """Longest a heartbeat's status is trusted to hold: GAP_FACTOR check intervals."""
    seconds = [v for v in (monitor.get("interval"), monitor.get("retry_interval"))
               if isinstance(v, (int, float)) and v > 0]
    return GAP_FACTOR * max(seconds) if seconds else None


def read_heartbeat_time(conn, monitor_id, p, gap=None):
    """Seconds spent in each status during the period, from heartbeat intervals.

    A heartbeat's status holds until the next heartbeat, but for at most `gap`
    seconds; longer silences (Kuma stopped, monitor paused) count as unobserved.
    `retained` is True when a heartbeat at or before the period start exists.
    """
    def stamp(ts):
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.000000")
    def timestamp(value):
        return datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp()
    start, end = stamp(p["a"]), stamp(p["b"])
    previous = conn.execute("""SELECT time, status FROM heartbeat
        WHERE monitor_id=? AND time<=? ORDER BY time DESC LIMIT 1""", (monitor_id, start)).fetchone()
    beats = ([previous] if previous else []) + conn.execute("""SELECT time, status FROM heartbeat
        WHERE monitor_id=? AND time>? AND time<? ORDER BY time""", (monitor_id, start, end)).fetchall()
    if not beats:
        return None
    totals = {0: 0.0, 1: 0.0, 2: 0.0, 3: 0.0}
    times = [timestamp(b["time"]) for b in beats] + [p["b"]]
    for beat, t, following in zip(beats, times, times[1:]):
        if beat["status"] not in totals:
            return None
        stop = min(following, t + gap) if gap else following
        totals[beat["status"]] += max(0.0, min(stop, p["b"]) - max(t, p["a"]))
    return dict(down=totals[0], up=totals[1], pending=totals[2], maintenance=totals[3],
                retained=previous is not None)


def read_outage_minutes(conn, monitor_id, p):
    """Sum observed DOWN/PENDING intervals; never extrapolate missing history.

    A heartbeat's status holds until the next heartbeat. Maintenance is excluded.
    Require a heartbeat on either side of the period to establish full retention.
    """
    if not {"monitor_id", "time", "status"}.issubset(columns(conn, "heartbeat")):
        return None
    start = datetime.fromtimestamp(p["a"], timezone.utc).strftime("%Y-%m-%d %H:%M:%S.000000")
    previous = conn.execute("""SELECT time, status FROM heartbeat
        WHERE monitor_id=? AND time<=? ORDER BY time DESC LIMIT 1""", (monitor_id,start)).fetchone()
    if previous is None:
        return None
    def timestamp(value):
        return datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp()
    last_time, last_status = timestamp(previous["time"]), previous["status"]
    seconds = 0.0
    following = conn.execute("""SELECT time, status FROM heartbeat
        WHERE monitor_id=? AND time>? ORDER BY time""", (monitor_id,start))
    for beat in following:
        current = timestamp(beat["time"])
        if last_status not in (0, 1, 2, 3):
            return None
        if last_status in (0, 2):
            seconds += max(0, min(current,p["b"]) - max(last_time,p["a"]))
        if current >= p["b"]:
            return seconds / 60
        last_time, last_status = current, beat["status"]
    return None

def percent(num, denom):
    return 100.0 * num / denom if denom else None

def number(x):
    return float(x) if x is not None and math.isfinite(float(x)) and float(x) >= 0 else None

def method_label(cfg):
    """Composite method signature; distinct per uptime method so WoW deltas never mix them."""
    suffix = "" if cfg["uptime_method"] == "check_ratio" else "+" + cfg["uptime_method"]
    return cfg["composite_method"] + suffix

def monitor_row(m, records, p, cfg):
    row = check_ratio_row(m, records, p)
    if cfg["uptime_method"] == "heartbeat_time":
        # PENDING and MAINTENANCE time is observed but excluded from uptime.
        hb = m.get("heartbeat", {}).get(p["start"]) or dict(up=0.0, down=0.0, pending=0.0, maintenance=0.0)
        observed = hb["up"] + hb["down"] + hb["pending"] + hb["maintenance"]
        row.update(uptime_pct=percent(hb["up"], hb["up"] + hb["down"]),
                   monitors_with_data=int(bool(hb["up"] + hb["down"])),
                   up_seconds=hb["up"], down_seconds=hb["down"],
                   observed_seconds=observed, expected_seconds=p["b"] - p["a"],
                   heartbeat_coverage_pct=percent(observed, p["b"] - p["a"]),
                   composite_method="heartbeat_time")
    return row

def check_ratio_row(m, records, p):
    up, down = sum(r["up"] for r in records), sum(r["down"] for r in records)
    # Combine native hourly ping means weighted by successful native checks.
    ping = [(number(r["ping"]),r["up"]) for r in records if r["up"]>0 and r["ping"] is not None]
    ping = [(v,n) for v,n in ping if v is not None]
    lows = [number(r["ping_min"]) for r in records if r["up"] > 0 and r["ping_min"] is not None]
    highs = [number(r["ping_max"]) for r in records if r["up"] > 0 and r["ping_max"] is not None]
    lows, highs = [v for v in lows if v is not None], [v for v in highs if v is not None]
    return dict(scope="monitor", key=f"monitor:{m['id']}", name=m["name"], monitor_id=m["id"],
                monitor_type=m["type"], active_now=bool(m["active"]),
                tags="; ".join(sorted({name + (f": {val}" if val else "") for _,name,val in m["tags"]})),
                monitor_count=1, monitors_with_data=int(bool(up+down)), uptime_pct=percent(up,up+down),
                up_checks=up, down_checks=down,total_checks=up+down, hours_with_data=len(records),
                expected_monitor_hours=p["hours"], hour_bucket_coverage_pct=percent(len(records),p["hours"]),
                avg_response_ms_est=(sum(v*n for v,n in ping)/sum(n for _,n in ping)) if ping else None,
                min_response_ms=min(lows) if lows else None, max_response_ms=max(highs) if highs else None,
                outage_minutes=m.get("outage_minutes", {}).get(p["start"]),
                composite_method="native_check_ratio", members=(m["id"],))

def composite(rows, scope, key, name, cfg):
    u, d = sum(r["up_checks"] for r in rows),sum(r["down_checks"] for r in rows)
    scores = [r["uptime_pct"] for r in rows if r["uptime_pct"] is not None]
    hours = sum(r["hours_with_data"] for r in rows)
    expected = sum(r["expected_monitor_hours"] for r in rows)
    extra = {}
    if cfg["uptime_method"] == "heartbeat_time":
        us, ds = sum(r["up_seconds"] for r in rows), sum(r["down_seconds"] for r in rows)
        weighted = percent(us, us+ds)
        extra["heartbeat_coverage_pct"] = percent(sum(r["observed_seconds"] for r in rows),
                                                  sum(r["expected_seconds"] for r in rows))
    else:
        weighted = percent(u,u+d)
    score = (sum(scores)/len(scores) if scores else None) if cfg["composite_method"] == "equal_monitor" else weighted
    return dict(scope=scope,key=key,name=name,monitor_count=len(rows),monitors_with_data=len(scores),
                uptime_pct=score, up_checks=u,down_checks=d,total_checks=u+d,hours_with_data=hours,
                expected_monitor_hours=expected,hour_bucket_coverage_pct=percent(hours,expected),
                outage_minutes=(sum(r["outage_minutes"] for r in rows)
                                if rows and all(r["outage_minutes"] is not None for r in rows) else None),
                composite_method=method_label(cfg),members=tuple(sorted(r["monitor_id"] for r in rows)),
                **extra)

def make_rows(cfg, p, monitors, stats):
    individual, tagged, tag_names = [], defaultdict(list), {}
    for mid,m in monitors.items():
        records = stats.get(mid, [])
        if not m["active"] and (not cfg["include_inactive_with_data"] or not records):
            continue
        row = monitor_row(m, records, p, cfg)
        individual.append(row)
        groups = {}
        for tid,name,value in m["tags"]:
            key = f"tag:{tid}"
            if cfg["tag_grouping"] == "name_value":
                key += ":" + json.dumps(value, ensure_ascii=False)
                name += f": {value}" if value else ": (no value)"
            groups[key] = name
        if not groups:
            groups["tag:untagged"] = "Untagged"
        for key,name in groups.items():
            tagged[key].append(row)
            tag_names[key] = name
    overall = composite(individual,"overall","overall","Overall",cfg)
    groups = [composite(rows,"tag",k,tag_names[k],cfg) for k,rows in tagged.items()]
    tag_scores = [r["uptime_pct"] for r in groups if r["uptime_pct"] is not None]
    overall["uptime_pct"] = sum(tag_scores)/len(tag_scores) if tag_scores else None
    # Include tag membership in the method signature to withhold incomparable deltas.
    overall["composite_method"] = "equal_tag:" + method_label(cfg) + ":" + json.dumps(
        sorted((r["key"],r["members"]) for r in groups), separators=(",", ":"))
    output = [overall] + sorted(groups,key=lambda r:r["name"].casefold()) + sorted(individual,key=lambda r:str(r["name"]).casefold())
    for r in output:
        coverage = r["hour_bucket_coverage_pct"]
        if "heartbeat_coverage_pct" in r:
            hb = r["heartbeat_coverage_pct"]
            coverage = None if coverage is None or hb is None else min(coverage, hb)
        if r["uptime_pct"] is None:
            r["quality"],r["target_status"] = "NO DATA","N/A"
        elif r["monitors_with_data"] != r["monitor_count"] or coverage is None or coverage < cfg["min_hour_bucket_coverage_pct"]:
            r["quality"] = "PARTIAL"
        else:
            r["quality"] = "OK"
        if r["uptime_pct"] is not None:
            below_target = "Needs Review" if r["scope"] == "monitor" else "SLA Not Met"
            r["target_status"] = "Meets SLA" if r["uptime_pct"] >= cfg["target_pct"] else below_target
        r.update(week_start=p["start"].isoformat(),week_end=(p["end"]-timedelta(days=1)).isoformat(),
                 timezone=p["timezone"],start_utc=datetime.fromtimestamp(p["a"],timezone.utc).isoformat(),
                 end_utc_exclusive=datetime.fromtimestamp(p["b"],timezone.utc).isoformat(),
                 target_pct=cfg["target_pct"],generated_utc=datetime.now(timezone.utc).isoformat())
    return output

def read_previous(folder, p):
    path = folder / f"weekly_{p['start'].isoformat()}.csv"
    if not path.exists():
        return None
    with path.open(newline="",encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        if not {"key","uptime_pct","quality","composite_method","member_ids","timezone","week_start","week_end"}.issubset(reader.fieldnames or []):
            raise ValueError(f"Previous report format not recognized: {path}")
        rows = list(reader)
        if any(r["week_start"] != p["start"].isoformat()
               or r["week_end"] != (p["end"]-timedelta(days=1)).isoformat()
               or r["timezone"] != p["timezone"] for r in rows):
            raise ValueError(f"Previous report period/timezone mismatch: {path}")
        return {r["key"]:r for r in rows}

def member_ids(r):
    return r.get("member_ids") if "member_ids" in r else ";".join(str(i) for i in r["members"])

def compare(rows, previous, basis):
    for r in rows:
        prv = previous.get(r["key"])
        r.update(previous_uptime_pct=None,change_pp=None,comparison_basis="No prior data")
        if prv is None or prv.get("uptime_pct") in (None,""):
            continue
        old = float(prv["uptime_pct"])
        r["previous_uptime_pct"] = old
        if r["composite_method"] != prv["composite_method"] or member_ids(r) != member_ids(prv):
            r["comparison_basis"] = "Membership/method changed"
        elif r["quality"] != "OK" or prv["quality"] != "OK":
            r["comparison_basis"] = "Partial data; delta withheld"
        else:
            r["comparison_basis"] = basis
            r["change_pp"] = r["uptime_pct"] - old

def safe_cell(v):
    # Avoid interpreting monitor names/tag values as spreadsheet formulas.
    if isinstance(v, str) and v.lstrip().startswith(("=","+","-","@")):
        return "'" + v
    return v

def csv_bytes(rows):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=FIELDS+["member_ids"], extrasaction="ignore")
    writer.writeheader()
    for r in rows:
        d = dict(r)
        d["member_ids"] = member_ids(r)
        for field,value in list(d.items()):
            if isinstance(value,float):
                d[field] = f"{value:.8f}"
                continue
            if field in ("name","tags","monitor_type","key"):
                d[field] = safe_cell(value)
        writer.writerow(d)
    return stream.getvalue().encode("utf-8-sig")

def atomic_write(path,data):
    fd,tmp = tempfile.mkstemp(prefix=".tmp-",dir=path.parent)
    try:
        with os.fdopen(fd,"wb") as stream:
            stream.write(data)
        os.replace(tmp,path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

def rebuild_history(folder):
    all_rows = []
    for path in sorted(folder.glob("weekly_????-??-??.csv")):
        with path.open(encoding="utf-8-sig",newline="") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames != FIELDS+["member_ids"]:
                raise ValueError(f"Unexpected CSV schema: {path}")
            all_rows.extend(reader)
    out = io.StringIO(newline="")
    writer = csv.DictWriter(out,fieldnames=FIELDS+["member_ids"])
    writer.writeheader()
    writer.writerows(all_rows)
    atomic_write(folder/"history.csv",out.getvalue().encode("utf-8-sig"))

HEARTBEAT_TIME_NOTE = ("Uptime and outage minutes are time-weighted from heartbeats; "
                       "PENDING and maintenance time are excluded.")

def fmt(v, suffix="",digits=2):
    return "N/A" if v is None else f"{v:,.{digits}f}{suffix}"

def render(cfg,p,rows):
    esc = lambda v: html.escape(str(v),quote=True)
    csv_note = " See attached CSV for details." if cfg["attach_csv"] else ""
    overall = rows[0]
    monitors = [r for r in rows if r["scope"]=="monitor"]
    tags = [r for r in rows if r["scope"]=="tag"]
    range_text = f"{p['start'].strftime('%b %d, %Y')} – {(p['end']-timedelta(days=1)).strftime('%b %d, %Y')}"
    if p.get("current_week"):
        cutoff = datetime.fromtimestamp(p["b"], ZoneInfo(p["timezone"]))
        range_text = f"Week to date: {p['start'].isoformat()} through {cutoff:%Y-%m-%d %H:%M %Z} (exclusive)"
    target = fmt(cfg["target_pct"],"%")
    title = cfg["title"]
    branding = cfg["branding"]
    accent = branding["accent_color"]
    organization = branding["organization"]
    logo = (f'<p><img src="{esc(branding["logo_url"])}" alt="{esc(organization or title)}" width="160" style="max-width:160px;height:auto"></p>'
            if branding["logo_url"] else "")
    organization_html = f'<p style="color:{accent};font-weight:bold">{esc(organization)}</p>' if organization else ""
    footer_html = f'<p style="font-size:12px;color:#526076;white-space:pre-line">{esc(branding["footer"])}</p>' if branding["footer"] else ""
    login_html = f'<p><a href="{esc(cfg["kuma_url"])}">Login to Uptime Kuma</a></p>' if cfg["kuma_url"] else ""
    def table(items, individual):
        headers = ["Monitor" if individual else "Tag", "Uptime","WoW","Outage minutes","Status"]
        if individual:
            headers += ["Avg Latency","Tags"]
        else:
            headers.insert(1,"Monitors Reporting")
        h = "".join(f'<th style="background:#edf2f7;padding:8px;text-align:left;border-bottom:1px solid #cbd5e1">{esc(x)}</th>' for x in headers)
        body = []
        for r in items:
            delta = r["change_pp"]
            status = r["target_status"]
            color = "#087443" if status=="Meets SLA" else "#a12626" if status in ("Needs Review", "SLA Not Met") else "#795500"
            vals = [r["name"] + (" (inactive now)" if individual and not r["active_now"] else ""),fmt(r["uptime_pct"],"%"),"N/A" if delta is None else f"{delta:+.2f}",fmt(r["outage_minutes"]),status]
            if individual: vals += [fmt(r["avg_response_ms_est"],"",1),r["tags"] or "Untagged"]
            else: vals.insert(1,f"{r['monitors_with_data']}/{r['monitor_count']}")
            status_idx = 4 if individual else 5
            cells = "".join(f'<td style="padding:8px;border-bottom:1px solid #e2e8f0;vertical-align:top;{"color:"+color+";font-weight:bold;" if i==status_idx else ""}">{esc(v)}</td>' for i,v in enumerate(vals))
            body.append("<tr>"+cells+"</tr>")
        return '<table width="100%" cellspacing="0" style="border-collapse:collapse;font-size:13px"><thead><tr>'+h+"</tr></thead><tbody>"+("".join(body) or f'<tr><td colspan="{len(headers)}">No monitors</td></tr>')+"</tbody></table>"
    partial=sum(r["quality"]!="OK" for r in monitors)
    below=sum(r["target_status"]=="Needs Review" for r in monitors)
    warning = (f'<p style="background:#fff4d8;padding:12px;color:#795500"><strong>Data quality:</strong> {partial} monitor(s) have partial or missing data. Scores are based on recorded checks only.</p>' if partial else "")
    if any(r["outage_minutes"] is None for r in monitors):
        warning += '<p>Outage minutes are N/A where retained heartbeat history does not cover the reporting period.</p>'
    method_note = (HEARTBEAT_TIME_NOTE if cfg["uptime_method"] == "heartbeat_time" else "")
    if method_note:
        warning += f'<p>{esc(method_note)}</p>'
    if not overall["monitors_with_data"]:
        warning += '<p style="background:#fff4d8;padding:12px;color:#795500"><strong>No recorded monitoring data.</strong> Verify monitor history retention, database path, and reporting period.</p>'
    delta=overall["change_pp"]
    summary = [
        ("Overall Uptime",fmt(overall["uptime_pct"],"%")),
        ("Week over Week","N/A" if delta is None else f"{delta:+.2f}"),
        ("Monitors Reporting",f"{overall['monitors_with_data']}/{overall['monitor_count']}"),
        ("Needs Review",str(below)),
        ("Outage Minutes",fmt(overall["outage_minutes"])),
    ]
    cards="".join(f'<td style="padding:12px;background:#f1f5f9;border:3px solid white"><small>{esc(a)}</small><br><strong style="font-size:21px">{esc(b)}</strong></td>' for a,b in summary)
    html_body = f"""<!doctype html><html><head><meta charset="utf-8"><title>{esc(title)}</title></head>
<body style="font-family:Arial,sans-serif;color:#172337;max-width:1100px;margin:20px auto;padding:10px">
{logo}{organization_html}<h1 style="font-size:24px;margin-bottom:4px;color:{accent}">{esc(title)}</h1><p style="margin-top:0;color:#526076">{esc(range_text)} | {esc(p['timezone'])} | Target {esc(target)}</p>
<table width="100%" cellspacing="0"><tr>{cards}</tr></table>
<p>Overall data quality: <strong>{esc(overall['quality'])}</strong> · Comparison: {esc(overall['comparison_basis'])}</p>{warning}
<h2 style="color:{accent}">Composite Uptime by Tag</h2>{table(tags,False)}
<h2 style="color:{accent}">Individual monitors</h2>{table(monitors,True)}
{footer_html}
{login_html}{f'<p>{esc(csv_note.strip())}</p>' if csv_note else ''}</body></html>"""
    plain = [title,range_text+" | "+p["timezone"],"","Overall uptime: "+fmt(overall["uptime_pct"],"%"),"Data quality: "+overall["quality"],"Target: "+target,""]
    for group,items in (("Composite Uptime by Tag",tags),("Individual Monitors",monitors)):
        plain.append(group)
        for r in items:
            delta=r["change_pp"]
            wow = "N/A" if delta is None else f"{delta:+.2f}"
            plain.append(f"{r['name']}: {fmt(r['uptime_pct'],'%')} | WoW {wow} | Outage minutes {fmt(r['outage_minutes'])} | {r['target_status']}")
        plain.append("")
    if any(r["outage_minutes"] is None for r in monitors):
        plain.append("Outage minutes are N/A where retained heartbeat history does not cover the reporting period.")
    if method_note:
        plain.append(method_note)
    if cfg["kuma_url"]:
        plain.append("Login to Uptime Kuma: " + cfg["kuma_url"])
    if csv_note:
        plain.append(csv_note.strip())
    if organization:
        plain.insert(0, organization)
    if branding["footer"]:
        plain.extend(["", branding["footer"]])
    return html_body,"\n".join(plain),range_text

def send_email(cfg,p,rows,body,plain,range_text,attachment):
    msg=EmailMessage()
    msg["Subject"]=f"{cfg['title']} | {range_text}"
    msg.set_content(plain)
    msg.add_alternative(body,subtype="html")
    if cfg["attach_csv"]:
        msg.add_attachment(attachment.read_bytes(),maintype="text",subtype="csv",filename=attachment.name)
    send_message(cfg,msg)


def send_test_email(cfg):
    msg=EmailMessage()
    msg["Subject"]=f"{cfg['title']} | SMTP test"
    msg.set_content("This is an SMTP test email from Kuma Weekly Report.\n"
                    "Receiving this message confirms delivery to this mailbox.\n"
                    "No uptime report was generated.\n")
    send_message(cfg,msg)


def send_message(cfg,msg):
    smtp = cfg["smtp"]
    host = smtp.get("host")
    sender = smtp.get("from")
    recipients = smtp.get("to")
    if not host or not sender or not isinstance(recipients,list) or not recipients:
        raise ValueError("SMTP requires host, from, and non-empty to list")
    tls=smtp.get("tls","starttls")
    if tls not in ("starttls","ssl","none"):
        raise ValueError("SMTP tls must be starttls, ssl or none")
    username=smtp.get("username","")
    password=None
    if username:
        if tls=="none":
            raise ValueError("Refusing to send authentication credentials over unencrypted SMTP")
        if smtp.get("password_file"):
            password=Path(smtp["password_file"]).read_text().rstrip("\r\n")
        else:
            password=os.environ.get("KUMA_SMTP_PASSWORD")
        if not password:
            raise ValueError("SMTP username set, but no password file or KUMA_SMTP_PASSWORD")
    msg["From"]=sender
    msg["To"]=", ".join(recipients)
    port=int(smtp.get("port",465 if tls=="ssl" else 587 if tls=="starttls" else 25))
    ctx=ssl.create_default_context()
    if tls=="ssl":
        server=smtplib.SMTP_SSL(host,port,timeout=30,context=ctx)
    else:
        server=smtplib.SMTP(host,port,timeout=30)
    with server:
        if tls=="starttls":
            server.ehlo()
            server.starttls(context=ctx)
            server.ehlo()
        if username: server.login(username,password)
        refused=server.send_message(msg)
        if refused:
            raise RuntimeError(f"SMTP refused {len(refused)} recipient(s); some recipients may have received the message")
    LOG.info("SMTP accepted message for %d recipient(s); check recipient inboxes to confirm delivery",len(recipients))

def run(args):
    cfg=load_config(args.config)
    if getattr(args,"test_email",False):
        if args.no_email or args.resend or args.week_start or getattr(args,"current_week",False):
            raise ValueError("--test-email cannot be combined with report options")
        send_test_email(cfg)
        return
    current_week=getattr(args,"current_week",False)
    if current_week and args.week_start:
        raise ValueError("--current-week cannot be combined with --week-start")
    p=period(cfg, date.fromisoformat(args.week_start) if args.week_start else None,
             current_week=current_week)
    prior=period(cfg,p["start"]-timedelta(days=7))
    folder=Path(cfg["output_dir"])
    folder.mkdir(parents=True,exist_ok=True)
    with (folder/".report.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        date_key=p["start"].isoformat()
        prefix="week_to_date" if current_week else "weekly"
        marker=folder/f"{prefix}_{date_key}.sent"
        if marker.exists() and not args.resend:
            LOG.info("Report already sent; preserving saved snapshot. Use --resend to deliberately regenerate/send again.")
            return
        prior_rows={} if current_week else read_previous(folder,prior)
        monitors, stats=read_source(cfg,[p] if prior_rows is not None else [prior,p])
        rows=make_rows(cfg,p,monitors,stats[p["start"]])
        if prior_rows is None:
            calculated=make_rows(cfg,prior,monitors,stats[prior["start"]])
            prior_rows={r["key"]:r for r in calculated}
            basis="Reconstructed using current tags"
        else:
            basis="Saved prior report"
        compare(rows,prior_rows,basis)
        if current_week:
            for row in rows:
                row["comparison_basis"]="Week to date; delta withheld"
        body,plain,range_text=render(cfg,p,rows)
        path=folder/f"{prefix}_{date_key}.csv"
        preview=folder/f"{prefix}_{date_key}.html"
        if not rows[0]["monitors_with_data"]:
            LOG.warning("No recorded checks in reporting week; report will display N/A, not 100%%")
        atomic_write(path,csv_bytes(rows))
        atomic_write(preview,body.encode("utf-8"))
        if not current_week:
            rebuild_history(folder)
        LOG.info("Saved %s and HTML preview%s (%d monitor rows)",path,
                 "" if current_week else " and cumulative history.csv",
                 len([r for r in rows if r["scope"]=="monitor"]))
        if not args.no_email:
            send_email(cfg,p,rows,body,plain,range_text,path)
            atomic_write(marker,datetime.now(timezone.utc).isoformat().encode("utf-8"))
        LOG.info("Overall: %s; quality: %s",fmt(rows[0]["uptime_pct"],"%"),rows[0]["quality"])

def main():
    os.umask(0o077)
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config",default="/etc/kuma-weekly/config.json")
    parser.add_argument("--test-email",action="store_true",help="Send an SMTP test email to configured recipients without generating a report")
    parser.add_argument("--week-start",help="Completed Sunday YYYY-MM-DD; default previous calendar week")
    parser.add_argument("--current-week",action="store_true",help="Report this week through the last completed hour, with separate files and send marker")
    parser.add_argument("--no-email",action="store_true",help="Generate files without sending email")
    parser.add_argument("--resend",action="store_true",help="Explicitly send an already-sent week again")
    args=parser.parse_args()
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(message)s")
    try:
        run(args)
    except (OSError,ValueError,sqlite3.Error,smtplib.SMTPException,RuntimeError) as exc:
        LOG.error("%s",exc)
        return 1
    return 0

if __name__ == "__main__":
    sys.exit(main())
